"""Safety gate: fresh live snapshots and fail-closed containment decisions (Decision C).

At every Safety_Decision_Point the :class:`SafetyGate` reads the Docker Engine again
(:meth:`SafetyGate.snapshot`, no cache) and a ``check_*`` method judges that snapshot.
"Cannot verify" is never "isolated": an ``unverifiable`` snapshot makes every check return
``approved=False, verifiable=False``.

The existing isolation rules 1 to 3 (``containment.isolation._classify_container``) run on
the snapshot through :class:`SnapshotInspector`. :meth:`SafetyGate.check_isolation` adds the
rules only the label model makes possible: count, union, address integrity, membership,
network integrity, and the Kali and Caldera membership (with the lab range drift check).
Every rule is written for any number of planner-chosen networks.

Each decision is handed to an injected audit callback as a ``safety_snapshot`` entry. The
callback never breaks a decision: an exception in it is logged and swallowed.
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.core.config import get_settings
from app.services.containment.isolation import (
    ContainerIsolationVerdict,
    ContainerNetworkInfo,
    ContainerNotFound,
    IsolationResult,
    NetworkInfo,
    NetworkNotFound,
    _classify_container,
)
from app.services.environment.lab_topology import (
    ATTACKER_PLANE_NETWORK,
    ATTACKER_PLANE_SUBNET,
    FIXED_ATTACKERS,
    TARGET_HOSTS,
    TARGET_NETWORK_POOL,
    AddressLease,
    LabConfigDrift,
    LeaseState,
    LiveLabConfig,
    NetworkLease,
    diff_lab_config,
)
from app.services.environment.target_plan import NetworkSpec
from app.services.environment.target_registry import (
    TARGET_LABEL_MANAGED,
    TARGET_LABEL_RUN_ID,
    DockerEngineQuery,
    DockerObjectNotFound,
    DockerUnavailable,
    LiveNetworkState,
    LiveSnapshot,
    LiveTargetState,
    NetworkMember,
    RunTargetRecord,
    RunTargetStore,
    SafetyDecisionPoint,
    diff_targets,
)

logger = logging.getLogger(__name__)

__all__ = [
    "AUDIT_ENTRY_TYPE",
    "GateAudit",
    "GateVerdict",
    "SafetyDecisionPoint",
    "SafetyGate",
    "SnapshotInspector",
]

AUDIT_ENTRY_TYPE = "safety_snapshot"
_ROLE_TARGET = "target"
_ROLE_TARGET_NETWORK = "target_network"
_LABEL_ROLE = "sticks.role"

# Receives one Phase_Log-style entry: ``{"type": "safety_snapshot", "point": ..., ...}``.
# ``seq`` and ``at`` are added by the Phase_Log recorder that the caller wires in.
GateAudit = Callable[[dict[str, Any]], None]


class GateVerdict(BaseModel):
    """Outcome of one ``check_*``. ``verifiable=False`` always comes with ``approved=False``."""

    model_config = ConfigDict(frozen=True)

    approved: bool
    verifiable: bool
    reasons: tuple[str, ...] = ()


def _unverifiable_verdict(snap: LiveSnapshot) -> GateVerdict:
    return GateVerdict(
        approved=False,
        verifiable=False,
        reasons=(f"cannot verify: snapshot unverifiable ({snap.error or 'unknown error'})",),
    )


def _verdict(reasons: list[str]) -> GateVerdict:
    return GateVerdict(approved=not reasons, verifiable=True, reasons=tuple(reasons))


def _bare(name: str) -> str:
    return name.lstrip("/")


def _find_target(snap: LiveSnapshot, container: str) -> LiveTargetState | None:
    ref = _bare(container)
    for target in snap.targets:
        if target.name == ref or target.container_id == container:
            return target
    return None


def _classifier_subnets(subnets: tuple[str, ...]) -> tuple[str, ...]:
    """Subnets shown to the isolation rules.

    ``_classify_container`` cross-checks an internal network's subnet against the legacy
    ``192.168.x`` ranges. Target networks live in the leased pool (and the attacker plane
    may be moved by settings), so those subnets are hidden from that cross-check and the
    ``Internal`` flag is trusted. The subnet itself is verified against the lease by
    ``check_isolation`` (network integrity).
    """
    if not subnets:
        return ()
    known = (TARGET_NETWORK_POOL, ATTACKER_PLANE_SUBNET)
    try:
        nets = [ipaddress.ip_network(s, strict=False) for s in subnets]
    except ValueError:
        return subnets
    if all(
        isinstance(n, ipaddress.IPv4Network) and any(n.subnet_of(k) for k in known) for n in nets
    ):
        return ()
    return subnets


class SnapshotInspector:
    """``ContainerInspector`` over a :class:`LiveSnapshot`: the isolation rules run on fresh data.

    An unverifiable snapshot, or a network whose ``Internal`` flag could not be read, raises
    ``DockerUnavailable`` so ``_classify_container`` returns an unverifiable verdict.
    """

    def __init__(self, snapshot: LiveSnapshot) -> None:
        self._snapshot = snapshot
        self._targets = {t.name: t for t in snapshot.targets}
        self._targets_by_id = {t.container_id: t for t in snapshot.targets}
        self._networks: dict[str, NetworkInfo | None] = {}
        for net in snapshot.networks:
            self._networks[net.name] = self._info(net.name, net.internal, net.subnets)
        for target in snapshot.targets:
            for att in target.networks:
                if att.network_name not in self._networks:
                    self._networks[att.network_name] = self._info(
                        att.network_name, att.internal, att.subnets
                    )

    @staticmethod
    def _info(name: str, internal: bool | None, subnets: tuple[str, ...]) -> NetworkInfo | None:
        if internal is None:
            return None
        return NetworkInfo(name=name, internal=internal, subnets=_classifier_subnets(subnets))

    def _require_ok(self) -> None:
        if not self._snapshot.verifiable:
            raise DockerUnavailable(self._snapshot.error or "snapshot unverifiable")

    def get_container_network_info(self, container: str) -> ContainerNetworkInfo:
        self._require_ok()
        target = self._targets.get(_bare(container)) or self._targets_by_id.get(container)
        if target is None:
            raise ContainerNotFound(container)
        return ContainerNetworkInfo(
            name=target.name,
            network_names=tuple(a.network_name for a in target.networks),
            dns=tuple(target.dns),
        )

    def get_network_info(self, network_name: str) -> NetworkInfo:
        self._require_ok()
        if network_name not in self._networks:
            raise NetworkNotFound(network_name)
        info = self._networks[network_name]
        if info is None:
            raise DockerUnavailable(f"network {network_name}: Internal flag not readable")
        return info


class SafetyGate:
    """Takes a fresh snapshot at each decision point and judges it, failing closed."""

    def __init__(
        self,
        engine: DockerEngineQuery,
        targets: RunTargetStore,
        audit: GateAudit | None = None,
        *,
        timeout_seconds: float | None = None,
    ) -> None:
        self._engine = engine
        self._targets = targets
        self._audit = audit
        self._timeout_seconds = timeout_seconds

    # ------------------------------------------------------------------ expected state

    def expected_targets(self, run_id: int) -> list[RunTargetRecord]:
        """Expected targets of the Run (``run_targets`` rows not ``removed``). Reads the DB now."""
        return self._targets.expected_targets(run_id)

    # ------------------------------------------------------------------------ snapshot

    def snapshot(self, run_id: int, point: SafetyDecisionPoint) -> LiveSnapshot:
        """Read the Engine now. Never caches, never raises; any failure is ``unverifiable``."""
        taken_at = datetime.now(UTC).replace(tzinfo=None)
        try:
            timeout = (
                self._timeout_seconds
                if self._timeout_seconds is not None
                else float(get_settings().safety_snapshot_timeout_seconds)
            )
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="safety-snapshot")
            try:
                future = pool.submit(self._read, run_id, point, taken_at)
                try:
                    return future.result(timeout=timeout)
                except FutureTimeout:
                    return self._unverifiable(
                        run_id, point, taken_at, f"snapshot timed out after {timeout:g}s"
                    )
            finally:
                # Do not wait for a stuck read: the snapshot is already unverifiable.
                pool.shutdown(wait=False, cancel_futures=True)
        except Exception as exc:  # noqa: BLE001 - contract: snapshot never raises, fail closed
            logger.warning("safety snapshot failed for run %s: %s", run_id, exc)
            return self._unverifiable(run_id, point, taken_at, f"{type(exc).__name__}: {exc}")

    @staticmethod
    def _unverifiable(
        run_id: int, point: SafetyDecisionPoint, taken_at: datetime, error: str
    ) -> LiveSnapshot:
        return LiveSnapshot(
            run_id=run_id,
            decision_point=point,
            taken_at=taken_at,
            status="unverifiable",
            error=error,
        )

    def _read(self, run_id: int, point: SafetyDecisionPoint, taken_at: datetime) -> LiveSnapshot:
        try:
            run_label = {TARGET_LABEL_RUN_ID: str(run_id)}
            targets = self._engine.list_containers({**run_label, _LABEL_ROLE: _ROLE_TARGET})
            run_networks = self._engine.list_networks(
                {**run_label, _LABEL_ROLE: _ROLE_TARGET_NETWORK}
            )
            networks = [self._engine.inspect_network(ATTACKER_PLANE_NETWORK), *run_networks]
            members: dict[str, tuple[NetworkMember, ...]] = {}
            for network in networks:
                found, _internal = self._engine.list_network_members(network.name)
                members[network.name] = tuple(found)
            return LiveSnapshot(
                run_id=run_id,
                decision_point=point,
                taken_at=taken_at,
                status="ok",
                error=None,
                targets=tuple(targets),
                networks=tuple(networks),
                attack_network_members=members,
            )
        except (DockerUnavailable, DockerObjectNotFound) as exc:
            return self._unverifiable(run_id, point, taken_at, f"{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------------- audit

    def _record(
        self,
        snap: LiveSnapshot,
        check: str,
        *,
        approved: bool,
        verifiable: bool,
        reasons: Sequence[str],
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        if self._audit is None:
            return
        entry: dict[str, Any] = {
            "type": AUDIT_ENTRY_TYPE,
            "point": snap.decision_point.value,
            "check": check,
            "run_id": snap.run_id,
            "status": snap.status,
            "targets": [t.name for t in snap.targets],
            "approved": approved,
            "verifiable": verifiable,
            "reasons": list(reasons),
        }
        if snap.error:
            entry["error"] = snap.error
        if extra:
            entry.update(extra)
        try:
            self._audit(entry)
        except Exception:
            logger.exception("safety gate: audit callback failed for %s", check)

    def _finish(self, snap: LiveSnapshot, check: str, verdict: GateVerdict) -> GateVerdict:
        self._record(
            snap,
            check,
            approved=verdict.approved,
            verifiable=verdict.verifiable,
            reasons=verdict.reasons,
        )
        return verdict

    # --------------------------------------------------------------- egress window checks

    @staticmethod
    def _attack_network_names(snap: LiveSnapshot) -> set[str]:
        return {n.name for n in snap.networks} | set(snap.attack_network_members)

    @staticmethod
    def _member_networks(snap: LiveSnapshot, target: LiveTargetState) -> set[str]:
        names = {a.network_name for a in target.networks}
        for network, members in snap.attack_network_members.items():
            if any(
                m.container_id == target.container_id or _bare(m.name) == target.name
                for m in members
            ):
                names.add(network)
        return names

    def check_detached_from_attack(self, snap: LiveSnapshot, container: str) -> GateVerdict:
        """The container is attached to no network of the Run's attack set (before egress attach)."""
        check = "detached_from_attack"
        if not snap.verifiable:
            return self._finish(snap, check, _unverifiable_verdict(snap))
        target = _find_target(snap, container)
        if target is None:
            return self._finish(snap, check, _verdict([f"{container}: not found in the snapshot"]))
        attached = self._member_networks(snap, target) & self._attack_network_names(snap)
        reasons = [f"{target.name}: still attached to attack network {n}" for n in sorted(attached)]
        return self._finish(snap, check, _verdict(reasons))

    def check_only_egress(self, snap: LiveSnapshot, container: str, egress_net: str) -> GateVerdict:
        """The container is attached to the egress network and to nothing else."""
        check = "only_egress"
        if not snap.verifiable:
            return self._finish(snap, check, _unverifiable_verdict(snap))
        target = _find_target(snap, container)
        if target is None:
            return self._finish(snap, check, _verdict([f"{container}: not found in the snapshot"]))
        attached = self._member_networks(snap, target)
        reasons: list[str] = []
        if egress_net not in attached:
            reasons.append(f"{target.name}: not attached to egress network {egress_net}")
        reasons.extend(
            f"{target.name}: also attached to {n}" for n in sorted(attached - {egress_net})
        )
        return self._finish(snap, check, _verdict(reasons))

    def check_not_on_egress(
        self, snap: LiveSnapshot, container: str, egress_net: str
    ) -> GateVerdict:
        """The container is not attached to the egress network (window closed)."""
        check = "not_on_egress"
        if not snap.verifiable:
            return self._finish(snap, check, _unverifiable_verdict(snap))
        target = _find_target(snap, container)
        if target is None:
            return self._finish(snap, check, _verdict([f"{container}: not found in the snapshot"]))
        reasons = (
            [f"{target.name}: still attached to egress network {egress_net}"]
            if egress_net in self._member_networks(snap, target)
            else []
        )
        return self._finish(snap, check, _verdict(reasons))

    def check_reisolated(
        self,
        snap: LiveSnapshot,
        target: RunTargetRecord,
        planned: Sequence[tuple[str, str]],
    ) -> GateVerdict:
        """The attachment set equals ``planned`` ``(network name, leased IP)`` exactly."""
        check = "reisolated"
        if not snap.verifiable:
            return self._finish(snap, check, _unverifiable_verdict(snap))
        live = _find_target(snap, target.container_name)
        if live is None:
            return self._finish(
                snap, check, _verdict([f"{target.container_name}: not found in the snapshot"])
            )
        reasons: list[str] = []
        planned_by_net = dict(planned)
        if len(planned_by_net) != len(planned):
            reasons.append(f"{live.name}: planned attachments name a network twice")
        if not planned_by_net:
            reasons.append(f"{live.name}: no planned attachment (fail-closed)")
        attached = {a.network_name: a for a in live.networks}
        for net in sorted(planned_by_net.keys() - attached.keys()):
            reasons.append(f"{live.name}: not attached to planned network {net}")
        for net in sorted(attached.keys() - planned_by_net.keys()):
            reasons.append(f"{live.name}: attached to unplanned network {net}")
        for net, att in sorted(attached.items()):
            if net in planned_by_net and att.ip != planned_by_net[net]:
                reasons.append(
                    f"{live.name}: address on {net} is {att.ip}, lease is {planned_by_net[net]}"
                )
            if att.internal is not True:
                reasons.append(f"{live.name}: network {net} is not verified internal")
        return self._finish(snap, check, _verdict(reasons))

    # --------------------------------------------------------------- isolation pre-flight

    def check_isolation(
        self,
        snap: LiveSnapshot,
        expected: Sequence[RunTargetRecord],
        expected_networks: Sequence[NetworkLease],
        plan_networks: Sequence[NetworkSpec],
        address_leases: Sequence[AddressLease],
    ) -> IsolationResult:
        """Isolation pre-flight over the union of expected and discovered targets and networks.

        ``address_leases`` is the lease table of the Run (the design's signature leaves the
        source of the leases implicit; the address rule needs them).
        """
        check = "isolation"
        run_name = f"run-{snap.run_id}"
        if not snap.verifiable:
            result = IsolationResult(
                passed=False,
                verdicts=(
                    ContainerIsolationVerdict(
                        container=run_name,
                        isolated=False,
                        reasons=("cannot verify isolation: docker engine unreachable",),
                        unverifiable=True,
                    ),
                ),
            )
            self._record(
                snap,
                check,
                approved=False,
                verifiable=False,
                reasons=_all_reasons(result),
            )
            return result

        active_expected = [e for e in expected if e.status != "removed"]
        active_leases = [n for n in expected_networks if n.state == LeaseState.ACTIVE]
        run_reasons: list[str] = []
        per_target: dict[str, list[str]] = {}

        # Fail-closed on empty sets and on count mismatches (Req. 10.11, 10.13).
        if not active_expected:
            run_reasons.append("no expected targets (fail-closed)")
        if not active_leases:
            run_reasons.append("no expected target networks (fail-closed)")
        if len(active_leases) != len(plan_networks):
            run_reasons.append(
                f"{len(active_leases)} active network leases, plan has {len(plan_networks)} networks"
            )
        if len(active_expected) != len(snap.targets):
            run_reasons.append(
                f"{len(active_expected)} expected targets, {len(snap.targets)} discovered"
            )

        # Union of expected and discovered targets (Req. 8.4, 10.7).
        diff = diff_targets(active_expected, snap.targets)
        run_reasons.extend(f"{n}: expected but not found" for n in diff.expected_not_discovered)
        run_reasons.extend(
            f"{n}: discovered but not registered" for n in diff.discovered_not_expected
        )
        run_reasons.extend(f"{n}: expected but not running" for n in diff.expected_not_running)

        spec_by_key = {n.network_key: n for n in plan_networks}
        lease_by_key = {n.network_key: n for n in active_leases}
        ip_by_role_net: dict[tuple[str, str], AddressLease] = {
            (a.role_key, a.network_key): a for a in address_leases if a.state == LeaseState.ACTIVE
        }
        record_by_name = {e.container_name: e for e in active_expected}

        # Rules 1 to 3 on fresh data, plus planned networks and addresses per target.
        inspector = SnapshotInspector(snap)
        verdicts: list[ContainerIsolationVerdict] = []
        for live in snap.targets:
            reasons = per_target.setdefault(live.name, [])
            record = record_by_name.get(live.name)
            if record is not None:
                reasons.extend(
                    self._address_integrity(live, record, spec_by_key, lease_by_key, ip_by_role_net)
                )
            base = _classify_container(live.name, inspector)
            verdicts.append(_merge_reasons(base, reasons))

        # Network integrity: union of expected and discovered target-side networks.
        run_reasons.extend(self._network_integrity(snap, active_leases))
        # Membership of every network of the Run, and the attacker side.
        member_reasons, foreign = self._membership(snap)
        run_reasons.extend(member_reasons)
        run_reasons.extend(self._attacker_membership(snap, active_leases, spec_by_key))

        if run_reasons:
            verdicts.append(
                ContainerIsolationVerdict(
                    container=run_name, isolated=False, reasons=tuple(run_reasons)
                )
            )
        passed = bool(verdicts) and all(v.isolated for v in verdicts)
        result = IsolationResult(passed=passed, verdicts=tuple(verdicts))
        unverifiable = any(v.unverifiable for v in verdicts)
        self._record(
            snap,
            check,
            approved=passed,
            verifiable=not unverifiable,
            reasons=_all_reasons(result),
            extra={"foreign_members": foreign} if foreign else None,
        )
        return result

    @staticmethod
    def _address_integrity(
        live: LiveTargetState,
        record: RunTargetRecord,
        spec_by_key: Mapping[str, NetworkSpec],
        lease_by_key: Mapping[str, NetworkLease],
        ip_by_role_net: Mapping[tuple[str, str], AddressLease],
    ) -> list[str]:
        """Rule 3: attached to exactly its planned networks, at its leased address on each."""
        reasons: list[str] = []
        planned_keys = sorted(
            key for key, spec in spec_by_key.items() if record.role_key in spec.member_roles
        )
        planned_names: dict[str, str] = {}
        for key in planned_keys:
            lease = lease_by_key.get(key)
            if lease is None:
                reasons.append(f"{live.name}: planned network {key} has no active lease")
                continue
            planned_names[lease.network_name] = key
        attached = {a.network_name: a for a in live.networks}
        for name in sorted(planned_names.keys() - attached.keys()):
            reasons.append(f"{live.name}: not attached to planned network {name}")
        for name in sorted(attached.keys() - planned_names.keys()):
            reasons.append(f"{live.name}: attached to unplanned network {name}")
        for name, key in sorted(planned_names.items()):
            att = attached.get(name)
            if att is None:
                continue
            lease = lease_by_key[key]
            address = ip_by_role_net.get((record.role_key, key))
            if address is None:
                reasons.append(f"{live.name}: no active address lease on {name}")
                continue
            if att.ip != address.ip:
                reasons.append(f"{live.name}: address on {name} is {att.ip}, lease is {address.ip}")
            try:
                ip = ipaddress.ip_address(address.ip)
                inside = (
                    ip in lease.subnet
                    and int(ip) - int(lease.subnet.network_address) in TARGET_HOSTS
                )
            except ValueError:
                inside = False
            if not inside:
                reasons.append(
                    f"{live.name}: leased address {address.ip} is outside the target pool of {lease.subnet}"
                )
        return reasons

    @staticmethod
    def _network_integrity(snap: LiveSnapshot, leases: Sequence[NetworkLease]) -> list[str]:
        """Rule 6: expected and discovered target-side networks are equal, internal, leased."""
        reasons: list[str] = []
        discovered: dict[str, LiveNetworkState] = {
            n.name: n for n in snap.networks if n.name != ATTACKER_PLANE_NETWORK
        }
        expected_names = {lease.network_name for lease in leases}
        reasons.extend(
            f"{n}: expected network not found" for n in sorted(expected_names - discovered.keys())
        )
        reasons.extend(
            f"{n}: discovered network not registered"
            for n in sorted(discovered.keys() - expected_names)
        )
        for lease in leases:
            net = discovered.get(lease.network_name)
            if net is None:
                continue
            if net.internal is not True:
                reasons.append(f"{lease.network_name}: network is not internal")
            try:
                live_subnets = {ipaddress.ip_network(s, strict=False) for s in net.subnets}
            except ValueError:
                live_subnets = set()
            if live_subnets != {lease.subnet}:
                reasons.append(
                    f"{lease.network_name}: subnet {sorted(net.subnets)} differs from lease {lease.subnet}"
                )
            if not lease.subnet.subnet_of(TARGET_NETWORK_POOL):
                reasons.append(f"{lease.network_name}: leased subnet is outside the pool")
        return reasons

    @staticmethod
    def _membership(snap: LiveSnapshot) -> tuple[list[str], list[dict[str, str]]]:
        """Rule 4: every member is a fixed attacker or labeled ``sticks.managed=true``."""
        fixed = {a.container for a in FIXED_ATTACKERS}
        reasons: list[str] = []
        foreign: list[dict[str, str]] = []
        for network, members in sorted(snap.attack_network_members.items()):
            for member in members:
                name = _bare(member.name)
                if name in fixed:
                    continue
                if member.labels.get(TARGET_LABEL_MANAGED) != "true":
                    reasons.append(f"unlabeled member {name} on {network}")
                elif member.labels.get(TARGET_LABEL_RUN_ID) not in (None, str(snap.run_id)):
                    foreign.append({"member": name, "network": network})
        return reasons, foreign

    @staticmethod
    def _attacker_membership(
        snap: LiveSnapshot,
        leases: Sequence[NetworkLease],
        spec_by_key: Mapping[str, NetworkSpec],
    ) -> list[str]:
        """Rule 7 and lab range drift: Kali follows the plan, Caldera is never on a Target_Network."""
        by_name = {a.name: a for a in FIXED_ATTACKERS}
        kali, caldera = by_name["kali"], by_name["caldera"]

        def member_of(network: str, container: str) -> NetworkMember | None:
            for m in snap.attack_network_members.get(network, ()):
                if _bare(m.name) == container:
                    return m
            return None

        reasons: list[str] = []
        for lease in leases:
            spec = spec_by_key.get(lease.network_key)
            kali_member = member_of(lease.network_name, kali.container)
            if spec is None:
                reasons.append(
                    f"{lease.network_name}: network key {lease.network_key} not in the plan"
                )
            elif (kali_member is not None) != spec.attacker_reachable:
                reasons.append(
                    f"kali membership differs from plan on {lease.network_name} "
                    f"(attacker_reachable={spec.attacker_reachable})"
                )
            if kali_member is not None and kali.target_side_host is not None:
                expected_ip = str(lease.subnet.network_address + kali.target_side_host)
                if kali_member.ip != expected_ip:
                    reasons.append(
                        f"kali address on {lease.network_name} is {kali_member.ip}, expected {expected_ip}"
                    )
            if member_of(lease.network_name, caldera.container) is not None:
                reasons.append(f"caldera must not be on {lease.network_name}")

        # Lab_Range_Settings drift on the attacker plane (Decision C-RANGE, point 2).
        plane = next((n for n in snap.networks if n.name == ATTACKER_PLANE_NETWORK), None)
        live_subnet = plane.subnets[0] if plane is not None and len(plane.subnets) == 1 else None
        if plane is not None and len(plane.subnets) > 1:
            reasons.append(
                f"STICKS_ATTACKER_PLANE_SUBNET: configured {ATTACKER_PLANE_SUBNET}, "
                f"live {sorted(plane.subnets)}"
            )
        caldera_on_plane = member_of(ATTACKER_PLANE_NETWORK, caldera.container)
        kali_on_plane = member_of(ATTACKER_PLANE_NETWORK, kali.container)
        drifts: list[LabConfigDrift] = diff_lab_config(
            LiveLabConfig(
                attacker_plane_subnet=live_subnet,
                caldera_attacker_ip=caldera_on_plane.ip if caldera_on_plane else None,
                kali_attacker_ip=kali_on_plane.ip if kali_on_plane else None,
            )
        )
        reasons.extend(
            f"{d.setting}: configured {d.configured}, live {d.live} (lab_config_drift)"
            for d in drifts
        )
        return reasons


def _merge_reasons(
    base: ContainerIsolationVerdict, extra: Sequence[str]
) -> ContainerIsolationVerdict:
    if not extra:
        return base
    return ContainerIsolationVerdict(
        container=base.container,
        isolated=False,
        reasons=(*base.reasons, *extra),
        external_networks=base.external_networks,
        external_dns=base.external_dns,
        unverifiable=base.unverifiable,
    )


def _all_reasons(result: IsolationResult) -> list[str]:
    return [f"{v.container}: {r}" for v in result.verdicts for r in v.reasons]

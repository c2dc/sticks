"""Topology service: the lab of the latest Run of a campaign, live when it can be verified.

``TopologyService.resolve`` is the one place that turns the stored state of a Run and a fresh
Docker reading into a :class:`TopologyResponse`:

* The hosts are the Fixed_Attackers plus the Run_Targets of the latest Run of the campaign.
* The networks are the attacker plane plus the Target_Networks of that Run (variable count,
  labelled with the planner's Network_Key).
* A fresh live snapshot is taken through the :class:`SafetyGate`. When it is readable the
  hosts and networks come from it (``source="live"``) and ``check_isolation`` judges them.
* When the Docker Engine cannot be read, the planned hosts are shown from the ``run_targets``
  rows and the Network_Leases / Address_Leases, with ``verification="unverifiable"``.
* A campaign with no Run, or whose latest Run has nothing registered, shows only the
  Fixed_Attackers with ``verification="not_applicable"``.

``isolated`` is true only when the verification is ``verified`` and the isolation check
passed. Nothing is cached: every call reads the database and the Engine again.

_Requirements: 12.1, 12.2, 12.3, 12.4, 12.5, 12.6_
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.domain import AgentRun, RunTarget, TargetIpLease, TargetNetworkLease
from app.services.containment.isolation import ContainerIsolationVerdict, IsolationResult
from app.services.environment.lab_labels import LABEL_NETWORK_KEY, LABEL_TARGET_ROLE
from app.services.environment.lab_topology import (
    ATTACKER_PLANE_NETWORK,
    ATTACKER_PLANE_SUBNET,
    FIXED_ATTACKERS,
    AddressLease,
    LeaseState,
    NetworkLease,
)
from app.services.environment.safety_gate import SafetyGate
from app.services.environment.target_plan import NetworkSpec
from app.services.environment.target_registry import (
    DockerEngineQuery,
    DockerSdkEngineQuery,
    DockerUnavailable,
    LiveSnapshot,
    RunTargetRecord,
    RunTargetStore,
    SafetyDecisionPoint,
)
from app.services.environment.topology_builder import (
    ATTACKER_PLANE_LABEL,
    TopologyNetwork,
    TopologyResponse,
    TopologySource,
    TopologyTarget,
    Verification,
    build_hosts,
    build_mermaid,
    build_networks,
    compose_path,
)

logger = logging.getLogger(__name__)

__all__ = ["RunPreflight", "TopologyResult", "TopologyService"]

_REMOVED = "removed"


@dataclass(frozen=True)
class TopologyResult:
    """The topology and the isolation verdicts it was judged by.

    ``isolation`` is ``None`` when there was nothing to judge (no Run with targets).
    """

    topology: TopologyResponse
    isolation: IsolationResult | None


@dataclass(frozen=True)
class RunPreflight:
    """The isolation verdict of a Run at one decision point, plus who owns each address.

    ``address_owners`` maps an address seen on an attack network of the fresh snapshot to
    the bare container name that holds it. It is empty when the snapshot was not readable.
    """

    isolation: IsolationResult
    address_owners: dict[str, str]


@dataclass(frozen=True)
class _RunState:
    """What the database holds about the latest Run (intent, not fact)."""

    run_id: int
    targets: list[RunTarget]
    network_leases: list[NetworkLease]
    network_rows: list[TargetNetworkLease]
    address_leases: list[AddressLease]
    plan_networks: list[NetworkSpec]
    images: dict[str, str | None]


def _bare(name: str) -> str:
    return name.lstrip("/")


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class TopologyService:
    """Builds the :class:`TopologyResponse` of a campaign. Injectable, no import-time I/O."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Session] | None = None,
        engine: DockerEngineQuery | None = None,
        gate: SafetyGate | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._engine = engine
        self._gate = gate

    # ------------------------------------------------------------------ plumbing

    def _open(self) -> Session:
        factory = self._session_factory
        if factory is None:
            from app.db.session import SessionLocal  # lazy: keep the module importable without a DB

            factory = SessionLocal
        return factory()

    def _store(self) -> RunTargetStore:
        def opener() -> AbstractContextManager[Session]:
            return self._open()

        return RunTargetStore(opener)

    def _snapshot(
        self,
        run_id: int,
        point: SafetyDecisionPoint = SafetyDecisionPoint.ISOLATION_PREFLIGHT,
    ) -> tuple[LiveSnapshot, SafetyGate | None]:
        """Take a fresh snapshot. An unreadable Engine is an ``unverifiable`` snapshot."""
        try:
            gate = self._gate
            if gate is None:
                engine = self._engine or DockerSdkEngineQuery.from_env()
                gate = SafetyGate(engine, self._store())
        except DockerUnavailable as exc:
            return (
                LiveSnapshot(
                    run_id=run_id,
                    decision_point=point,
                    taken_at=_utcnow(),
                    status="unverifiable",
                    error=f"{type(exc).__name__}: {exc}",
                ),
                None,
            )
        return gate.snapshot(run_id, point), gate

    # --------------------------------------------------------------------- state

    def _latest_run_id(self, session: Session, campaign: str) -> int | None:
        return session.scalars(
            select(AgentRun.id)
            .where(AgentRun.campaign_id == campaign)
            .order_by(AgentRun.id.desc())
            .limit(1)
        ).first()

    def _load_state(self, session: Session, run_id: int) -> _RunState:
        """Read the registered targets and the active leases of the Run."""
        targets = list(
            session.scalars(
                select(RunTarget)
                .where(RunTarget.run_id == run_id, RunTarget.status != _REMOVED)
                .order_by(RunTarget.role_key)
            )
        )
        network_rows = list(
            session.scalars(
                select(TargetNetworkLease)
                .where(
                    TargetNetworkLease.run_id == run_id,
                    TargetNetworkLease.state == LeaseState.ACTIVE.value,
                )
                .order_by(TargetNetworkLease.depth, TargetNetworkLease.network_key)
            )
        )
        ip_rows = list(
            session.scalars(
                select(TargetIpLease)
                .where(
                    TargetIpLease.run_id == run_id, TargetIpLease.state == LeaseState.ACTIVE.value
                )
                .order_by(TargetIpLease.network_key, TargetIpLease.role_key)
            )
        )
        manifest = session.scalars(select(AgentRun.manifest).where(AgentRun.id == run_id)).first()
        network_leases = [
            NetworkLease(
                id=row.id,
                run_id=row.run_id,
                network_key=row.network_key,
                network_name=row.network_name,
                subnet=ipaddress.IPv4Network(row.subnet),
                gateway=row.gateway,
                state=LeaseState(row.state),
                plan_source=row.plan_source,
                hint_cidr=ipaddress.IPv4Network(row.hint_cidr) if row.hint_cidr else None,
                hint_honored=row.hint_honored,
            )
            for row in network_rows
        ]
        address_leases = [
            AddressLease(
                id=row.id,
                run_id=row.run_id,
                role_key=row.role_key,
                network_key=row.network_key,
                subnet=ipaddress.IPv4Network(row.subnet),
                ip=row.ip,
                state=LeaseState(row.state),
            )
            for row in ip_rows
        ]
        return _RunState(
            run_id=run_id,
            targets=targets,
            network_leases=network_leases,
            network_rows=network_rows,
            address_leases=address_leases,
            plan_networks=self._plan_networks(manifest, network_rows, address_leases),
            images={t.container_name: t.prepared_image_ref or t.image_ref for t in targets},
        )

    @staticmethod
    def _plan_networks(
        manifest: Any, rows: list[TargetNetworkLease], address_leases: list[AddressLease]
    ) -> list[NetworkSpec]:
        """The approved plan's networks: members from the manifest, else from the leases.

        The manifest section ``targets.networks`` is written from the approved plan, so it is
        the better source of the members. Without it the address leases are the fallback.
        """
        members: dict[str, list[str]] = {}
        section = manifest.get("targets") if isinstance(manifest, dict) else None
        listed = section.get("networks") if isinstance(section, dict) else None
        if isinstance(listed, list):
            for entry in listed:
                if isinstance(entry, dict) and isinstance(entry.get("network_key"), str):
                    roles = entry.get("members")
                    if isinstance(roles, list):
                        members[entry["network_key"]] = [str(r) for r in roles]
        from_manifest = set(members)
        for lease in address_leases:
            if lease.network_key in from_manifest:
                continue
            roles = members.setdefault(lease.network_key, [])
            if lease.role_key not in roles:
                roles.append(lease.role_key)
        return [
            NetworkSpec(
                network_key=row.network_key,
                member_roles=sorted(members.get(row.network_key, [])),
                attacker_reachable=row.attacker_reachable,
                depth=row.depth,
                rationale=row.rationale,
            )
            for row in rows
        ]

    @staticmethod
    def _records(targets: list[RunTarget]) -> list[RunTargetRecord]:
        return [
            RunTargetRecord(
                id=t.id,
                run_id=t.run_id,
                role_key=t.role_key,
                container_name=t.container_name,
                container_id=t.container_id,
                status=t.status,
            )
            for t in targets
        ]

    # ------------------------------------------------------------------- sources

    @staticmethod
    def _attacker_plane(members: dict[str, str | None]) -> TopologyNetwork:
        return TopologyNetwork(
            label=ATTACKER_PLANE_LABEL,
            subnet=str(ATTACKER_PLANE_SUBNET),
            internal=True,
            members=members,
        )

    def _planned_source(
        self, state: _RunState | None, verification: Verification
    ) -> TopologySource:
        """Hosts and networks from the stored plan: attackers, run_targets and the leases."""
        plane = {a.container: a.plane_ip for a in FIXED_ATTACKERS}
        if state is None:
            return TopologySource(
                source="planned",
                verification=verification,
                networks=(self._attacker_plane(plane),),
            )
        container_by_role = {t.role_key: t.container_name for t in state.targets}
        ip_by_role_net = {(a.role_key, a.network_key): a.ip for a in state.address_leases}
        networks: list[TopologyNetwork] = [self._attacker_plane(plane)]
        for lease in state.network_leases:
            spec = next(
                (s for s in state.plan_networks if s.network_key == lease.network_key), None
            )
            members: dict[str, str | None] = {}
            for role, container in sorted(container_by_role.items()):
                ip = ip_by_role_net.get((role, lease.network_key))
                in_plan = spec is not None and role in spec.member_roles
                if ip is not None or in_plan:
                    members[container] = ip
            if spec is not None and spec.attacker_reachable:
                for attacker in FIXED_ATTACKERS:
                    if attacker.target_side_host is not None:
                        members[attacker.container] = str(
                            lease.subnet.network_address + attacker.target_side_host
                        )
            networks.append(
                TopologyNetwork(
                    label=lease.network_key,
                    subnet=str(lease.subnet),
                    internal=True,
                    members=members,
                )
            )
        targets = tuple(
            TopologyTarget(t.role_key, t.container_name, state.images.get(t.container_name))
            for t in state.targets
        )
        return TopologySource(
            source="planned", verification=verification, networks=tuple(networks), targets=targets
        )

    def _live_source(self, snap: LiveSnapshot, state: _RunState) -> TopologySource:
        """Hosts and networks read from a verified snapshot (no planned value is mixed in)."""
        networks: list[TopologyNetwork] = []
        for net in snap.networks:
            label = (
                ATTACKER_PLANE_LABEL
                if net.name == ATTACKER_PLANE_NETWORK
                else net.labels.get(LABEL_NETWORK_KEY) or net.name
            )
            networks.append(
                TopologyNetwork(
                    label=label,
                    subnet=net.subnets[0] if net.subnets else "?",
                    internal=net.internal is True,
                    members={
                        _bare(m.name): m.ip for m in snap.attack_network_members.get(net.name, ())
                    },
                )
            )
        targets = tuple(
            TopologyTarget(
                role_key=t.labels.get(LABEL_TARGET_ROLE) or _bare(t.name),
                container=_bare(t.name),
                image=state.images.get(_bare(t.name)),
            )
            for t in snap.targets
        )
        return TopologySource(
            source="live", verification="verified", networks=tuple(networks), targets=targets
        )

    # -------------------------------------------------------------------- public

    def resolve(self, campaign: str, name: str) -> TopologyResult:
        """Build the topology of ``campaign`` from its latest Run (read-only)."""
        with self._open() as session:
            run_id = self._latest_run_id(session, campaign)
            state = self._load_state(session, run_id) if run_id is not None else None

        if state is None or not (state.targets or state.network_leases):
            # No Run, or a Run with nothing registered: only the Fixed_Attackers (Req. 12.5).
            return self._result(
                campaign, name, self._planned_source(None, "not_applicable"), False, None
            )

        snap, gate = self._snapshot(state.run_id)
        if gate is None or not snap.verifiable:
            # The Engine cannot be read: show the plan, never claim isolation (Req. 12.4).
            reason = snap.error or "docker engine unreachable"
            isolation = IsolationResult(
                passed=False,
                verdicts=(
                    ContainerIsolationVerdict(
                        container=f"run-{state.run_id}",
                        isolated=False,
                        reasons=(f"cannot verify isolation: {reason}",),
                        unverifiable=True,
                    ),
                ),
            )
            return self._result(
                campaign, name, self._planned_source(state, "unverifiable"), False, isolation
            )

        try:
            isolation = gate.check_isolation(
                snap,
                self._records(state.targets),
                state.network_leases,
                state.plan_networks,
                state.address_leases,
            )
        except Exception as exc:  # noqa: BLE001 -- a verdict that cannot be computed is "not isolated"
            logger.warning("topology isolation check failed for run %s: %s", state.run_id, exc)
            isolation = IsolationResult(
                passed=False,
                verdicts=(
                    ContainerIsolationVerdict(
                        container=f"run-{state.run_id}",
                        isolated=False,
                        reasons=(f"cannot verify isolation: {type(exc).__name__}: {exc}",),
                        unverifiable=True,
                    ),
                ),
            )
        return self._result(
            campaign, name, self._live_source(snap, state), isolation.passed, isolation
        )

    def preflight(
        self,
        run_id: int,
        point: SafetyDecisionPoint = SafetyDecisionPoint.OPERATION_PREFLIGHT,
    ) -> RunPreflight:
        """Judge the isolation of Run ``run_id`` on a fresh snapshot taken at ``point``.

        Fail-closed: a Run with nothing registered, an unreadable Engine, an unreadable
        database or a verdict that cannot be computed all return ``passed=False``.
        """
        try:
            with self._open() as session:
                state = self._load_state(session, run_id)
        except Exception as exc:  # noqa: BLE001 -- expected state that cannot be read is "not isolated"
            logger.warning("preflight state of run %s could not be read: %s", run_id, exc)
            return RunPreflight(
                self._not_isolated(run_id, f"cannot read the expected state: {exc}"), {}
            )

        snap, gate = self._snapshot(run_id, point)
        if gate is None or not snap.verifiable:
            reason = snap.error or "docker engine unreachable"
            return RunPreflight(
                self._not_isolated(run_id, f"cannot verify isolation: {reason}"), {}
            )
        try:
            isolation = gate.check_isolation(
                snap,
                self._records(state.targets),
                state.network_leases,
                state.plan_networks,
                state.address_leases,
            )
        except Exception as exc:  # noqa: BLE001 -- a verdict that cannot be computed is "not isolated"
            logger.warning("preflight isolation check failed for run %s: %s", run_id, exc)
            return RunPreflight(
                self._not_isolated(run_id, f"cannot verify isolation: {type(exc).__name__}: {exc}"),
                {},
            )
        owners = {
            m.ip: _bare(m.name)
            for members in snap.attack_network_members.values()
            for m in members
            if m.ip
        }
        return RunPreflight(isolation, owners)

    @staticmethod
    def _not_isolated(run_id: int, reason: str) -> IsolationResult:
        return IsolationResult(
            passed=False,
            verdicts=(
                ContainerIsolationVerdict(
                    container=f"run-{run_id}",
                    isolated=False,
                    reasons=(reason,),
                    unverifiable=True,
                ),
            ),
        )

    def _result(
        self,
        campaign: str,
        name: str,
        source: TopologySource,
        isolated: bool,
        isolation: IsolationResult | None,
    ) -> TopologyResult:
        hosts = build_hosts(FIXED_ATTACKERS, source.targets, source)
        networks = build_networks(source, hosts)
        verified = source.verification == "verified"
        topology = TopologyResponse(
            campaign_id=campaign,
            name=name,
            # Never true unless the snapshot was read and the isolation check passed on it.
            isolated=bool(isolated and verified),
            verification=source.verification,
            hosts=hosts,
            networks=networks,
            mermaid=build_mermaid(hosts, networks),
            compose_file=compose_path(),
        )
        return TopologyResult(topology=topology, isolation=isolation)

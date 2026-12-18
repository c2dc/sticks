"""Egress-window seam of the environment phase — one way at a time (containment skeleton).

This module hosts the **containment-critical** seams that keep a target host
from ever being, at the same instant, (a) reachable from the internet **and**
(b) attached to the lab attack networks alongside the other targets (Req. 5.1).

Subphase **build_online (Build/online)** needs a *controlled* egress window to download
and install the heavy prerequisites each host needs; subphase **runtime_isolated
(Runtime/isolated)** must then re-isolate the host and **positively verify** the
loss of egress before any offline setup runs. The pieces live here:

``egress_network_for(run_id)``
    The name of the per-Run ephemeral **bridge** network (NOT ``internal: true``,
    ``sticks-egress-r<run_id>``) that grants a single target internet access during
    the build_online window. It is torn down afterwards (and swept in the
    deprovision).

``EgressWindowResult``
    The typed, *frozen* outcome of opening/closing the window for a container.

``EgressWindow``
    The ``@runtime_checkable Protocol`` that opens and closes the egress window
    of a single target, **one way at a time**: ``open`` strictly runs
    ``detach(attack networks)`` **before** ``attach(egress network)`` — it never
    leaves the two together — and ``close`` runs ``detach(egress network)``. The
    strict ordering is exactly what preserves the containment invariant (Req.
    5.1, 5.2, 5.3).

``DockerEgressWindow``
    The production implementation, driving the
    :class:`~app.services.environment.compose_executor.ComposeExecutor`
    ``detach_network``/``attach_network`` operations. It is **injectable**: the
    tests inject a fake that records the attach/detach order, so no test touches
    the Docker daemon or the public network.

The ``EgressProber`` / ``EgressVerdict`` / ``egress_lost`` pieces (positive,
read-only verification of egress loss) belong to task 4 and will be added to
this same module in a dedicated section below — ``egress.py`` is structured so
that addition is purely additive and never has to touch the ``EgressWindow``
pieces defined here.

_Requirements: 5.1, 5.2, 5.3_
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from app.services.containment.subnets import INTERNAL_NETWORK_SUBNETS
from app.services.environment.compose_executor import ComposeExecutor, LogLine
from app.services.environment.lab_labels import run_label_filters
from app.services.environment.lab_topology import (
    ATTACKER_PLANE_NETWORK,
    AddressLease,
    LeaseState,
    NetworkLease,
    egress_network_name,
)
from app.services.environment.safety_gate import SafetyGate
from app.services.environment.target_plan import TargetPlan
from app.services.environment.target_registry import RunTargetRecord, SafetyDecisionPoint

# ---------------------------------------------------------------------------
# Network names
# ---------------------------------------------------------------------------


def egress_network_for(run_id: int) -> str:
    """Name of the per-Run Egress_Network: ``sticks-egress-r<run_id>``."""
    return egress_network_name(run_id)


def attack_networks(plan_network_names: Sequence[str]) -> list[str]:
    """The attacker plane plus the real names of the Run's planned Target_Networks.

    The count is not fixed: it is ``1 + len(plan_network_names)`` (duplicates and the
    attacker plane itself are dropped), with the attacker plane first.

    Args:
        plan_network_names: Real Docker names of the Run's Target_Networks (from the
            approved plan, for example ``target_network_name(run_id, key)``).
    """
    names = [ATTACKER_PLANE_NETWORK]
    for name in plan_network_names:
        if name not in names:
            names.append(name)
    return names


def attack_networks_of(run_id: int, network_leases: Sequence[NetworkLease]) -> list[str]:
    """:func:`attack_networks` for the active network leases of Run ``run_id``."""
    return attack_networks(
        [
            lease.network_name
            for lease in network_leases
            if lease.run_id == run_id and lease.state == LeaseState.ACTIVE
        ]
    )


def attack_attachments_for(
    target: RunTargetRecord,
    plan: TargetPlan,
    network_leases: Sequence[NetworkLease],
    address_leases: Sequence[AddressLease],
) -> list[tuple[str, str]]:
    """``(real network name, leased IP)`` for every planned network the target is a member of.

    One entry per Network_Spec whose ``member_roles`` contains the target's role, in
    plan order (``depth``, ``network_key``), so the primary network comes first. The
    length is the target's own number of networks.

    Raises:
        ValueError: A planned network has no active network lease, or the target has no
            active address lease on it (fail-closed: never guess an address), or the
            target is a member of no planned network.
    """
    leases_by_key = {
        n.network_key: n
        for n in network_leases
        if n.run_id == target.run_id and n.state == LeaseState.ACTIVE
    }
    ips_by_key = {
        a.network_key: a.ip
        for a in address_leases
        if a.run_id == target.run_id
        and a.role_key == target.role_key
        and a.state == LeaseState.ACTIVE
    }
    attachments: list[tuple[str, str]] = []
    for spec in plan.networks:
        if target.role_key not in spec.member_roles:
            continue
        lease = leases_by_key.get(spec.network_key)
        if lease is None:
            raise ValueError(f"no active network lease for planned network {spec.network_key!r}")
        ip = ips_by_key.get(spec.network_key)
        if ip is None:
            raise ValueError(
                f"no active address lease for role {target.role_key!r} "
                f"on network {spec.network_key!r}"
            )
        attachments.append((lease.network_name, ip))
    if not attachments:
        raise ValueError(f"role {target.role_key!r} is a member of no planned network")
    return attachments


#: Docker Compose prefixes every network it creates with the project name
#: (``name: sticks`` in ``ops/docker/docker-compose.yml``), so the three
#: ``internal: true`` attack networks exist in the Docker Engine as
#: ``sticks-caldera-kali-network`` / ``sticks-kali-nginx-network`` /
#: ``sticks-nginx-db-network`` — NOT under their bare compose keys. The isolation
#: source of truth (:data:`INTERNAL_NETWORK_SUBNETS`) keeps the bare logical
#: names (used for subnet cross-checks); the network **operations**
#: (attach/detach) must address the real Docker names, so we resolve them with
#: this prefix.
LAB_PROJECT_PREFIX: str = "sticks-"


def _real_network_name(logical: str) -> str:
    """Resolve a compose network key to its real Docker name (project-prefixed).

    Idempotent: a name that already carries the prefix is returned unchanged, so
    callers can pass either the logical key or the real name.
    """
    return logical if logical.startswith(LAB_PROJECT_PREFIX) else f"{LAB_PROJECT_PREFIX}{logical}"


def attack_networks_for(containers: list[str]) -> list[str]:
    """Return the lab **attack** networks a target must be re-isolated onto.

    .. deprecated::
        Static legacy topology (the three fixed compose networks). Use
        :func:`attack_networks` instead.

    The attack networks are the three ``internal: true`` compose networks of the
    lab (``caldera-kali-network``/``kali-nginx-network``/``nginx-db-network``),
    the single source of truth being
    :data:`~app.services.containment.subnets.INTERNAL_NETWORK_SUBNETS`. They are
    **backend constants** — never derived from user input — and are the networks
    the egress window must ``detach`` before opening egress and that runtime_isolated reattaches
    when it re-isolates the host.

    Args:
        containers: The target container names (accepted for signature parity with
            the orchestration; the lab's attack networks are fixed and shared by
            all targets, so the value does not depend on the specific containers).

    Returns:
        The attack network names, in a stable order.
    """
    return [_real_network_name(name) for name in INTERNAL_NETWORK_SUBNETS]


# ---------------------------------------------------------------------------
# EgressWindow seam (task 3)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EgressWindowResult:
    """Typed outcome of opening/closing the egress window for one container.

    *Frozen* (immutable): the orchestration reads ``opened``/``closed`` to decide
    whether the window transition succeeded, and ``reason`` to compose the
    ``failed_step`` cause (Req. 8.1) when it did not.

    Attributes:
        container: The target container the window was operated on.
        opened: ``True`` when the window was opened — the target is now attached to
            the per-Run egress network and **detached** from the attack networks (never
            both at once). ``False`` otherwise.
        closed: ``True`` when the window was closed — the target was detached from
            the per-Run egress network. After this the target carries no attack network
            until runtime_isolated reattaches it.
        reisolated: ``True`` when the target was re-isolated and the gate approved
            that its attachments equal the planned ``(network, leased IP)`` set.
        reason: A human-readable cause when the operation did not fully succeed,
            ``None`` on success.
    """

    container: str
    opened: bool = False
    closed: bool = False
    reason: str | None = None
    reisolated: bool = False


@runtime_checkable
class EgressWindow(Protocol):
    """Open/close a target's egress window, **one way at a time** (Req. 5.2, 5.3).

    A ``@runtime_checkable Protocol`` — like the package's other injectable seams
    (``ComposeExecutor``, ``ContainerInspector``) — so any object exposing ``open``
    and ``close`` with these signatures satisfies it structurally, without explicit
    inheritance. The tests inject a fake that records the attach/detach order;
    production injects :class:`DockerEgressWindow`.

    The containment invariant (Req. 5.1) is enforced by the **strict order** of the
    network mutations: ``open`` must ``detach`` the attack networks **before** it
    ``attach``es the per-Run egress network, so the two are never attached together at
    any instant.
    """

    def open(
        self,
        container: str,
        attack_networks: list[str],
        *,
        on_log: Callable[[LogLine], None],
    ) -> EgressWindowResult:
        """``detach(attack networks)`` then ``attach(egress network)`` — never both.

        Opens the controlled egress window for ``container``: it first detaches the
        target from every attack network and only then attaches it to
        the per-Run egress network. It NEVER leaves the target attached to both at the
        same time (Req. 5.1, 5.2).

        Args:
            container: The target container to open the window for.
            attack_networks: The attack networks the target must be detached from
                before egress is attached (from :func:`attack_networks_for`).
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            An :class:`EgressWindowResult` with ``opened=True`` on success, or a
            ``reason`` on failure.
        """
        ...

    def close(self, container: str, *, on_log: Callable[[LogLine], None]) -> EgressWindowResult:
        """``detach(egress network)`` — end the window (Req. 2.5, 5.3).

        Detaches ``container`` from the per-Run egress network, ending its internet
        access. After this the target carries no attack network until runtime_isolated reattaches
        it, so the containment invariant holds across the whole transition.

        Args:
            container: The target container to close the window for.
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            An :class:`EgressWindowResult` with ``closed=True`` on success, or a
            ``reason`` on failure.
        """
        ...


class DockerEgressWindow:
    """Production :class:`EgressWindow` driving a :class:`ComposeExecutor`.

    A :class:`SafetyGate` and the ``run_id`` are required: every transition is judged on
    a fresh snapshot. ``open`` follows the ``openEgressWindow`` algorithm:

    1. ``detach_network`` from every attack network (the caller passes
       :func:`attack_networks` of the Run), one way at a time;
    2. a fresh gate snapshot (``EGRESS_OPEN_PRE``) and ``check_detached_from_attack``.
       Not approved, or unverifiable: fail, egress is **not** attached;
    3. create the per-Run Egress_Network :func:`egress_network_for` (labels
       ``sticks.managed=true`` and ``sticks.run_id``) and attach the target to it;
    4. a fresh snapshot (``EGRESS_OPEN_POST``) and ``check_only_egress``. Not
       approved: **fail-safe detach** of the egress network (best effort), then fail.

    ``close`` detaches the egress network and requires ``check_not_on_egress``
    (``EGRESS_CLOSE``). :meth:`reisolate` attaches exactly the target's planned
    ``(network, leased IP)`` pairs and requires ``check_reisolated`` (``REISOLATE``).

    Network and container names are backend-controlled, never user input, so there is
    no command-injection path. It satisfies :class:`EgressWindow` structurally.

    _Requirements: 5.1, 5.2, 5.3, 10.1, 10.2, 10.3, 10.4, 11.1_
    """

    def __init__(
        self,
        executor: ComposeExecutor,
        gate: SafetyGate,
        *,
        run_id: int,
    ) -> None:
        """Assemble the window.

        Args:
            executor: The :class:`ComposeExecutor` whose network operations drive Docker.
            gate: The :class:`SafetyGate` that judges a fresh snapshot after each
                network change.
            run_id: The Run the window belongs to.
        """
        self._executor = executor
        self._gate = gate
        self._run_id = run_id

    def _egress_net(self) -> str:
        return egress_network_for(self._run_id)

    def open(
        self,
        container: str,
        attack_networks: list[str],
        *,
        on_log: Callable[[LogLine], None],
    ) -> EgressWindowResult:
        """Detach every attack network, check, attach egress, check (see class docs).

        Egress is attached **last**, so a failure during the detaches leaves the
        target with fewer networks, never with egress plus an attack network.
        """
        # 1) detach(attack networks) strictly before any egress attach (Req. 5.2).
        for network in attack_networks:
            result = self._executor.detach_network(container, network, on_log=on_log)
            if result.code != 0:
                return EgressWindowResult(
                    container=container,
                    opened=False,
                    reason=(
                        f"failed to detach attack network {network!r} from "
                        f"{container!r} (code={result.code})"
                    ),
                )

        gate = self._gate
        # 2) gate: the target is on no attack network. Egress is still not attached.
        snap = gate.snapshot(self._run_id, SafetyDecisionPoint.EGRESS_OPEN_PRE)
        verdict = gate.check_detached_from_attack(snap, container)
        if not verdict.approved:
            return EgressWindowResult(
                container=container,
                opened=False,
                reason=(
                    f"safety gate did not approve opening the window for {container!r}: "
                    f"{'; '.join(verdict.reasons)}"
                ),
            )

        egress_net = self._egress_net()

        # 3) ensure the egress bridge exists (idempotent), labeled with the Run.
        creator = getattr(self._executor, "create_network", None)
        if creator is not None:
            created = creator(egress_net, on_log=on_log, labels=run_label_filters(self._run_id))
            if created.code != 0:
                return EgressWindowResult(
                    container=container,
                    opened=False,
                    reason=f"failed to create egress network {egress_net!r} (code={created.code})",
                )

        # 4) attach(egress): only now, with no attack network attached.
        attached = self._executor.attach_network(container, egress_net, on_log=on_log)
        if attached.code != 0:
            # A failed connect can still leave the endpoint behind: best-effort detach.
            self._executor.detach_network(container, egress_net, on_log=on_log)
            return EgressWindowResult(
                container=container,
                opened=False,
                reason=(
                    f"failed to attach egress network {egress_net!r} to "
                    f"{container!r} (code={attached.code})"
                ),
            )

        # 5) gate: attached to the egress network and nothing else; else fail-safe.
        snap = gate.snapshot(self._run_id, SafetyDecisionPoint.EGRESS_OPEN_POST)
        verdict = gate.check_only_egress(snap, container, egress_net)
        if not verdict.approved:
            self._executor.detach_network(container, egress_net, on_log=on_log)
            return EgressWindowResult(
                container=container,
                opened=False,
                reason=(
                    f"safety gate did not approve the open window for {container!r} "
                    f"(egress detached as fail-safe): {'; '.join(verdict.reasons)}"
                ),
            )

        return EgressWindowResult(container=container, opened=True)

    def close(self, container: str, *, on_log: Callable[[LogLine], None]) -> EgressWindowResult:
        """Detach the egress network, ending the window (Req. 2.5, 5.3).

        The window counts as closed only when a fresh snapshot (``EGRESS_CLOSE``) is
        approved by ``check_not_on_egress``.
        """
        egress_net = self._egress_net()
        result = self._executor.detach_network(container, egress_net, on_log=on_log)
        if result.code != 0:
            return EgressWindowResult(
                container=container,
                closed=False,
                reason=(
                    f"failed to detach egress network {egress_net!r} from "
                    f"{container!r} (code={result.code})"
                ),
            )
        snap = self._gate.snapshot(self._run_id, SafetyDecisionPoint.EGRESS_CLOSE)
        verdict = self._gate.check_not_on_egress(snap, container, egress_net)
        if not verdict.approved:
            return EgressWindowResult(
                container=container,
                closed=False,
                reason=(
                    f"safety gate did not approve the closed window for {container!r}: "
                    f"{'; '.join(verdict.reasons)}"
                ),
            )
        return EgressWindowResult(container=container, closed=True)

    def reisolate(
        self,
        target: RunTargetRecord,
        planned: Sequence[tuple[str, str]],
        *,
        on_log: Callable[[LogLine], None],
    ) -> EgressWindowResult:
        """Attach exactly the target's planned networks with their leased IPs, then gate.

        Args:
            target: The registered target (its ``container_name`` is operated on).
            planned: ``(real network name, leased IP)`` pairs, primary network first
                (from :func:`attack_attachments_for`).
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            ``reisolated=True`` only when every attach succeeded and
            ``check_reisolated`` approved a fresh ``REISOLATE`` snapshot (attached set
            equals the planned set, each IP equals its lease, no egress network, no
            extra network). Without a ``planned`` list it fails closed. The caller runs its fail-safe (detach egress of all targets).
        """
        container = target.container_name
        if not planned:
            return EgressWindowResult(
                container=container,
                reason=f"no planned attachment for {container!r} (fail-closed)",
            )
        for network, ip in planned:
            attached = self._executor.attach_network(container, network, on_log=on_log, ip=ip)
            if attached.code != 0:
                return EgressWindowResult(
                    container=container,
                    reason=(
                        f"failed to attach {container!r} to {network!r} at {ip} "
                        f"(code={attached.code})"
                    ),
                )
        snap = self._gate.snapshot(self._run_id, SafetyDecisionPoint.REISOLATE)
        verdict = self._gate.check_reisolated(snap, target, planned)
        if not verdict.approved:
            return EgressWindowResult(
                container=container,
                reason=(
                    f"safety gate did not approve re-isolation of {container!r}: "
                    f"{'; '.join(verdict.reasons)}"
                ),
            )
        return EgressWindowResult(container=container, reisolated=True)


# ---------------------------------------------------------------------------
# EgressProber seam (task 4) — positive, read-only verification of egress loss.
# Kept in its own section so it never has to touch the EgressWindow pieces above.
# ---------------------------------------------------------------------------

#: The fixed external endpoint the read-only probe tries (and MUST fail) to reach
#: to prove a target has lost egress. A public IP (Cloudflare's resolver), a
#: **backend constant** — never interpolated from user input, so there is no
#: command-injection path. The probe only *reads* the reachability result; it
#: installs nothing and writes no payload.
PROBE_ENDPOINT: str = "1.1.1.1"

#: Short timeout (seconds) for the read-only reachability attempt. Kept small so a
#: lost-egress host fails fast (no route / timeout) instead of hanging the window.
PROBE_TIMEOUT_SECONDS: int = 3

#: Fixed line the probe command prints after the reachability attempt ran,
#: whatever its outcome. A verdict is conclusive only when this line is present in
#: the captured output (Req. 10.8).
PROBE_SENTINEL: str = "STICKS_EGRESS_PROBE_RAN"


@dataclass(frozen=True)
class EgressVerdict:
    """Typed, *frozen* outcome of the read-only egress probe for one container.

    The probe tries to reach a fixed external endpoint from **inside** the target
    and MUST fail: a failure to reach it means egress was lost (the positive
    verification Req. 5.4/5.5 demand), a success means the target still has
    internet, and an inconclusive run (the probe itself could not execute) is
    treated as *egress present* (fail-closed).

    Attributes:
        container: The target container the probe was run against.
        egress_lost: ``True`` when the external reachability attempt **failed**
            (no route / timeout) — i.e. egress was lost, which *approves* the host.
            ``False`` when the endpoint was reached (egress still present).
        conclusive: ``True`` when the probe actually ran and produced a trustworthy
            reachability result. ``False`` ⇒ **inconclusive** (daemon unavailable,
            ``exec`` error, unparsable output) ⇒ treated as egress present
            (fail-closed): :func:`egress_lost` reproves it even if ``egress_lost``
            happened to be ``True``.
        reason: A human-readable cause (e.g. why it was inconclusive, or the
            endpoint that was reached), ``None`` when not applicable.
    """

    container: str
    egress_lost: bool = False
    conclusive: bool = False
    reason: str | None = None


@runtime_checkable
class EgressProber(Protocol):
    """Read-only probe of egress loss — tries an external endpoint; MUST fail.

    A ``@runtime_checkable Protocol`` — like the package's other injectable seams
    (``ComposeExecutor``, ``EgressWindow``) — so any object exposing ``probe`` with
    this signature satisfies it structurally, without explicit inheritance. The
    tests inject a fake returning scripted verdicts; production injects
    :class:`DockerEgressProber`.

    The probe is **read-only**: it only *reads* whether a fixed external endpoint
    is reachable from inside the target (:data:`PROBE_ENDPOINT`, short timeout). It
    installs nothing and writes no payload, so it never mutates the target. The
    loss of egress is **positively verified**, never presumed (Req. 3.2, 5.4, 5.5).
    """

    def probe(self, container: str, *, on_log: Callable[[LogLine], None]) -> EgressVerdict:
        """Try to reach the fixed external endpoint from ``container``; MUST fail.

        Args:
            container: The target container to probe from.
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            An :class:`EgressVerdict`: ``egress_lost=True, conclusive=True`` when
            the endpoint was unreachable (egress lost ⇒ approve); ``egress_lost=
            False, conclusive=True`` when it was reached (egress present ⇒ reprove);
            ``conclusive=False`` when the probe could not run (inconclusive ⇒
            treated as egress present, fail-closed).
        """
        ...


def egress_lost(verdicts: list[EgressVerdict]) -> bool:
    """Approve only when **every** target lost egress **conclusively** (fail-closed).

    This is the pure gate the runtime_isolated subphase consults before any offline setup runs: it returns
    ``True`` only when there is at least one verdict and **all** verdicts report
    both ``egress_lost`` and ``conclusive``. Consequences, all fail-closed:

    * An **empty** list reproves (``bool([]) is False``) — "no hosts verified" is
      never an approval.
    * A single host still with egress (``egress_lost=False``) reproves the batch.
    * A single **inconclusive** verdict (``conclusive=False``) reproves the batch,
      even if its ``egress_lost`` flag is ``True`` — inconclusive counts as egress
      present (Req. 5.4, 5.5).

    Args:
        verdicts: The per-host :class:`EgressVerdict` of the probe, one per target.

    Returns:
        ``True`` only when egress loss is positively verified for every host.
    """
    return bool(verdicts) and all(v.egress_lost and v.conclusive for v in verdicts)


class DockerEgressProber:
    """Production :class:`EgressProber` driving a :class:`ComposeExecutor` (task 4).

    Runs a **read-only** reachability attempt inside the target via the executor's
    ``exec_in`` — it installs nothing and writes no payload, it only *reads* whether
    :data:`PROBE_ENDPOINT` is reachable. The command is a fixed argument list
    (``bash -lc`` with a backend-constant probe), never interpolated from end-user
    input, so there is no command-injection path (security steering).

    The verdict mapping is **fail-closed**:

    A verdict is conclusive only when :data:`PROBE_SENTINEL` is present as a whole
    output line (the probe command echoes it after the reachability attempt, so its
    presence proves the attempt ran):

    * Sentinel present and ``exec`` exit ``code != 0`` ⇒ the endpoint was
      **unreachable** ⇒ ``egress_lost=True, conclusive=True`` (approve).
    * Sentinel present and ``exec`` exit ``code == 0`` ⇒ the endpoint was
      **reached** ⇒ ``egress_lost=False, conclusive=True`` (reprove).
    * Sentinel **absent** (the probe did not run: container missing, daemon error,
      ``exec`` failure) ⇒ ``conclusive=False``, treated as egress present
      (reprove), **regardless of the exit code**. A non-zero exit alone never
      approves.

    The executor is **injectable** (a fake in the tests). It satisfies
    :class:`EgressProber` structurally (it exposes ``probe`` with the protocol's
    signature), without explicit inheritance.

    _Requirements: 3.2, 5.4, 5.5_
    """

    def __init__(self, executor: ComposeExecutor) -> None:
        """Assemble the prober with the Compose executor that runs the read-only probe.

        Args:
            executor: The :class:`ComposeExecutor` whose ``exec_in`` runs the
                read-only reachability attempt inside the target.
        """
        self._executor = executor

    def probe(self, container: str, *, on_log: Callable[[LogLine], None]) -> EgressVerdict:
        """Run the read-only reachability attempt and map it to a verdict.

        The probe opens a short-timeout TCP connection to :data:`PROBE_ENDPOINT`
        from inside the target, then echoes :data:`PROBE_SENTINEL` and preserves the
        attempt's exit status. The verdict is conclusive only if the sentinel is in
        the output: sentinel plus non-zero exit means egress lost (approve);
        sentinel plus exit 0 means egress present (reprove). Without the sentinel
        the verdict is inconclusive and counts as egress present (reprove),
        whatever the exit code.
        """
        # A fixed, read-only command: open a short-timeout TCP connection to the
        # backend-constant endpoint and read only its exit status. It installs
        # nothing and writes no payload. ``bash -lc`` keeps the argument-list form
        # the executor passes to ``docker exec`` without a host shell.
        # The sentinel is echoed after the reachability attempt ran, whatever its
        # outcome, and the attempt's exit status is preserved (Req. 10.8).
        probe_cmd = (
            f"timeout {PROBE_TIMEOUT_SECONDS} bash -c '</dev/tcp/{PROBE_ENDPOINT}/443'; "
            f"rc=$?; echo {PROBE_SENTINEL}; exit $rc"
        )
        argv = ["bash", "-lc", probe_cmd]
        result = self._executor.exec_in(container, argv, on_log=on_log)

        # Conclusive only if the sentinel appears as a whole output line. The echoed
        # command line (stream "comando") is excluded: it contains the sentinel text
        # even when the probe never ran.
        sentinel_seen = any(
            line.stream != "comando" and line.text.strip() == PROBE_SENTINEL
            for line in result.lines
        )
        if not sentinel_seen:
            # The probe may not have run (missing container, daemon error, exec
            # failure). Fail closed: inconclusive counts as egress present.
            return EgressVerdict(
                container=container,
                egress_lost=False,
                conclusive=False,
                reason=(
                    f"inconclusive: probe sentinel missing for {container!r} "
                    f"(code={result.code}); treated as egress present"
                ),
            )

        if result.code == 0:
            # Reached the external endpoint: egress is still present ⇒ reprove.
            return EgressVerdict(
                container=container,
                egress_lost=False,
                conclusive=True,
                reason=(f"egress still present: {container!r} reached {PROBE_ENDPOINT!r}"),
            )

        # Non-zero exit: the endpoint was unreachable (no route / timeout) ⇒ egress
        # lost ⇒ approve. The result is conclusive — the probe ran and produced a
        # reachability answer.
        return EgressVerdict(
            container=container,
            egress_lost=True,
            conclusive=True,
            reason=(
                f"egress lost: {container!r} did not reach {PROBE_ENDPOINT!r} (code={result.code})"
            ),
        )


__all__ = [
    "PROBE_ENDPOINT",
    "PROBE_SENTINEL",
    "PROBE_TIMEOUT_SECONDS",
    "DockerEgressProber",
    "DockerEgressWindow",
    "EgressProber",
    "EgressVerdict",
    "EgressWindow",
    "EgressWindowResult",
    "attack_attachments_for",
    "attack_networks",
    "attack_networks_for",
    "attack_networks_of",
    "egress_lost",
    "egress_network_for",
]

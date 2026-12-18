"""Teardown of the per-Run lab resources and the startup reconciliation.

Two entry points share one removal routine (Decision E, requirements 14.1 to 14.8):

* :meth:`LabTeardown.teardown_run` is the Run-scoped part of ``deprovision``: target
  containers, Run_Volumes, address leases, then every Target_Network of the Run found by
  label (variable count) with its Network_Lease. The egress network and ``compose down`` stay
  in the provisioner, after this routine.
* :func:`reconcile_lab_at_startup` is the startup hook: it runs the same routine for every
  Run in a terminal status that still owns lab resources, then reconciles the address and
  subnet leases and logs the lab configuration drift once (Requirement 19.12).

Safety rules kept here: nothing is selected by name, only by the labels
``sticks.managed=true`` and ``sticks.run_id``; the protected volumes are never touched (the
runtime refuses them too); images are never removed; a lease is released only for a resource
confirmed gone, and an unreadable Docker Engine confirms nothing.

_Requirements: 9.6, 9.7, 14.1, 14.2, 14.3, 14.4, 14.5, 14.6, 14.7, 14.8, 19.12, 22.13_
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import select

from app.models.domain import AgentRun
from app.models.enums import AgentRunStatus
from app.services.containment.docker_engine_query import (
    DockerEngineQuery,
    DockerObjectNotFound,
    DockerSdkEngineQuery,
    DockerUnavailable,
)
from app.services.environment.address_allocator import AddressAllocator
from app.services.environment.compose_executor import LogLine
from app.services.environment.lab_labels import (
    LABEL_MANAGED,
    LABEL_ROLE,
    LABEL_RUN_ID,
    LABEL_TARGET_ROLE,
    MANAGED_TRUE,
    ROLE_TARGET,
    ROLE_TARGET_NETWORK,
    run_label_filters,
)
from app.services.environment.lab_topology import (
    ATTACKER_PLANE_NETWORK,
    CALDERA_MGMT_NETWORK,
    FIXED_ATTACKERS,
    PROTECTED_VOLUMES,
    LabConfigDrift,
    LiveLabConfig,
    NetworkLease,
    diff_lab_config,
)
from app.services.environment.network_allocator import NetworkAllocator
from app.services.environment.target_registry import (
    REMOVED_STATUS,
    RunTargetStore,
    RunTargetWriter,
)
from app.services.environment.target_runtime import (
    DockerCliLabNetworkManager,
    DockerCliTargetRuntime,
    LabNetworkManager,
    TargetRuntime,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

__all__ = [
    "TERMINAL_RUN_STATUSES",
    "LabTeardown",
    "RunTeardownReport",
    "StartupSweepReport",
    "read_live_lab_config",
    "reconcile_lab_at_startup",
]

logger = logging.getLogger(__name__)

OnLog = Callable[[LogLine], None]
SessionFactory = Callable[[], "AbstractContextManager[Session]"]

TERMINAL_RUN_STATUSES = frozenset(
    {AgentRunStatus.COMPLETED, AgentRunStatus.FAILED, AgentRunStatus.ABORTED}
)


def _noop(_line: LogLine) -> None:
    return None


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)  # naive UTC, project convention


@dataclass
class RunTeardownReport:
    """What one Run teardown removed and what is left (requirement 14.8)."""

    run_id: int
    containers_removed: list[str] = field(default_factory=list)
    volumes_removed: list[str] = field(default_factory=list)
    networks_removed: list[str] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)
    causes: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.remaining

    def _fail(self, resource: str, cause: str) -> None:
        if resource not in self.remaining:
            self.remaining.append(resource)
        self.causes.append(cause)


class LabTeardown:
    """Removes the labeled containers, volumes and networks of one Run, releasing leases."""

    def __init__(
        self,
        *,
        engine: DockerEngineQuery,
        runtime: TargetRuntime,
        networks: LabNetworkManager,
        address_allocator: AddressAllocator,
        network_allocator: NetworkAllocator,
        target_store: RunTargetStore | None = None,
        target_writer: RunTargetWriter | None = None,
    ) -> None:
        self._engine = engine
        self._runtime = runtime
        self._networks = networks
        self._addresses = address_allocator
        self._network_allocator = network_allocator
        self._store = target_store
        self._writer = target_writer

    def teardown_run(self, run_id: int, *, on_log: OnLog = _noop) -> RunTeardownReport:
        """Run the teardown order of the design for ``run_id``. Never raises on Docker errors."""
        report = RunTeardownReport(run_id)
        failed_roles = self._remove_containers(run_id, report, on_log)
        if failed_roles is None:
            return report  # Engine unreadable: nothing is confirmed, no lease is released
        self._remove_volumes(run_id, report, on_log)
        self._release_addresses(run_id, failed_roles, report)
        self._remove_networks(run_id, report, on_log)
        return report

    # -- containers ----------------------------------------------------------------------

    def _expected_names(self, run_id: int) -> list[str]:
        if self._store is None:
            return []
        try:
            return [t.container_name for t in self._store.expected_targets(run_id)]
        except Exception:
            logger.exception("could not read the expected targets of run %s", run_id)
            return []

    def _remove_containers(
        self, run_id: int, report: RunTeardownReport, on_log: OnLog
    ) -> set[str] | None:
        """Remove the labeled target containers. Returns the roles that could not be removed."""
        try:
            live = self._engine.list_containers(run_label_filters(run_id, ROLE_TARGET))
        except DockerUnavailable as exc:
            for name in self._expected_names(run_id) or [f"containers of run {run_id}"]:
                report._fail(name, f"cannot list the containers of run {run_id}: {exc}")
            return None
        failed_roles: set[str] = set()
        for target in live:
            role = target.labels.get(LABEL_TARGET_ROLE, "")
            result = self._runtime.remove_target(target.name, on_log=on_log)
            if result.code == 0:
                report.containers_removed.append(target.name)
                self._mark_removed(run_id, role)
            else:
                failed_roles.add(role)
                report._fail(target.name, f"failed to remove container {target.name}")
        return failed_roles

    def _mark_removed(self, run_id: int, role: str) -> None:
        if self._writer is None or not role:
            return
        try:
            self._writer.advance(run_id, role, REMOVED_STATUS, removed_at=_utcnow())
        except Exception:
            logger.exception("could not mark target %s of run %s as removed", role, run_id)

    # -- volumes -------------------------------------------------------------------------

    def _remove_volumes(self, run_id: int, report: RunTeardownReport, on_log: OnLog) -> None:
        """Remove ``sticks.managed=true`` and ``sticks.run_id=<run>`` volumes, never protected."""
        try:
            names = self._runtime.list_volumes(run_label_filters(run_id))
        except DockerUnavailable as exc:
            report._fail(
                f"volumes of run {run_id}", f"cannot list the volumes of run {run_id}: {exc}"
            )
            return
        for name in names:
            if name in PROTECTED_VOLUMES:
                continue
            result = self._runtime.remove_volume(name, on_log=on_log)
            if result.code == 0:
                report.volumes_removed.append(name)
            else:
                report._fail(name, f"failed to remove volume {name}")

    # -- address leases ------------------------------------------------------------------

    def _release_addresses(
        self, run_id: int, failed_roles: set[str], report: RunTeardownReport
    ) -> None:
        """Release the leases of the containers confirmed removed (requirement 14.5)."""
        try:
            self._addresses.release_run(run_id, except_roles=sorted(failed_roles))
        except Exception as exc:
            logger.exception("could not release the address leases of run %s", run_id)
            report._fail(f"address leases of run {run_id}", f"cannot release address leases: {exc}")

    # -- networks ------------------------------------------------------------------------

    def _remove_networks(self, run_id: int, report: RunTeardownReport, on_log: OnLog) -> None:
        """Detach Kali from and remove every Target_Network of the Run found by label."""
        try:
            live = self._engine.list_networks(run_label_filters(run_id, ROLE_TARGET_NETWORK))
            leases = self._network_allocator.active_leases(run_id)
        except DockerUnavailable as exc:
            report._fail(
                f"networks of run {run_id}", f"cannot list the networks of run {run_id}: {exc}"
            )
            return
        except Exception as exc:
            logger.exception("could not read the network leases of run %s", run_id)
            report._fail(f"networks of run {run_id}", f"cannot read the network leases: {exc}")
            return
        by_name = {lease.network_name: lease for lease in leases}
        kali = next((h for h in FIXED_ATTACKERS if h.target_side_host is not None), None)
        live_names = {network.name for network in live}
        for network in live:
            if network.name in (ATTACKER_PLANE_NETWORK, CALDERA_MGMT_NETWORK):
                continue  # never a target network, whatever its labels say
            if kali is not None:
                # An internal network with a member cannot be removed.
                self._networks.detach_attacker(kali, network.name, on_log=on_log)
            result = self._networks.remove(network.name, run_id=run_id, on_log=on_log)
            if result.code != 0:
                report._fail(network.name, f"failed to remove network {network.name}")
                continue
            report.networks_removed.append(network.name)
            self._release_network_lease(by_name.get(network.name), report)
        # A leased network that no longer exists is confirmed gone as well.
        for name, lease in by_name.items():
            if name not in live_names:
                self._release_network_lease(lease, report)

    def _release_network_lease(self, lease: NetworkLease | None, report: RunTeardownReport) -> None:
        if lease is None:
            return
        try:
            self._network_allocator.release(lease)
        except Exception as exc:
            logger.exception("could not release a network lease of run %s", report.run_id)
            report._fail(
                f"network lease of run {report.run_id}", f"cannot release network lease: {exc}"
            )


# ---------------------------------------------------------------------------
# Live lab configuration (shared with the provisioner)
# ---------------------------------------------------------------------------


def read_live_lab_config(engine: DockerEngineQuery) -> LiveLabConfig:
    """Read the live attacker-plane and mgmt subnets and the attacker addresses.

    A missing network or container reads as ``None`` (not a difference). An object that
    exists but whose value cannot be read reads as a marker string that never equals the
    setting, so it counts as drift (fail-closed). ``DockerUnavailable`` propagates.
    """
    import ipaddress

    def subnet_of(network: str) -> str | None:
        try:
            state = engine.inspect_network(network)
        except DockerObjectNotFound:
            return None
        for text in state.subnets:
            try:
                if isinstance(ipaddress.ip_network(text, strict=False), ipaddress.IPv4Network):
                    return text
            except ValueError:
                continue
        return "<unreadable>"

    def plane_ip_of(container: str) -> str | None:
        try:
            live = engine.inspect_container(container)
        except DockerObjectNotFound:
            return None
        for attachment in live.networks:
            if attachment.network_name == ATTACKER_PLANE_NETWORK:
                return attachment.ip or "<unreadable>"
        return "<not attached to the attacker plane>"

    by_name = {host.name: host for host in FIXED_ATTACKERS}
    return LiveLabConfig(
        attacker_plane_subnet=subnet_of(ATTACKER_PLANE_NETWORK),
        caldera_mgmt_subnet=subnet_of(CALDERA_MGMT_NETWORK),
        caldera_attacker_ip=plane_ip_of(by_name["caldera"].container),
        kali_attacker_ip=plane_ip_of(by_name["kali"].container),
    )


# ---------------------------------------------------------------------------
# Startup reconciliation
# ---------------------------------------------------------------------------


@dataclass
class StartupSweepReport:
    """Outcome of the startup hook, for the log and for callers."""

    engine_readable: bool = True
    runs_swept: list[int] = field(default_factory=list)
    run_reports: list[RunTeardownReport] = field(default_factory=list)
    address_leases_released: int = 0
    network_leases_released: int = 0
    drifts: list[LabConfigDrift] = field(default_factory=list)


def _run_id_of(labels: dict[str, str] | object) -> int | None:
    try:
        return int(labels.get(LABEL_RUN_ID, ""))  # type: ignore[union-attr]
    except (TypeError, ValueError):
        return None


def _terminal_run_ids(session_factory: SessionFactory, candidates: set[int]) -> list[int]:
    if not candidates:
        return []
    with session_factory() as session:
        rows = session.scalars(
            select(AgentRun.id).where(
                AgentRun.id.in_(candidates), AgentRun.status.in_(TERMINAL_RUN_STATUSES)
            )
        ).all()
        return sorted(int(run_id) for run_id in rows)


def _live_addresses_by_subnet(engine: DockerEngineQuery) -> dict[str, set[str]]:
    """Addresses attached on every managed target network, keyed by CIDR. May raise."""
    in_use: dict[str, set[str]] = {}
    managed = {LABEL_MANAGED: MANAGED_TRUE, LABEL_ROLE: ROLE_TARGET_NETWORK}
    for network in engine.list_networks(managed):
        members, _internal = engine.list_network_members(network.name)
        addresses = {m.ip for m in members if m.ip}
        for subnet in network.subnets:
            in_use.setdefault(subnet, set()).update(addresses)
    return in_use


def reconcile_lab_at_startup(
    session_factory: SessionFactory,
    *,
    engine: DockerEngineQuery | None = None,
    runtime: TargetRuntime | None = None,
    networks: LabNetworkManager | None = None,
    address_allocator: AddressAllocator | None = None,
    network_allocator: NetworkAllocator | None = None,
) -> StartupSweepReport:
    """Startup sweep of the dynamic lab. Never raises: every failure is logged.

    1. Remove the target containers, Run_Volumes and Target_Networks of Runs in a terminal
       status (requirement 14.7), releasing their leases like a normal teardown.
    2. Reconcile the address and subnet leases against the live Engine (requirements 9.7,
       22.13).
    3. Compare the lab configuration with the live Engine once and log one error per
       difference (requirement 19.12). It never blocks the startup.

    When the Engine cannot be read nothing is swept and no lease is released.
    """
    report = StartupSweepReport()
    try:
        engine = engine or DockerSdkEngineQuery.from_env()
    except DockerUnavailable as exc:
        report.engine_readable = False
        logger.warning("lab startup sweep skipped: the Docker Engine cannot be read (%s)", exc)
        return report

    addresses = address_allocator or AddressAllocator(session_factory)  # type: ignore[arg-type]
    subnets = network_allocator or NetworkAllocator(session_factory, engine)  # type: ignore[arg-type]
    teardown = LabTeardown(
        engine=engine,
        runtime=runtime or DockerCliTargetRuntime(),
        networks=networks or DockerCliLabNetworkManager(engine),
        address_allocator=addresses,
        network_allocator=subnets,
        target_store=RunTargetStore(session_factory),
        target_writer=RunTargetWriter(session_factory),
    )

    try:
        report.runs_swept = _sweep_terminal_runs(session_factory, engine, teardown, report)
    except Exception:
        logger.exception("lab startup sweep of terminal runs failed; continuing")

    try:
        report.address_leases_released = addresses.reconcile(_live_addresses_by_subnet(engine))
        report.network_leases_released = subnets.reconcile(engine.list_subnets_in_use())
    except DockerUnavailable as exc:
        logger.warning("lease reconciliation skipped: the Docker Engine cannot be read (%s)", exc)
    except Exception:
        logger.exception("lease reconciliation failed; continuing")

    try:
        report.drifts = diff_lab_config(read_live_lab_config(engine))
    except DockerUnavailable as exc:
        logger.warning(
            "lab configuration check skipped: the Docker Engine cannot be read (%s)", exc
        )
    except Exception:
        logger.exception("lab configuration check failed; continuing")
    for drift in report.drifts:
        logger.error(
            "lab configuration drift: %s is configured as %s but the live value is %s",
            drift.setting,
            drift.configured,
            drift.live,
        )
    return report


def _sweep_terminal_runs(
    session_factory: SessionFactory,
    engine: DockerEngineQuery,
    teardown: LabTeardown,
    report: StartupSweepReport,
) -> list[int]:
    candidates: set[int] = set()
    try:
        for target in engine.list_containers(
            {LABEL_MANAGED: MANAGED_TRUE, LABEL_ROLE: ROLE_TARGET}
        ):
            run_id = _run_id_of(target.labels)
            if run_id is not None:
                candidates.add(run_id)
        for network in engine.list_networks(
            {LABEL_MANAGED: MANAGED_TRUE, LABEL_ROLE: ROLE_TARGET_NETWORK}
        ):
            run_id = _run_id_of(network.labels)
            if run_id is not None:
                candidates.add(run_id)
    except DockerUnavailable as exc:
        logger.warning("lab startup sweep skipped: the Docker Engine cannot be read (%s)", exc)
        report.engine_readable = False
        return []
    # Runs whose containers are gone but whose volumes or rows are still open.
    candidates |= RunTargetStore(session_factory).open_run_ids()

    swept: list[int] = []
    for run_id in _terminal_run_ids(session_factory, candidates):
        run_report = teardown.teardown_run(run_id)
        report.run_reports.append(run_report)
        swept.append(run_id)
        if run_report.clean:
            logger.info("startup sweep removed the lab resources of terminal run %s", run_id)
        else:
            logger.warning(
                "startup sweep left resources of terminal run %s: %s",
                run_id,
                "; ".join(run_report.remaining),
            )
    return swept

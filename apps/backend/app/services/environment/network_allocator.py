"""Per-Run subnet leasing for the target-side networks (Decisions I and J).

:class:`NetworkAllocator` leases one ``/24`` of ``TARGET_NETWORK_POOL`` to every network of an
:class:`ApprovedNetworkPlan`. The leasing is transactional, race-safe and all or nothing:

* Candidates are the pool cut into ``/24`` subnets, minus ``RESERVED_SUBNETS``.
* A candidate is free when no active or quarantined lease holds it and it overlaps no subnet
  that the Docker Engine reports in use (every network, any owner, so the subnet of
  ``sticks-app-network`` and any user network are respected without a special case).
* The plan's subnet hint only decides which free subnet is tried first, on the first attempt.
  It is re-checked against the database and the live Docker state inside the allocator and is
  never trusted as a lease. The partial unique indexes of ``target_network_leases`` decide a
  race between concurrent Runs and the loser retries without hints.
* All leases of a call are inserted in one transaction, so a failure grants nothing.

The raw agent output never reaches this module: ``lease`` accepts only an
:class:`ApprovedNetworkPlan` whose seal verifies.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import logging
from collections.abc import Callable, Collection, Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.domain import AgentRun, TargetNetworkLease
from app.models.enums import AgentRunStatus
from app.services.containment.docker_engine_query import DockerEngineQuery, DockerUnavailable
from app.services.environment.lab_topology import (
    RESERVED_SUBNETS,
    TARGET_NETWORK_POOL,
    TARGET_NETWORK_PREFIX,
    LeaseState,
    NetworkLease,
    target_network_name,
)
from app.services.environment.network_plan_validator import ApprovedNetworkPlan

__all__ = [
    "NetworkAllocator",
    "NetworkAlreadyLeased",
    "SubnetPoolExhausted",
    "TooManyNetworks",
    "UnapprovedPlan",
]

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Session]

_LIVE_STATES = (LeaseState.ACTIVE.value, LeaseState.QUARANTINED.value)
_TERMINAL_RUN_STATUSES = frozenset(
    {AgentRunStatus.COMPLETED, AgentRunStatus.FAILED, AgentRunStatus.ABORTED}
)


class UnapprovedPlan(Exception):
    """The argument is not an ``ApprovedNetworkPlan`` or its seal does not verify."""


class TooManyNetworks(Exception):
    """The plan has more networks than ``MAX_TARGET_NETWORKS_PER_RUN``."""

    def __init__(self, count: int, maximum: int) -> None:
        super().__init__(f"plan has {count} networks, the maximum is {maximum}")
        self.count = count
        self.maximum = maximum


class SubnetPoolExhausted(Exception):
    """The pool has fewer free subnets than the plan has networks (or every attempt lost a race)."""

    def __init__(self, needed: int, available: int, network_keys: tuple[str, ...]) -> None:
        super().__init__(
            f"subnet pool exhausted: {needed} subnet(s) needed for networks "
            f"{', '.join(network_keys)}, {available} free"
        )
        self.needed = needed
        self.available = available
        self.network_keys = network_keys


class NetworkAlreadyLeased(Exception):
    """The Run already holds an active lease for a network key of the plan."""

    def __init__(self, run_id: int, network_keys: tuple[str, ...]) -> None:
        super().__init__(f"run {run_id} already holds active leases for {', '.join(network_keys)}")
        self.run_id = run_id
        self.network_keys = network_keys


def _utcnow() -> dt.datetime:
    # Naive UTC, like the rest of the models.
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _gateway(subnet: ipaddress.IPv4Network) -> str:
    return str(subnet.network_address + 1)


def _overlaps_any(subnet: ipaddress.IPv4Network, others: Iterable[ipaddress.IPv4Network]) -> bool:
    return any(subnet.overlaps(other) for other in others)


def _to_lease(row: TargetNetworkLease) -> NetworkLease:
    return NetworkLease(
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


class NetworkAllocator:
    """Leases, quarantines, relocates and releases the subnets of the target-side networks."""

    def __init__(
        self,
        session_factory: SessionFactory,
        docker_query: DockerEngineQuery,
        *,
        max_attempts: int | None = None,
        max_networks: int | None = None,
    ) -> None:
        settings = get_settings()
        self._session_factory = session_factory
        self._docker = docker_query
        self._max_attempts = (
            max_attempts if max_attempts is not None else settings.max_allocation_attempts
        )
        self._max_networks = (
            max_networks if max_networks is not None else settings.max_target_networks_per_run
        )

    # ------------------------------------------------------------------ reads

    @staticmethod
    def _candidates() -> list[ipaddress.IPv4Network]:
        """Ascending ``/24`` subnets of the pool that overlap no reserved subnet."""
        return [
            subnet
            for subnet in TARGET_NETWORK_POOL.subnets(new_prefix=TARGET_NETWORK_PREFIX)
            if not _overlaps_any(subnet, RESERVED_SUBNETS)
        ]

    def _live_subnets_in_use(self) -> set[ipaddress.IPv4Network]:
        """IPv4 subnets in use by any Docker network. Raises ``DockerUnavailable`` if unreadable."""
        live: set[ipaddress.IPv4Network] = set()
        for text in self._docker.list_subnets_in_use():
            try:
                network = ipaddress.ip_network(text, strict=False)
            except ValueError as exc:
                raise DockerUnavailable(
                    f"unreadable subnet reported by the engine: {text!r}"
                ) from exc
            if isinstance(network, ipaddress.IPv4Network):
                live.add(network)
        return live

    @staticmethod
    def _db_subnets_in_use(session: Session) -> set[ipaddress.IPv4Network]:
        rows = session.execute(
            select(TargetNetworkLease.subnet).where(TargetNetworkLease.state.in_(_LIVE_STATES))
        ).scalars()
        return {ipaddress.IPv4Network(subnet) for subnet in rows}

    def _free_subnets(self, session: Session) -> list[ipaddress.IPv4Network]:
        # Read the engine first: if it cannot be read nothing is leased.
        live = self._live_subnets_in_use()
        used_db = self._db_subnets_in_use(session)
        return [
            subnet
            for subnet in self._candidates()
            if subnet not in used_db and not _overlaps_any(subnet, live)
        ]

    # ------------------------------------------------------------------ lease

    def lease(self, run_id: int, plan: ApprovedNetworkPlan) -> list[NetworkLease]:
        """Lease one subnet per network of ``plan``, all or nothing.

        Raises ``UnapprovedPlan``, ``TooManyNetworks``, ``SubnetPoolExhausted``,
        ``NetworkAlreadyLeased`` or ``DockerUnavailable``. Nothing is granted on any of them.
        """
        if not isinstance(plan, ApprovedNetworkPlan) or not plan.verify_seal():
            raise UnapprovedPlan("network plan is not approved or its seal does not verify")
        if len(plan.networks) > self._max_networks:
            raise TooManyNetworks(len(plan.networks), self._max_networks)
        keys = tuple(net.network_key for net in plan.networks)

        for attempt in range(1, self._max_attempts + 1):
            with self._session_factory() as session:
                try:
                    run = session.get(AgentRun, run_id)
                    if run is None:
                        raise LookupError(f"agent run {run_id} does not exist")
                    held = session.execute(
                        select(TargetNetworkLease.network_key).where(
                            TargetNetworkLease.run_id == run_id,
                            TargetNetworkLease.state == LeaseState.ACTIVE.value,
                            TargetNetworkLease.network_key.in_(keys),
                        )
                    ).scalars()
                    already = tuple(sorted(held))
                    if already:
                        raise NetworkAlreadyLeased(run_id, already)

                    free = self._free_subnets(session)
                    if len(free) < len(plan.networks):
                        raise SubnetPoolExhausted(len(plan.networks), len(free), keys)

                    chosen, honored = self._choose(plan, free, first_attempt=attempt == 1)
                    rows = [
                        TargetNetworkLease(
                            run_id=run_id,
                            campaign_id=run.campaign_id,
                            network_key=net.network_key,
                            network_name=target_network_name(run_id, net.network_key),
                            subnet=str(chosen[net.network_key]),
                            gateway=_gateway(chosen[net.network_key]),
                            attacker_reachable=net.attacker_reachable,
                            depth=net.depth,
                            rationale=net.rationale,
                            plan_source=plan.source,
                            hint_cidr=(
                                str(plan.subnet_hints[net.network_key])
                                if net.network_key in plan.subnet_hints
                                else None
                            ),
                            hint_honored=honored.get(net.network_key),
                            state=LeaseState.ACTIVE.value,
                            leased_at=_utcnow(),
                        )
                        for net in plan.networks
                    ]
                    session.add_all(rows)
                    session.flush()
                    leases = [_to_lease(row) for row in rows]
                    session.commit()
                    return leases
                except IntegrityError:
                    # Another Run took one of the subnets between the read and the insert.
                    session.rollback()
                    logger.info("subnet lease race lost for run %s (attempt %s)", run_id, attempt)
                except BaseException:
                    session.rollback()
                    raise
        raise SubnetPoolExhausted(len(plan.networks), 0, keys)

    @staticmethod
    def _choose(
        plan: ApprovedNetworkPlan,
        free: list[ipaddress.IPv4Network],
        *,
        first_attempt: bool,
    ) -> tuple[dict[str, ipaddress.IPv4Network], dict[str, bool]]:
        """Pass 1 honors the free hints (first attempt only), pass 2 takes the lowest free."""
        free_set = set(free)
        taken: set[ipaddress.IPv4Network] = set()
        chosen: dict[str, ipaddress.IPv4Network] = {}
        honored: dict[str, bool] = {}
        for net in plan.networks:
            hint = plan.subnet_hints.get(net.network_key)
            if first_attempt and hint is not None and hint in free_set and hint not in taken:
                chosen[net.network_key] = hint
                taken.add(hint)
                honored[net.network_key] = True
        for net in plan.networks:
            if net.network_key in chosen:
                continue
            others_hints = {
                hint for key, hint in plan.subnet_hints.items() if key != net.network_key
            }
            pick = next((s for s in free if s not in taken and s not in others_hints), None)
            if pick is None:
                # Every remaining subnet is another network's hint: free.count >= networks
                # guarantees one exists once that preference is dropped.
                pick = next(s for s in free if s not in taken)
            chosen[net.network_key] = pick
            taken.add(pick)
            if net.network_key in plan.subnet_hints:
                honored[net.network_key] = False
        return chosen, honored

    # ------------------------------------------------------- state transitions

    def quarantine(self, lease: NetworkLease, reason: str) -> None:
        """Keep the subnet out of the pool until ``reconcile`` confirms it is free."""
        with self._session_factory() as session:
            row = session.get(TargetNetworkLease, lease.id)
            if row is None or row.state == LeaseState.RELEASED.value:
                return
            row.state = LeaseState.QUARANTINED.value
            session.commit()
        logger.warning(
            "subnet %s of run %s network %s quarantined: %s",
            lease.subnet,
            lease.run_id,
            lease.network_key,
            reason,
        )

    def relocate(self, lease: NetworkLease) -> NetworkLease:
        """Quarantine ``lease`` and lease a new subnet for the same ``(run, network_key)``.

        The hint is never tried again. Raises ``SubnetPoolExhausted`` and keeps the old
        lease quarantined when no subnet can be leased.
        """
        for _ in range(self._max_attempts):
            with self._session_factory() as session:
                try:
                    old = session.get(TargetNetworkLease, lease.id)
                    if old is None:
                        raise LookupError(f"network lease {lease.id} does not exist")
                    free = [
                        s
                        for s in self._free_subnets(session)
                        if s != ipaddress.IPv4Network(old.subnet)
                    ]
                    if not free:
                        old.state = LeaseState.QUARANTINED.value
                        session.commit()
                        raise SubnetPoolExhausted(1, 0, (old.network_key,))
                    subnet = free[0]
                    old.state = LeaseState.QUARANTINED.value
                    session.flush()  # frees the (run_id, network_key) active slot
                    new = TargetNetworkLease(
                        run_id=old.run_id,
                        campaign_id=old.campaign_id,
                        network_key=old.network_key,
                        network_name=old.network_name,
                        subnet=str(subnet),
                        gateway=_gateway(subnet),
                        attacker_reachable=old.attacker_reachable,
                        depth=old.depth,
                        rationale=old.rationale,
                        plan_source=old.plan_source,
                        hint_cidr=old.hint_cidr,
                        hint_honored=False if old.hint_cidr else None,
                        state=LeaseState.ACTIVE.value,
                        leased_at=_utcnow(),
                    )
                    session.add(new)
                    session.flush()
                    result = _to_lease(new)
                    session.commit()
                    return result
                except IntegrityError:
                    session.rollback()
                except BaseException:
                    session.rollback()
                    raise
        # Every attempt lost a race: quarantine the old lease and give up.
        self.quarantine(lease, "relocation attempts exhausted")
        raise SubnetPoolExhausted(1, 0, (lease.network_key,))

    def release(self, lease: NetworkLease) -> None:
        """Release one lease. Call only after the network is confirmed removed."""
        with self._session_factory() as session:
            row = session.get(TargetNetworkLease, lease.id)
            if row is None or row.state == LeaseState.RELEASED.value:
                return
            row.state = LeaseState.RELEASED.value
            row.released_at = _utcnow()
            session.commit()

    def active_leases(self, run_id: int) -> list[NetworkLease]:
        """The ``ACTIVE`` leases of the Run, ordered by network key (read only)."""
        with self._session_factory() as session:
            rows = (
                session.execute(
                    select(TargetNetworkLease)
                    .where(
                        TargetNetworkLease.run_id == run_id,
                        TargetNetworkLease.state == LeaseState.ACTIVE.value,
                    )
                    .order_by(TargetNetworkLease.network_key)
                )
                .scalars()
                .all()
            )
            return [_to_lease(row) for row in rows]

    def release_run(self, run_id: int) -> int:
        """Release every active lease of the Run. Quarantined leases wait for ``reconcile``."""
        with self._session_factory() as session:
            rows = (
                session.execute(
                    select(TargetNetworkLease).where(
                        TargetNetworkLease.run_id == run_id,
                        TargetNetworkLease.state == LeaseState.ACTIVE.value,
                    )
                )
                .scalars()
                .all()
            )
            now = _utcnow()
            for row in rows:
                row.state = LeaseState.RELEASED.value
                row.released_at = now
            session.commit()
            return len(rows)

    def reconcile(self, live_subnets_in_use: Collection[Any]) -> int:
        """Startup sweep. Returns the number of leases released.

        Releases a quarantined lease and an active lease whose Run is terminal, when
        the subnet overlaps no subnet in ``live_subnets_in_use``. IPv6 entries are ignored.
        """
        live: set[ipaddress.IPv4Network] = set()
        for entry in live_subnets_in_use:
            network = (
                entry
                if isinstance(entry, ipaddress.IPv4Network | ipaddress.IPv6Network)
                else (ipaddress.ip_network(str(entry), strict=False))
            )
            if isinstance(network, ipaddress.IPv4Network):
                live.add(network)
        released = 0
        with self._session_factory() as session:
            rows = (
                session.execute(
                    select(TargetNetworkLease).where(TargetNetworkLease.state.in_(_LIVE_STATES))
                )
                .scalars()
                .all()
            )
            now = _utcnow()
            for row in rows:
                if _overlaps_any(ipaddress.IPv4Network(row.subnet), live):
                    continue
                if row.state == LeaseState.ACTIVE.value:
                    run = session.get(AgentRun, row.run_id)
                    if run is not None and run.status not in _TERMINAL_RUN_STATUSES:
                        continue
                row.state = LeaseState.RELEASED.value
                row.released_at = now
                released += 1
            session.commit()
        return released

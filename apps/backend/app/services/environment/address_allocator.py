"""Collision-free address leasing inside a leased Target_Network (Decision C-IP).

One call to :meth:`AddressAllocator.lease` leases ONE address on ONE already-leased
network. A target that joins N networks calls it N times.

The database decides races (partial unique index on ``(subnet, ip)`` for ``active`` and
``quarantined`` rows). The live Docker read keeps the allocator from handing out an address
that a container already holds. If Docker cannot be read, :class:`DockerUnavailable`
propagates and no lease is granted: "cannot verify" never becomes "free".
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import logging
from collections.abc import Callable, Iterable, Mapping

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.domain import TargetIpLease, TargetNetworkLease
from app.services.containment.docker_engine_query import (
    DockerEngineQuery,
    DockerObjectNotFound,
    DockerUnavailable,
)
from app.services.environment.lab_topology import (
    TARGET_HOSTS,
    AddressLease,
    LeaseState,
    target_network_name,
)

logger = logging.getLogger(__name__)

_LIVE_STATES = (LeaseState.ACTIVE.value, LeaseState.QUARANTINED.value)


class PoolExhausted(RuntimeError):
    """No free address is left in the Target_Pool of a leased network."""

    def __init__(self, network_key: str, subnet: ipaddress.IPv4Network) -> None:
        super().__init__(f"target pool of network '{network_key}' ({subnet}) is exhausted")
        self.network_key = network_key
        self.subnet = subnet


class NetworkLeaseNotFound(LookupError):
    """The Run holds no active network lease for the requested ``network_key``/subnet."""


def _default_session_factory() -> Session:
    from app.db.session import SessionLocal

    return SessionLocal()


def _to_lease(row: TargetIpLease) -> AddressLease:
    return AddressLease(
        id=row.id,
        run_id=row.run_id,
        role_key=row.role_key,
        network_key=row.network_key,
        subnet=ipaddress.IPv4Network(row.subnet),
        ip=row.ip,
        state=LeaseState(row.state),
    )


def target_pool(subnet: ipaddress.IPv4Network) -> list[str]:
    """Target_Pool of a leased /24: ``.100`` to ``.199``, ascending."""
    base = int(subnet.network_address)
    return [str(ipaddress.IPv4Address(base + n)) for n in TARGET_HOSTS]


class AddressAllocator:
    """Persisted address leases. Each public method runs in its own transaction."""

    def __init__(
        self,
        session_factory: Callable[[], Session] | None = None,
        *,
        max_attempts: int | None = None,
    ) -> None:
        self._session_factory = session_factory or _default_session_factory
        self._max_attempts = (
            max_attempts if max_attempts is not None else get_settings().max_allocation_attempts
        )

    def lease(
        self,
        run_id: int,
        role_key: str,
        network_key: str,
        subnet: ipaddress.IPv4Network,
        *,
        docker_query: DockerEngineQuery,
    ) -> AddressLease:
        """Lease the lowest free address of the Target_Pool of ``subnet``.

        Idempotent per ``(run_id, role_key, network_key)``: an existing ``active`` lease is
        returned unchanged (quarantine it first to get another address).

        Raises :class:`PoolExhausted`, :class:`NetworkLeaseNotFound` or
        :class:`DockerUnavailable` (the latter also when the network does not exist).
        """
        pool = target_pool(subnet)
        for _attempt in range(self._max_attempts):
            with self._session_factory() as session:
                try:
                    net = session.execute(
                        select(TargetNetworkLease).where(
                            TargetNetworkLease.run_id == run_id,
                            TargetNetworkLease.network_key == network_key,
                            TargetNetworkLease.subnet == str(subnet),
                            TargetNetworkLease.state == LeaseState.ACTIVE.value,
                        )
                    ).scalar_one_or_none()
                    if net is None:
                        raise NetworkLeaseNotFound(
                            f"run {run_id} has no active lease of network '{network_key}' ({subnet})"
                        )
                    existing = session.execute(
                        select(TargetIpLease).where(
                            TargetIpLease.run_id == run_id,
                            TargetIpLease.role_key == role_key,
                            TargetIpLease.network_key == network_key,
                            TargetIpLease.state == LeaseState.ACTIVE.value,
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        return _to_lease(existing)

                    used_db = set(
                        session.execute(
                            select(TargetIpLease.ip).where(
                                TargetIpLease.subnet == str(subnet),
                                TargetIpLease.state.in_(_LIVE_STATES),
                            )
                        ).scalars()
                    )
                    used_live = self._live_addresses(
                        docker_query, net.network_name or target_network_name(run_id, network_key)
                    )
                    candidate = next(
                        (ip for ip in pool if ip not in used_db and ip not in used_live), None
                    )
                    if candidate is None:
                        raise PoolExhausted(network_key, subnet)

                    row = TargetIpLease(
                        run_id=run_id,
                        role_key=role_key,
                        network_key=network_key,
                        network_lease_id=net.id,
                        subnet=str(subnet),
                        ip=candidate,
                        state=LeaseState.ACTIVE.value,
                    )
                    session.add(row)
                    session.commit()
                    return _to_lease(row)
                except IntegrityError:
                    session.rollback()  # taken between read and insert; read again
                    logger.info(
                        "address %s on %s was taken concurrently; retrying", subnet, role_key
                    )
        raise PoolExhausted(network_key, subnet)

    @staticmethod
    def _live_addresses(docker_query: DockerEngineQuery, network_name: str) -> set[str]:
        try:
            members, _internal = docker_query.list_network_members(network_name)
        except DockerObjectNotFound as exc:
            raise DockerUnavailable(f"network {network_name} not found while leasing") from exc
        return {m.ip for m in members if m.ip}

    def quarantine(self, lease: AddressLease, reason: str) -> None:
        """Keep the address out of the pool until :meth:`reconcile` confirms it is free."""
        with self._session_factory() as session:
            result = session.execute(
                update(TargetIpLease)
                .where(
                    TargetIpLease.id == lease.id,
                    TargetIpLease.state == LeaseState.ACTIVE.value,
                )
                .values(state=LeaseState.QUARANTINED.value)
            )
            session.commit()
        logger.warning(
            "address lease %s (%s on %s) quarantined: %s", lease.id, lease.ip, lease.subnet, reason
        )
        if result.rowcount == 0:  # type: ignore[attr-defined]
            logger.info("address lease %s was not active; nothing to quarantine", lease.id)

    def release_run(self, run_id: int, *, except_roles: Iterable[str] = ()) -> int:
        """Release the ``active`` address leases of the Run; return how many.

        The caller must call this only after the containers are confirmed removed. The
        leases of ``except_roles`` (containers that could not be removed) stay active.
        Quarantined leases are left for :meth:`reconcile`.
        """
        keep = tuple(except_roles)
        with self._session_factory() as session:
            conditions = [
                TargetIpLease.run_id == run_id,
                TargetIpLease.state == LeaseState.ACTIVE.value,
            ]
            if keep:
                conditions.append(TargetIpLease.role_key.not_in(keep))
            result = session.execute(
                update(TargetIpLease)
                .where(*conditions)
                .values(
                    state=LeaseState.RELEASED.value,
                    released_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
                )
            )
            session.commit()
            return int(result.rowcount or 0)  # type: ignore[attr-defined]

    def reconcile(self, live_in_use: Mapping[ipaddress.IPv4Network | str, Iterable[str]]) -> int:
        """Startup sweep: release quarantined leases whose address no container holds.

        ``live_in_use`` maps a subnet (network object or CIDR string) to the addresses
        currently attached on it. A quarantined subnet absent from the mapping counts as
        "no address in use". Returns the number of leases released.
        """
        live = {str(subnet): set(ips) for subnet, ips in live_in_use.items()}
        released = 0
        with self._session_factory() as session:
            rows = session.execute(
                select(TargetIpLease).where(TargetIpLease.state == LeaseState.QUARANTINED.value)
            ).scalars()
            now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
            for row in list(rows):
                if row.ip not in live.get(row.subnet, set()):
                    row.state = LeaseState.RELEASED.value
                    row.released_at = now
                    released += 1
            session.commit()
        return released

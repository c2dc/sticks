"""Target registry: expected targets, live snapshot value types and the expected/discovered diff.

Decision C of the dynamic target provisioning design. A Run registers the targets it
*intends* to create in ``run_targets`` (intent) and the Docker Engine reports the ones that
exist (fact). This module holds:

- the live value types, re-exported from ``containment.docker_engine_query`` (defined there
  by task 2.1, never redefined here);
- :class:`SafetyDecisionPoint` and :class:`LiveSnapshot`, the fresh read taken by the
  ``SafetyGate`` at each decision;
- :class:`RunTargetRecord` and :class:`RunTargetStore`, the read of the expected targets
  (rows of ``run_targets`` that are not in status ``removed``);
- :func:`diff_targets`, the pure comparison of expected and discovered targets (Req. 8.3, 8.4).

Nothing here caches: every call reads the database or the snapshot it is given.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from sqlalchemy import select

from app.models.domain import RunTarget
from app.services.containment.docker_engine_query import (
    DockerEngineQuery,
    DockerObjectNotFound,
    DockerSdkEngineQuery,
    DockerUnavailable,
    LiveNetworkState,
    LiveTargetState,
    NetworkAttachment,
    NetworkMember,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

__all__ = [
    "FAILED_STATUS",
    "REMOVED_STATUS",
    "STATUS_ORDER",
    "TARGET_LABEL_MANAGED",
    "TARGET_LABEL_RUN_ID",
    "TARGET_LABEL_TARGET_ROLE",
    "DockerEngineQuery",
    "DockerObjectNotFound",
    "DockerSdkEngineQuery",
    "DockerUnavailable",
    "LiveNetworkState",
    "LiveSnapshot",
    "LiveTargetState",
    "NetworkAttachment",
    "NetworkMember",
    "RunTargetRecord",
    "RunTargetStore",
    "RunTargetWriter",
    "SafetyDecisionPoint",
    "TargetDiff",
    "diff_targets",
]

REMOVED_STATUS = "removed"
TARGET_LABEL_MANAGED = "sticks.managed"
TARGET_LABEL_RUN_ID = "sticks.run_id"
TARGET_LABEL_TARGET_ROLE = "sticks.target_role"


class SafetyDecisionPoint(StrEnum):
    EGRESS_OPEN_PRE = "egress_open_pre"
    EGRESS_OPEN_POST = "egress_open_post"
    EGRESS_CLOSE = "egress_close"
    REISOLATE = "reisolate"
    ISOLATION_PREFLIGHT = "isolation_preflight"
    OPERATION_PREFLIGHT = "operation_preflight"
    TEARDOWN = "teardown"


@dataclass(frozen=True)
class LiveSnapshot:
    """One fresh read of the Docker Engine for a Run, taken at one decision point.

    ``status`` is ``unverifiable`` when the Engine could not be read completely (error,
    timeout, unreachable). An unverifiable snapshot carries no targets, no networks and no
    members, and no check approves anything on it.
    """

    run_id: int
    decision_point: SafetyDecisionPoint
    taken_at: datetime  # naive UTC, project convention
    status: Literal["ok", "unverifiable"]
    error: str | None = None
    # Discovered by label ``sticks.run_id`` and ``sticks.role=target``.
    targets: tuple[LiveTargetState, ...] = ()
    # The attacker plane plus the target-side networks discovered by label ``sticks.run_id``.
    networks: tuple[LiveNetworkState, ...] = ()
    # Keyed by real network name, for every network of ``networks``.
    attack_network_members: Mapping[str, tuple[NetworkMember, ...]] = field(default_factory=dict)

    @property
    def verifiable(self) -> bool:
        return self.status == "ok"


@dataclass(frozen=True)
class RunTargetRecord:
    """The part of a ``run_targets`` row the safety layer needs (intent, not fact)."""

    id: int
    run_id: int
    role_key: str
    container_name: str
    container_id: str | None
    status: str


class RunTargetStore:
    """Reads the expected targets of a Run from ``run_targets`` (rows not in status ``removed``)."""

    def __init__(
        self, session_factory: Callable[[], AbstractContextManager[Session]] | None = None
    ):
        self._session_factory = session_factory

    def _open(self) -> AbstractContextManager[Session]:
        if self._session_factory is not None:
            return self._session_factory()
        from app.db.session import SessionLocal  # lazy: keep the module importable without a DB

        return SessionLocal()

    def open_run_ids(self) -> set[int]:
        """Ids of the Runs that still have a ``run_targets`` row not in status ``removed``."""
        with self._open() as session:
            rows = session.scalars(
                select(RunTarget.run_id).where(RunTarget.status != REMOVED_STATUS).distinct()
            ).all()
            return {int(run_id) for run_id in rows}

    def expected_targets(self, run_id: int) -> list[RunTargetRecord]:
        """Every target of the Run that is not ``removed``, ordered by ``role_key``."""
        with self._open() as session:
            rows = session.scalars(
                select(RunTarget)
                .where(RunTarget.run_id == run_id, RunTarget.status != REMOVED_STATUS)
                .order_by(RunTarget.role_key)
            ).all()
            return [
                RunTargetRecord(
                    id=row.id,
                    run_id=row.run_id,
                    role_key=row.role_key,
                    container_name=row.container_name,
                    container_id=row.container_id,
                    status=row.status,
                )
                for row in rows
            ]


#: Forward-only statuses of a ``run_targets`` row. ``failed`` and ``removed`` are reachable
#: from any status and are not part of the order.
STATUS_ORDER: tuple[str, ...] = (
    "planned",
    "image_resolved",
    "prepared",
    "created",
    "attached",
    "isolated_verified",
)
FAILED_STATUS = "failed"
_WRITABLE_FIELDS = frozenset(
    {
        "container_id",
        "image_ref",
        "image_digest",
        "image_source",
        "prepared_image_ref",
        "build_hash",
        "preparation",
        "removed_at",
    }
)


def _record_of(row: RunTarget) -> RunTargetRecord:
    return RunTargetRecord(
        id=row.id,
        run_id=row.run_id,
        role_key=row.role_key,
        container_name=row.container_name,
        container_id=row.container_id,
        status=row.status,
    )


class RunTargetWriter:
    """Registers the intent of a target and moves its status forward only (Req. 8.2).

    The row is written **before** the container exists. ``advance`` never moves a status
    backwards: the only transitions to a lower or unordered status are ``failed`` and
    ``removed`` (terminal for this writer: a ``removed`` row is never changed again).
    """

    def __init__(
        self, session_factory: Callable[[], AbstractContextManager[Session]] | None = None
    ):
        self._session_factory = session_factory

    def _open(self) -> AbstractContextManager[Session]:
        if self._session_factory is not None:
            return self._session_factory()
        from app.db.session import SessionLocal  # lazy: keep the module importable without a DB

        return SessionLocal()

    def register(
        self,
        run_id: int,
        campaign_id: str,
        role_key: str,
        container_name: str,
        spec: Mapping[str, object],
        step_ids: Sequence[str],
    ) -> RunTargetRecord:
        """Insert the ``planned`` row of ``(run_id, role_key)``, or return the existing one."""
        with self._open() as session:
            row = session.scalars(
                select(RunTarget).where(RunTarget.run_id == run_id, RunTarget.role_key == role_key)
            ).one_or_none()
            if row is None:
                row = RunTarget(
                    run_id=run_id,
                    campaign_id=campaign_id,
                    role_key=role_key,
                    container_name=container_name,
                    status=STATUS_ORDER[0],
                    spec=dict(spec),
                    step_ids=list(step_ids),
                )
                session.add(row)
                session.commit()
                session.refresh(row)
            return _record_of(row)

    def advance(
        self, run_id: int, role_key: str, status: str, **fields: object
    ) -> RunTargetRecord | None:
        """Move the row to ``status`` (forward only) and store the given columns.

        Returns the updated record, or ``None`` when the row does not exist or the move is
        refused (a lower status, an unknown status, or a ``removed`` row). Columns outside
        the writable set raise ``ValueError``.
        """
        unknown = set(fields) - _WRITABLE_FIELDS
        if unknown:
            raise ValueError(f"run_targets columns are not writable here: {sorted(unknown)}")
        if status not in (*STATUS_ORDER, FAILED_STATUS, REMOVED_STATUS):
            return None
        with self._open() as session:
            row = session.scalars(
                select(RunTarget).where(RunTarget.run_id == run_id, RunTarget.role_key == role_key)
            ).one_or_none()
            if row is None or row.status == REMOVED_STATUS:
                return None
            if status in STATUS_ORDER:
                current = STATUS_ORDER.index(row.status) if row.status in STATUS_ORDER else None
                # ``failed`` is not part of the order: a failed row is not revived.
                if current is None or STATUS_ORDER.index(status) < current:
                    return None
            for column, value in fields.items():
                setattr(row, column, value)
            row.status = status
            session.commit()
            session.refresh(row)
            return _record_of(row)


@dataclass(frozen=True)
class TargetDiff:
    """Union comparison of expected and discovered targets (Req. 8.4)."""

    expected_not_discovered: tuple[str, ...] = ()
    discovered_not_expected: tuple[str, ...] = ()
    expected_not_running: tuple[str, ...] = ()

    @property
    def clean(self) -> bool:
        return not (
            self.expected_not_discovered
            or self.discovered_not_expected
            or self.expected_not_running
        )


def diff_targets(
    expected: Iterable[RunTargetRecord], discovered: Sequence[LiveTargetState]
) -> TargetDiff:
    """Compare container names. Pure: it reads only its arguments."""
    expected_names = {e.container_name for e in expected if e.status != REMOVED_STATUS}
    by_name = {t.name: t for t in discovered}
    return TargetDiff(
        expected_not_discovered=tuple(sorted(expected_names - by_name.keys())),
        discovered_not_expected=tuple(sorted(by_name.keys() - expected_names)),
        expected_not_running=tuple(
            sorted(n for n in expected_names & by_name.keys() if not by_name[n].running)
        ),
    )

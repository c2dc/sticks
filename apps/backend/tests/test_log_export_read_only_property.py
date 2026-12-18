"""Property test: exporting logs never changes stored data (task 13.4).

**Property 17: Export does not change stored data**

For any database state and any export request, the rows of ``agent_runs``,
``agent_phase_outputs``, ``phase_logs`` and ``stix_packages`` are identical
before and after ``LogExporter`` runs.

Runs against a throwaway SQLite file (never the user's database). Exports are
written to a temp directory outside the repository.

**Validates: Requirements 12.8**
"""

from __future__ import annotations

import datetime as dt
import shutil
import tempfile
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.base import Base, import_models
from app.db.session import create_db_engine
from app.models.domain import (
    AgentIteration,
    AgentPhaseOutput,
    AgentRun,
    PhaseLog,
    StixPackage,
)
from app.models.enums import AgentPhase, AgentRunStatus
from app.services.ai.termination import TerminationCode
from app.services.export.log_exporter import LogExporter
from app.services.stix.bundle_store import BundleStore

_TABLES = ("agent_runs", "agent_phase_outputs", "phase_logs", "stix_packages")
_TEXT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=10)
_SHA = st.text(alphabet="0123456789abcdef", min_size=64, max_size=64)
_WHEN = dt.datetime(2025, 1, 1, 12, 0, 0)


def _snapshot(session: Session) -> dict[str, list[tuple[Any, ...]]]:
    result: dict[str, list[tuple[Any, ...]]] = {}
    for table in _TABLES:
        rows = session.execute(text(f"SELECT * FROM {table} ORDER BY id")).all()  # noqa: S608
        result[table] = [tuple(row) for row in rows]
    return result


@settings(
    max_examples=10,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@given(
    statuses=st.lists(st.sampled_from(list(AgentRunStatus)), min_size=0, max_size=3),
    phases=st.lists(st.sampled_from(list(AgentPhase)), min_size=0, max_size=3),
    sha=_SHA,
    cause_code=st.sampled_from([c.value for c in TerminationCode]),
    note=_TEXT,
    include_stix=st.booleans(),
    select_subset=st.booleans(),
)
def test_export_does_not_change_stored_data(
    statuses: list[AgentRunStatus],
    phases: list[AgentPhase],
    sha: str,
    cause_code: str,
    note: str,
    include_stix: bool,
    select_subset: bool,
) -> None:
    """Property 17: table rows are identical before and after an export (Req. 12.8)."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="log_export_ro_"))
    engine = create_db_engine(
        Settings(database_url=f"sqlite:///{(tmp_dir / 'runs.db').as_posix()}")
    )
    try:
        import_models()
        Base.metadata.create_all(bind=engine)
        factory: sessionmaker[Session] = sessionmaker(
            bind=engine, autoflush=False, expire_on_commit=False, future=True
        )
        with factory() as session:
            session.add(
                StixPackage(version="18.0", name=note, source_url="https://x", sha256=sha)
            )
            run_ids: list[int] = []
            for index, status in enumerate(statuses):
                run = AgentRun(
                    campaign_id="campaign-1",
                    status=status,
                    max_iterations=3,
                    thread_id=f"thread-{index}",
                    error=note if index % 2 == 0 else None,
                    termination_cause={"code": cause_code} if index % 2 else None,
                    manifest={"stix_provenance": {"sha256": sha, "version": "18.0"}},
                )
                session.add(run)
                session.flush()
                run_ids.append(run.id)
                iteration = AgentIteration(run_id=run.id, index=0)
                session.add(iteration)
                session.flush()
                for attempt, phase in enumerate(phases, start=1):
                    session.add(
                        AgentPhaseOutput(
                            iteration_id=iteration.id, phase=phase, payload={"note": note}
                        )
                    )
                    session.add(
                        PhaseLog(
                            run_id=run.id,
                            phase=phase.value,
                            attempt=attempt,
                            status="ok",
                            started_at=_WHEN,
                            input_ref={},
                            entries=[{"message": note}],
                            errors=[],
                        )
                    )
            session.commit()

        with factory() as session:
            before = _snapshot(session)

        export_dir = tmp_dir / "exports"
        with factory() as session:
            exporter = LogExporter(
                session, output_dir=export_dir, bundle_store=BundleStore(tmp_dir / "bundles")
            )
            exporter.build(run_ids if select_subset and run_ids else None, include_stix)
            session.rollback()

        with factory() as session:
            after = _snapshot(session)

        assert after == before
    finally:
        engine.dispose()
        shutil.rmtree(tmp_dir, ignore_errors=True)

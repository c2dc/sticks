"""Property test for terminal Run causes (task 3.3).

**Property 1: Terminal Runs always carry a cause**

For any Run that reaches a terminal status through any transition (finish,
abort, fail, reconcile), the stored ``termination_cause`` is non-null and its
code belongs to ``TerminationCode``.

Runs against a throwaway SQLite file (never the user's database), through the
real ``RunStateStore`` and ``reconcile_orphans``.

**Validates: Requirements 1.7**
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.base import Base, import_models
from app.db.session import create_db_engine
from app.models.domain import AgentRun
from app.models.enums import AgentRunStatus
from app.services.ai.reconciler import reconcile_orphans
from app.services.ai.run_state import RunStateStore
from app.services.ai.termination import TerminationCode

_TERMINAL = {AgentRunStatus.COMPLETED, AgentRunStatus.FAILED, AgentRunStatus.ABORTED}
_NON_TERMINAL = [
    AgentRunStatus.PENDING,
    AgentRunStatus.RUNNING,
    AgentRunStatus.AWAITING_APPROVAL,
]
_TRANSITIONS = ["finish_completed", "finish_aborted", "abort_run", "fail", "reconcile"]
_TEXT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=12)


@settings(
    max_examples=10,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@given(
    transition=st.sampled_from(_TRANSITIONS),
    start=st.sampled_from(_NON_TERMINAL),
    phase=st.one_of(st.none(), _TEXT),
    code=_TEXT,
    cause_code=st.one_of(st.none(), _TEXT),
    error=st.one_of(st.none(), _TEXT),
)
def test_terminal_runs_always_carry_a_cause(
    transition: str,
    start: AgentRunStatus,
    phase: str | None,
    code: str,
    cause_code: str | None,
    error: str | None,
) -> None:
    """Property 1: every terminal transition stores a valid termination_cause (Req. 1.7)."""
    # Each transition is only reachable from some start statuses.
    if transition == "abort_run":
        start = AgentRunStatus.AWAITING_APPROVAL
    elif transition == "reconcile" and start == AgentRunStatus.AWAITING_APPROVAL:
        start = AgentRunStatus.RUNNING

    tmp_dir = Path(tempfile.mkdtemp(prefix="terminal_cause_"))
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
            run = AgentRun(
                campaign_id="campaign-1",
                status=start,
                max_iterations=3,
                thread_id="thread-1",
                current_phase=phase,
            )
            session.add(run)
            session.commit()
            run_id = run.id

        store = RunStateStore(factory)
        if transition == "finish_completed":
            assert store.finish(run_id, AgentRunStatus.COMPLETED, verdict_success=True)
        elif transition == "finish_aborted":
            assert store.finish(run_id, AgentRunStatus.ABORTED, verdict_success=False)
        elif transition == "abort_run":
            assert store.abort_run(run_id)
        elif transition == "fail":
            assert store.fail(run_id, phase, code, cause_code, error)
        else:
            assert reconcile_orphans(factory).runs_failed == 1

        with factory() as session:
            row = session.get(AgentRun, run_id)
            assert row is not None
            assert row.status in _TERMINAL
            assert row.termination_cause is not None
            assert row.termination_cause["code"] in {c.value for c in TerminationCode}
    finally:
        engine.dispose()
        shutil.rmtree(tmp_dir, ignore_errors=True)

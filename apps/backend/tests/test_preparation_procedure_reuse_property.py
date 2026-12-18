"""Preparation-procedure reuse is internal-first and cache-back (Property 14).

Seam: ``TargetPipeline._obtain_procedure`` over the real lookup/store helpers, an in-memory
SQLite session and a stub research answer. No Postgres, containers or network.

**Validates: Requirements 8.3, 8.4, 8.5**
"""

from __future__ import annotations

from types import SimpleNamespace

from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.domain import PreparationProcedureMapping
from app.services.environment.on_demand_install import (
    PreparationProcedure,
    normalize_identity,
    store_preparation_procedure,
)
from app.services.environment.target_pipeline import TargetPipeline

_IDENTITY = st.sampled_from(["nginx", "MariaDB", " Apache "])
_DISTRIBUTION = st.sampled_from(["debian", "alpine"])
_VERSION = st.one_of(st.none(), st.sampled_from(["1.2.3", "10.5"]))
_COMMAND = st.from_regex(r"[a-z][a-z0-9-]{1,10}", fullmatch=True)


def _procedure(command: str) -> PreparationProcedure:
    return PreparationProcedure(setup_commands=[command])


def _session_factory():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    PreparationProcedureMapping.__table__.create(engine)
    return sessionmaker(engine)


def _pipeline(factory, research_calls, research_procedure):
    """A pipeline whose context asks a stub research tool; the answer feeds the resume."""
    context = SimpleNamespace(
        run_id=1,
        plan_seed=None,
        recorder=None,
        preparation_procedure_answer=None,
        may_ask_preparation_procedure=True,
        asked_package_names=frozenset(),
        information_needs=[],
    )
    deps = SimpleNamespace(session_factory=factory)
    pipeline = TargetPipeline(deps, context, "campaign", on_log=lambda _line: None)
    work = SimpleNamespace(spec=SimpleNamespace(role_key="web", ports=[80]))

    def obtain(identity, distribution, version):
        software = {"exact_version": version}
        procedure, failure = pipeline._obtain_procedure(
            work, software, identity, distribution, "pkg"
        )
        if failure is not None and context.information_needs:
            need = context.information_needs.pop()
            research_calls.append(need["payload"])
            context.preparation_procedure_answer = {
                **need["payload"],
                "procedure": research_procedure.model_dump(mode="json"),
                "sources": ["https://example.test/procedure"],
            }
            procedure, failure = pipeline._obtain_procedure(
                work, software, identity, distribution, "pkg"
            )
        assert failure is None
        return procedure

    return obtain


@settings(max_examples=10, deadline=None)
@given(
    identity=_IDENTITY,
    distribution=_DISTRIBUTION,
    version=_VERSION,
    stored=_COMMAND,
    researched=_COMMAND,
)
def test_preparation_procedure_is_internal_first_and_cached_back(
    identity, distribution, version, stored, researched
):
    factory = _session_factory()

    # (a) a stored pair is reused with no research hop (NULL version matched explicitly).
    with factory() as session:
        assert store_preparation_procedure(
            session, identity, distribution, version, _procedure(stored), "internal"
        )
        session.commit()
    calls: list[dict] = []
    reused = _pipeline(factory, calls, _procedure(researched))(identity, distribution, version)
    assert reused == _procedure(stored)
    assert calls == []

    # (b) an absent pair (another distribution) is researched once, written back, then reused.
    other = "alpine" if distribution == "debian" else "debian"
    calls = []
    first = _pipeline(factory, calls, _procedure(researched))(identity, other, version)
    second = _pipeline(factory, calls, _procedure("must-not-be-used"))(identity, other, version)
    assert first == second == _procedure(researched)
    assert len(calls) == 1
    with factory() as session:
        rows = (
            session.query(PreparationProcedureMapping)
            .filter_by(software_identity=normalize_identity(identity), distribution=other)
            .all()
        )
        assert len(rows) == 1
        assert rows[0].version == version

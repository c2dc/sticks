"""Package-name resolution is internal-first and cache-back (Property 11).

Seam: ``TargetPipeline._resolve_package_name`` over the real lookup/store helpers, an in-memory
SQLite session and a stub research tool. No Postgres, containers or network.

**Validates: Requirements 7.2, 7.3, 7.4**
"""

from __future__ import annotations

from types import SimpleNamespace

from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.domain import PackageNameMapping
from app.services.environment.on_demand_install import store_package_name
from app.services.environment.target_pipeline import TargetPipeline

_IDENTITY = st.sampled_from(["nginx", "MariaDB", " Apache "])
_DISTRIBUTION = st.sampled_from(["debian", "alpine"])
_VERSION = st.one_of(st.none(), st.sampled_from(["1.2.3", "10.5"]))
_NAME = st.from_regex(r"[a-z][a-z0-9.+-]{1,12}", fullmatch=True)


def _session_factory():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    PackageNameMapping.__table__.create(engine)
    return sessionmaker(engine)


def _pipeline(factory, research_calls, research_name):
    """A pipeline whose context asks a stub research tool; the answer feeds the resume."""
    context = SimpleNamespace(
        run_id=1,
        plan_seed=None,
        recorder=None,
        package_name_answer=None,
        may_ask_package_name=True,
        asked_package_names=frozenset(),
        information_needs=[],
    )
    deps = SimpleNamespace(session_factory=factory)
    pipeline = TargetPipeline(deps, context, "campaign", on_log=lambda _line: None)

    def resolve(identity, distribution, version):
        software = {"exact_version": version}
        name, failure = pipeline._resolve_package_name(software, identity, distribution)
        if failure is not None and context.information_needs:
            need = context.information_needs.pop()
            research_calls.append(need["payload"])
            context.package_name_answer = {
                **need["payload"],
                "package_name": research_name,
                "sources": ["https://example.test/pkg"],
            }
            name, failure = pipeline._resolve_package_name(software, identity, distribution)
        assert failure is None
        return name

    return resolve


@settings(max_examples=10, deadline=None)
@given(
    identity=_IDENTITY,
    distribution=_DISTRIBUTION,
    version=_VERSION,
    stored=_NAME,
    researched=_NAME,
)
def test_package_name_is_internal_first_and_cached_back(
    identity, distribution, version, stored, researched
):
    factory = _session_factory()

    # (a) a stored pair resolves with no research call (NULL version matched explicitly).
    with factory() as session:
        assert store_package_name(session, identity, distribution, version, stored, "internal")
        session.commit()
    calls: list[dict] = []
    assert _pipeline(factory, calls, researched)(identity, distribution, version) == stored
    assert calls == []

    # (b) an absent pair (another distribution) is researched once, written back, then reused.
    other = "alpine" if distribution == "debian" else "debian"
    calls = []
    first = _pipeline(factory, calls, researched)(identity, other, version)
    second = _pipeline(factory, calls, "must-not-be-used")(identity, other, version)
    assert first == second == researched
    assert len(calls) == 1
    with factory() as session:
        rows = session.query(PackageNameMapping).filter_by(distribution=other).all()
        assert len(rows) == 1
        assert rows[0].version == version

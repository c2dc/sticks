"""Properties 3 and 4 of the intel phase (fake session, fake research tool, no network).

A fake session replays the STIX rows and logs each query; a fake research tool logs each call.

**Validates: Requirements 2.1, 2.4, 5.2**
"""

from datetime import date, timedelta
from types import SimpleNamespace

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.agents.intel_agent import (
    FALLBACK_WINDOW_DAYS,
    IntelFinding,
    SoftwareFinding,
    VersionRange,
    build_agent,
    merge_findings,
)
from app.services.environment.preparation import AvailableRelease, select_release

_NAMES = st.lists(
    st.text(alphabet="abcdefghij", min_size=4, max_size=8), min_size=1, max_size=3, unique=True
)


class _Result:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _FakeSession:
    """Answers the three STIX reads in order: campaign, software, vulnerabilities."""

    def __init__(self, events: list[str], names: list[str], first_seen: str) -> None:
        campaign = SimpleNamespace(id=1, first_seen=first_seen)
        software = [
            SimpleNamespace(stix_id=f"tool--{i}", stix_type="tool", name=n, description=None)
            for i, n in enumerate(names)
        ]
        self._answers = [[campaign], software, []]
        self._events = events

    def execute(self, *_a, **_k):
        self._events.append("read")
        return _Result(self._answers[min(self._events.count("read"), 3) - 1])


@settings(max_examples=10, deadline=None)
@given(names=_NAMES)
def test_stix_is_read_before_any_research_call(names: list[str]) -> None:
    """Property 3: no research call happens before the three STIX reads are done."""
    events: list[str] = []

    def research(query: str) -> list[dict]:
        events.append("research")
        assert events.count("read") == 3, "research call before the STIX read finished"
        return []

    agent = build_agent(
        session=_FakeSession(events, names, "2022-06-01"), research_tool=research
    )
    agent.gather("camp")
    assert events[:3] == ["read"] * 3
    assert "research" in events  # unversioned software must trigger research


@settings(max_examples=10, deadline=None)
@given(
    disclosure=st.dates(min_value=date(2005, 1, 1), max_value=date(2030, 12, 31)),
    before=st.integers(min_value=1, max_value=6),
    after=st.integers(min_value=0, max_value=3),
)
def test_version_range_anchors_near_disclosure(disclosure: date, before: int, after: int) -> None:
    """Property 4: ~1 year window ending at disclosure; the newest release at or before it wins."""
    events: list[str] = []
    agent = build_agent(
        session=_FakeSession(events, ["widget"], disclosure.isoformat()),
        research_tool=lambda _query: [],
    )
    software = agent.gather("camp").software[0]
    assert software.exact_version is None and software.version_range is not None
    window = software.version_range
    assert window.disclosure_date == disclosure
    assert window.upper == disclosure.isoformat()
    assert window.lower == (disclosure - timedelta(days=FALLBACK_WINDOW_DAYS)).isoformat()

    # Releases older than the disclosure (in the window) and some published after it.
    releases = [
        AvailableRelease(version=f"1.{i}", released_on=disclosure - timedelta(days=30 * (before - i)))
        for i in range(before)
    ] + [
        AvailableRelease(version=f"2.{i}", released_on=disclosure + timedelta(days=30 * (i + 1)))
        for i in range(after)
    ]
    chosen = select_release(software.model_dump(mode="json"), releases)
    assert chosen == f"1.{before - 1}"  # nearest the disclosure, never the oldest


_CVES = st.lists(st.from_regex(r"CVE-20[0-2][0-9]-[0-9]{4,5}", fullmatch=True), max_size=4)
_VERSION = st.one_of(st.none(), st.sampled_from(["1.0", "2.3.1", "9.9"]))


def _software(name: str, version: str | None, with_range: bool, cves: list[str]) -> SoftwareFinding:
    version_range = (
        VersionRange(lower="a", upper="b", fallback_reason="range") if with_range and not version else None
    )
    return SoftwareFinding(
        identity=name, exact_version=version, version_range=version_range, cve_ids=cves, sources=[]
    )


@settings(max_examples=10, deadline=None)
@given(
    prior_only=_NAMES,
    shared=st.sampled_from(["Ray", "nginx", "MariaDB"]),
    prior_version=_VERSION,
    new_version=_VERSION,
    prior_range=st.booleans(),
    prior_cves=_CVES,
    new_cves=_CVES,
)
def test_callout_merge_keeps_prior_and_prefers_new_exact_version(
    prior_only: list[str],
    shared: str,
    prior_version: str | None,
    new_version: str | None,
    prior_range: bool,
    prior_cves: list[str],
    new_cves: list[str],
) -> None:
    """Property 8: a merge never drops prior software or CVEs; a new exact version replaces a range.

    **Validates: Requirements 6.6, 6.7**
    """
    extras = [n for n in prior_only if n.lower() != shared.lower()]
    prior = IntelFinding(
        campaign_id="c1",
        software=[_software(n, None, False, []) for n in extras]
        + [_software(shared, prior_version, prior_range, prior_cves)],
    )
    new = IntelFinding(campaign_id="c1", software=[_software(shared.upper(), new_version, False, new_cves)])

    merged = merge_findings(prior, new)

    by_name = {s.identity.lower(): s for s in merged.software}
    assert {n.lower() for n in extras} <= set(by_name)
    entry = by_name[shared.lower()]
    assert entry.exact_version == (new_version or prior_version)
    if entry.exact_version:
        assert entry.version_range is None
    assert set(entry.cve_ids) == set(prior_cves) | set(new_cves)


class _RecordingChatModel:
    """Fake chat model: records every prompt and answers with a fixed JSON reply."""

    def __init__(self, reply: str) -> None:
        self.prompts: list[str] = []
        self._reply = reply

    def bind_tools(self, _tools: list) -> "_RecordingChatModel":
        return self

    def invoke(self, prompt: str) -> SimpleNamespace:
        self.prompts.append(prompt)
        return SimpleNamespace(content=self._reply)


@settings(max_examples=10, deadline=None)
@given(
    distribution=st.sampled_from(["alpine", "rhel", "arch", "suse", "gentoo", "debian"]),
    identity=st.from_regex(r"[a-z][a-z0-9]{2,9}", fullmatch=True),
)
def test_research_reaches_the_model_for_any_distribution(distribution: str, identity: str) -> None:
    """Property 13: no distribution is rejected before research; the model is asked about it.

    **Validates: Requirements 7.3, 8.3**
    """
    payload = {"software_identity": identity, "distribution": distribution}

    model = _RecordingChatModel('{"package_name": "pkg-x", "sources": ["https://example.test/p"]}')
    answer = build_agent(session=None, chat_model=model).resolve_package_name("camp", payload)
    assert len(model.prompts) == 1
    assert identity in model.prompts[0] and distribution in model.prompts[0]
    assert answer["package_name"] == "pkg-x" and answer["reason"] is None

    # Genuinely nothing found: the only reason for no result is the research outcome.
    empty = _RecordingChatModel('{"package_name": null, "sources": []}')
    agent = build_agent(session=None, chat_model=empty)
    assert agent.resolve_package_name("camp", payload)["package_name"] is None
    assert len(empty.prompts) == 1

    procedure_model = _RecordingChatModel("{}")
    build_agent(session=None, chat_model=procedure_model).resolve_preparation_procedure(
        "camp", payload
    )
    assert len(procedure_model.prompts) == 1
    assert distribution in procedure_model.prompts[0]

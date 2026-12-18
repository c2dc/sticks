"""Intel phase: software identity, version and CVE findings of a campaign.

This module hosts the Pydantic models of the ``intel`` phase artifact and the
:class:`AiIntelAgent` that produces it, mirroring the other agent phases
(``op_agent``). The ``IntelFinding`` is serialized under ``artifacts["intel"]`` and
persisted as an ``agent_phase_outputs`` row stamped with the intel phase.

The agent reads the persisted STIX software and vulnerability rows first, then
researches what is missing through the chat model's native web-search tool. An
injected research tool is a test seam only. When research is unreachable the agent
degrades to the STIX-only findings and records that in the trace.

Importing this module performs no I/O (Requirement 1.7): the constructor only
stores its collaborators.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from app.models.enums import AgentPhase, TranslationSource

if TYPE_CHECKING:  # pragma: no cover - typing only, no runtime import
    from app.services.ai.state import AgentState

__all__ = [
    "AiIntelAgent",
    "IntelFinding",
    "ResearchTool",
    "ResearchUnavailableError",
    "SoftwareFinding",
    "VersionRange",
    "build_agent",
    "merge_findings",
    "node",
    "persist_phase_output",
]

#: ``information_need.kind`` this agent answers with a package name, and the
#: ``artifacts`` key the answer is returned under.
PACKAGE_NAME_KIND = "package_name"
PACKAGE_NAME_ANSWER_KEY = "package_name_answer"
PREPARATION_PROCEDURE_KIND = "preparation_procedure"
PREPARATION_PROCEDURE_ANSWER_KEY = "preparation_procedure_answer"
#: Upper bound on research calls of one gather, so a campaign with many STIX
#: objects cannot trigger an unbounded number of web requests.
MAX_RESEARCH_CALLS = 40


def _resolve_web_search_tool_type() -> str:
    """Pick the native OpenAI web-search tool type the installed LangChain knows.

    LangChain 1.x names it ``web_search``; 0.3.x used ``web_search_preview``.
    Prefer ``web_search`` and fall back only when the installed version does not
    list it. Reads an in-process constant, no network.
    """
    try:
        from langchain_core.utils.function_calling import _WellKnownOpenAITools

        known = set(_WellKnownOpenAITools)
    except Exception:  # noqa: BLE001 - private symbol may be absent
        return "web_search"
    if "web_search" in known:
        return "web_search"
    if "web_search_preview" in known:
        return "web_search_preview"
    return "web_search"


#: Native OpenAI web-search tool type bound to the chat model.
_WEB_SEARCH_TOOL_TYPE = _resolve_web_search_tool_type()
#: Upper bound on web-search model calls of one run.
MAX_LLM_CALLS = 10
#: CVE ids looked up per software (corroboration and version resolution).
MAX_CVE_LOOKUPS_PER_SOFTWARE = 5
#: CVE ids a keyword search may add to one software.
MAX_CVES_FROM_KEYWORD_SEARCH = 5
#: The fallback window: roughly one year before the disclosure date.
FALLBACK_WINDOW_DAYS = 365

_CVE_RE = re.compile(r"CVE-\d{4}-\d{4,}", re.IGNORECASE)
_NAME_VERSION_RE = re.compile(r"^(?P<name>.*?)[\s_-]+v?(?P<version>\d+(?:\.\d+)+)\s*$")
_DESC_VERSION_RE = re.compile(r"\bversions?\s+v?(\d+(?:\.\d+)+)", re.IGNORECASE)
_UNSPECIFIED_VERSIONS = frozenset({"", "*", "-", "n/a", "unspecified", "unknown"})


def _reply_text(reply: Any) -> str:
    """Text of a chat reply; content may be a string or a list of content blocks."""
    content = getattr(reply, "content", reply)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block if isinstance(block, str) else str(block.get("text") or "")
            for block in content
            if isinstance(block, (str, dict))
        ]
        return "".join(parts)
    return str(content)


def _parse_json_object(text: str) -> dict[str, Any] | None:
    """First JSON object embedded in ``text``, else ``None``."""
    import json

    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(text[start : end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


class ResearchUnavailableError(Exception):
    """Raised by a research tool when its source cannot be reached."""


#: ``query -> hits``: the single research path, injectable as a test seam only.
#: Each hit is a dict with ``url``, ``cve_id`` (or ``None``), ``published`` (ISO
#: date/time or ``None``), ``product`` (or ``None``) and ``versions`` (list of exact
#: version strings). Raises :class:`ResearchUnavailableError` when research is unreachable.
ResearchTool = Callable[[str], list[dict[str, Any]]]


class VersionRange(BaseModel):
    """A disclosure-anchored version range, used when no exact version is known.

    Attributes:
        lower: Lower bound of the range; open when ``None``.
        upper: Upper bound of the range; open when ``None``.
        disclosure_date: Disclosure date the range is anchored to, when known.
        fallback_reason: Why a range is recorded instead of an exact version.
    """

    lower: str | None = None
    upper: str | None = None
    disclosure_date: date | None = None
    fallback_reason: str


class SoftwareFinding(BaseModel):
    """The real software a campaign targets, with version and CVE references.

    Attributes:
        identity: Real product name, e.g. ``"Ray"``.
        exact_version: Exact version when known.
        version_range: Disclosure-anchored range when no exact version is known.
        cve_ids: CVE identifiers (one-to-many), from STIX and research.
        sources: Provenance of the finding (STIX ids, research URLs).
    """

    identity: str
    exact_version: str | None = None
    version_range: VersionRange | None = None
    cve_ids: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)


class IntelFinding(BaseModel):
    """The intel phase artifact: one finding per campaign.

    Attributes:
        campaign_id: Campaign the finding belongs to.
        software: Software findings for the campaign.
        origin: Always ``ai_generated`` for this agent.
    """

    campaign_id: str
    software: list[SoftwareFinding] = Field(default_factory=list)
    origin: TranslationSource = TranslationSource.AI_GENERATED


def _parse_date(value: Any) -> date | None:
    """Parse the leading ``YYYY-MM-DD`` of an ISO date or timestamp, else ``None``."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _names_match(left: str, right: str) -> bool:
    """True when one product name contains the other (alphanumerics only, >= 3 chars)."""
    a, b = _normalize_name(left), _normalize_name(right)
    if len(a) < 3 or len(b) < 3:
        return False
    return a in b or b in a


def _pretty_product(product: str) -> str:
    words = re.sub(r"[_\-]+", " ", product).split()
    return " ".join(word[:1].upper() + word[1:] for word in words) or product


def _clean_cves(values: Any) -> list[str]:
    """Upper-case, validated, de-duplicated CVE ids in input order."""
    seen: dict[str, None] = {}
    for value in values or []:
        if isinstance(value, str) and _CVE_RE.fullmatch(value.strip()):
            seen.setdefault(value.strip().upper(), None)
    return list(seen)


@dataclass
class _StixIntel:
    """The persisted STIX data of one campaign, read before any research."""

    software: list[dict[str, Any]] = field(default_factory=list)
    vulnerabilities: list[dict[str, Any]] = field(default_factory=list)
    first_seen: date | None = None


@dataclass
class _Entry:
    """Working record of one software while the agent resolves it."""

    identity: str
    exact_version: str | None = None
    cve_ids: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    dates: list[date] = field(default_factory=list)
    candidate_versions: set[str] = field(default_factory=set)
    confirmed: bool = False
    version_researched: bool = False

    def add_cve(self, cve_id: str) -> None:
        if cve_id not in self.cve_ids:
            self.cve_ids.append(cve_id)

    def add_source(self, source: str | None) -> None:
        if source and source not in self.sources:
            self.sources.append(source)


class AiIntelAgent:
    """Intel phase agent: establishes software identity, version and CVEs of a campaign.

    Collaborators are injected like in ``AiOperationalizer`` and only stored by the
    constructor. ``gather`` reads the STIX rows first, then researches the gaps.
    """

    def __init__(
        self,
        *,
        session: Any = None,
        trace_sink: list[dict] | None = None,
        recorder: Any = None,
        research_tool: ResearchTool | None = None,
        chat_model: Any = None,
    ) -> None:
        self._session = session
        self._trace_sink = trace_sink
        self._recorder = recorder
        self._research_tool = research_tool
        # With an injected research tool and no chat model the per-software LLM step is
        # skipped, so a test seam never reaches the endpoint.
        self._chat_model = chat_model
        self._llm_enabled = chat_model is not None or research_tool is None
        self._llm_bound: Any = None
        self._llm_calls: list[dict[str, Any]] = []
        self._llm_degraded: str | None = None
        self._research_calls: list[dict[str, Any]] = []
        self._degraded: str | None = None
        self._budget_noted = False
        self._cve_cache: dict[str, list[dict[str, Any]]] = {}

    # -- Public API ---------------------------------------------------------

    def gather(self, campaign_id: str) -> IntelFinding:
        """Produce the :class:`IntelFinding` of ``campaign_id``.

        The STIX rows are read before the first research call (Req. 2.1).
        """
        self._research_calls = []
        self._llm_calls = []
        self._llm_degraded = None
        self._degraded = None
        self._budget_noted = False
        self._cve_cache = {}

        stix = self._read_stix(campaign_id)
        entries, unassigned = self._seed_entries(stix)
        self._research_entries(entries, unassigned)
        self._llm_research_entries(entries)
        finding = IntelFinding(
            campaign_id=campaign_id,
            software=[self._to_finding(entry, stix) for entry in entries],
        )
        self._append_trace(stix, finding)
        return finding

    def resolve_package_name(self, campaign_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Answer a ``package_name`` need: the package name of a software on a distribution.

        The STIX rows are read first (the stored software name may refine the
        identity), then the distribution package index is researched. When research
        is unreachable or finds nothing, ``package_name`` is ``None`` and the reason is
        recorded; the caller (environment phase) owns any caching.
        """
        self._research_calls = []
        self._llm_calls = []
        self._llm_degraded = None
        self._degraded = None
        self._budget_noted = False
        self._cve_cache = {}

        identity = str(payload.get("software_identity") or "").strip()
        distribution = str(payload.get("distribution") or "").strip()
        version = payload.get("version")
        stix = self._read_stix(campaign_id)
        sources = [
            f"stix:{row['stix_id']}"
            for row in stix.software
            if identity and _names_match(str(row.get("name") or ""), identity)
        ]

        package_name: str | None = None
        reason: str | None = None
        if not identity or not distribution:
            reason = "software_identity and distribution are required"
        else:
            package_name, llm_sources = self._llm_package_name(identity, distribution)
            sources.extend(llm_sources)
            if package_name is None:
                reason = (
                    f"research unavailable ({self._degraded or self._llm_degraded})"
                    if (self._degraded or self._llm_degraded) is not None
                    else "no matching package found in the distribution index"
                )
        answer = {
            "software_identity": identity,
            "distribution": distribution,
            "version": version,
            "package_name": package_name,
            "sources": list(dict.fromkeys(sources)),
            "reason": reason,
        }
        self._append_package_trace(stix, answer)
        return answer

    def resolve_preparation_procedure(
        self, campaign_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Answer a ``preparation_procedure`` need: how to install/configure/start/verify a service.

        The STIX rows are read first, then the model researches (web search) how to install,
        configure, start and verify the service on the given distribution. ``procedure`` is
        a serialized ``on_demand_install.PreparationProcedure`` (``packages``,
        ``config_files`` [path, content, mode], ``setup_commands``, ``start_command``,
        ``service_name``, ``expected_port``). When research is unreachable or yields
        nothing valid, ``procedure`` is ``None`` and ``reason`` says why. The caller
        (environment phase) owns caching and the no-procedure fallback.
        """
        self._research_calls = []
        self._llm_calls = []
        self._llm_degraded = None
        self._degraded = None
        self._budget_noted = False
        self._cve_cache = {}

        identity = str(payload.get("software_identity") or "").strip()
        distribution = str(payload.get("distribution") or "").strip()
        stix = self._read_stix(campaign_id)
        sources = [
            f"stix:{row['stix_id']}"
            for row in stix.software
            if identity and _names_match(str(row.get("name") or ""), identity)
        ]
        procedure: dict[str, Any] | None = None
        package_name: str | None = None
        reason: str | None = None
        if not identity or not distribution:
            reason = "software_identity and distribution are required"
        else:
            procedure, package_name, llm_sources = self._llm_preparation_procedure(
                identity, distribution, payload
            )
            sources.extend(llm_sources)
            reason = (
                f"research unavailable ({self._degraded or self._llm_degraded})"
                if (self._degraded or self._llm_degraded) is not None
                else "research found no documented configuration or start procedure"
            )
        answer = {
            "software_identity": identity,
            "distribution": distribution,
            "version": payload.get("version"),
            "procedure": procedure,
            "package_name": package_name,
            "sources": list(dict.fromkeys(sources)),
            "reason": reason if procedure is None else None,
        }
        self._append_package_trace(stix, {"package_name": package_name})
        return answer

    def _append_package_trace(self, stix: _StixIntel, answer: dict[str, Any]) -> None:
        """Append the AgentTrace of a package-name answer; queries only."""
        if self._trace_sink is None:
            return
        self._trace_sink.append(
            {
                "phase": AgentPhase.INTEL.value,
                "iteration": None,
                "agent_input": {
                    "modeling": None,
                    "retrieved_experience": None,
                    "attack_context": None,
                    "prior_artifacts": {"stix_software": [r["stix_id"] for r in stix.software]},
                },
                "processing": {
                    "llm_prompt": None,
                    "llm_response": None,
                    "reasoning": None,
                    "tools_invoked": [
                        "stix_read",
                        *(["web_search"] if self._research_calls else []),
                    ],
                    "repair_attempts": 0,
                    "repair_hints": None,
                    "research_calls": list(self._research_calls),
                    "research_degraded": (self._degraded or self._llm_degraded) is not None,
                    "research_degraded_reason": self._degraded or self._llm_degraded,
                    "llm_calls": list(self._llm_calls),
                    "package_name": answer["package_name"],
                },
            }
        )

    # -- STIX read ----------------------------------------------------------

    def _read_stix(self, campaign_id: str) -> _StixIntel:
        """Read the campaign's persisted software, vulnerabilities and CVE ids."""
        if self._session is None or not campaign_id:
            return _StixIntel()
        from sqlalchemy import or_, select

        from app.models.domain import (
            StixCampaign,
            StixCampaignSoftware,
            StixCampaignVulnerability,
            StixPackage,
            StixVulnerability,
        )

        campaign = self._session.execute(
            select(StixCampaign)
            .join(StixPackage, StixPackage.id == StixCampaign.package_id)
            .where(
                or_(StixCampaign.curated_slug == campaign_id, StixCampaign.stix_id == campaign_id)
            )
            .order_by(StixPackage.downloaded_at.desc(), StixPackage.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if campaign is None:
            return _StixIntel()

        software_rows = (
            self._session.execute(
                select(StixCampaignSoftware)
                .where(StixCampaignSoftware.campaign_id == campaign.id)
                .order_by(StixCampaignSoftware.id)
            )
            .scalars()
            .all()
        )
        vulnerability_rows = (
            self._session.execute(
                select(StixVulnerability)
                .join(
                    StixCampaignVulnerability,
                    StixCampaignVulnerability.vulnerability_id == StixVulnerability.id,
                )
                .where(StixCampaignVulnerability.campaign_id == campaign.id)
                .order_by(StixVulnerability.id)
            )
            .scalars()
            .all()
        )
        return _StixIntel(
            software=[
                {
                    "stix_id": row.stix_id,
                    "stix_type": row.stix_type,
                    "name": row.name,
                    "description": row.description,
                }
                for row in software_rows
            ],
            vulnerabilities=[
                {
                    "stix_id": row.stix_id,
                    "name": row.name,
                    "description": row.description,
                    "cve_ids": _clean_cves(row.cve_ids),
                }
                for row in vulnerability_rows
            ],
            first_seen=_parse_date(campaign.first_seen),
        )

    def _seed_entries(self, stix: _StixIntel) -> tuple[list[_Entry], list[dict[str, Any]]]:
        """Turn STIX software into entries and attach each vulnerability's CVEs.

        Returns the entries and the vulnerabilities that match no software name.
        """
        entries: list[_Entry] = []
        for row in stix.software:
            name = str(row.get("name") or "").strip()
            if not name:
                continue
            identity, version = name, None
            match = _NAME_VERSION_RE.match(name)
            if match:
                identity, version = match.group("name").strip() or name, match.group("version")
            if version is None:
                described = _DESC_VERSION_RE.search(str(row.get("description") or ""))
                version = described.group(1) if described else None
            existing = next((e for e in entries if e.identity.lower() == identity.lower()), None)
            entry = existing or _Entry(identity=identity)
            if existing is None:
                entries.append(entry)
            entry.exact_version = entry.exact_version or version
            entry.add_source(f"stix:{row.get('stix_id')}")

        unassigned: list[dict[str, Any]] = []
        for vulnerability in stix.vulnerabilities:
            text = f"{vulnerability.get('name') or ''} {vulnerability.get('description') or ''}"
            matched = [
                entry
                for entry in entries
                if re.search(r"\b" + re.escape(entry.identity.lower()) + r"\b", text.lower())
            ]
            if not matched:
                unassigned.append(vulnerability)
                continue
            for entry in matched:
                for cve_id in vulnerability["cve_ids"]:
                    entry.add_cve(cve_id)
                entry.add_source(f"stix:{vulnerability['stix_id']}")

        for entry in entries:
            entry.confirmed = bool(entry.exact_version and entry.cve_ids)
        return entries, unassigned

    # -- LLM research (web search) -------------------------------------------

    def _bound_model(self) -> Any:
        """Chat model with the endpoint's native web-search tool bound, built lazily."""
        if self._llm_bound is None:
            model = self._chat_model
            if model is None:
                from app.services.ai.llm import make_chat_model

                model = self._chat_model = make_chat_model()
            self._llm_bound = model.bind_tools([{"type": _WEB_SEARCH_TOOL_TYPE}])
        return self._llm_bound

    def _ask_llm(self, purpose: str, prompt: str) -> dict[str, Any] | None:
        """One web-search-backed model call returning a JSON object, else ``None``.

        Never raises: any failure marks the LLM step degraded (recorded in the trace)
        and later calls are skipped, leaving the STIX and structured-source data.
        """
        if not self._llm_enabled or self._llm_degraded is not None:
            return None
        if len(self._llm_calls) >= MAX_LLM_CALLS:
            return None
        record: dict[str, Any] = {"purpose": purpose, "prompt": prompt}
        try:
            reply = self._bound_model().invoke(prompt)
            text = _reply_text(reply)
            record["response"] = text[:2000]
            parsed = _parse_json_object(text)
        except Exception as exc:  # noqa: BLE001 -- any failure degrades to STIX-only
            record["status"] = "unavailable"
            record["error_type"] = type(exc).__name__
            self._llm_calls.append(record)
            self._llm_degraded = type(exc).__name__
            self._note("llm_research_unavailable", {"error_type": self._llm_degraded})
            return None
        record["status"] = "ok" if parsed is not None else "unparseable"
        self._llm_calls.append(record)
        return parsed

    def _llm_research_entries(self, entries: list[_Entry]) -> None:
        """Let the model research, on the open web, what STIX and structured sources lack."""
        for entry in entries[:MAX_LLM_CALLS]:
            if entry.confirmed and entry.candidate_versions:
                continue
            known = ", ".join(entry.cve_ids) or "none"
            prompt = (
                "You are a vulnerability researcher. Use web search over any open source "
                "(vendor advisories, CVE/NVD/MITRE records, release notes, project "
                f"repositories).\nSoftware: {entry.identity}\n"
                f"Known version: {entry.exact_version or 'unknown'}\nKnown CVE ids: {known}\n"
                "Find the exact vulnerable version and the CVE ids that apply. Reply with "
                'only a JSON object: {"versions": [exact version strings], "cve_ids": '
                '["CVE-YYYY-NNNN"], "sources": [urls]}. Use empty lists when unsure.'
            )
            data = self._ask_llm("software_intel", prompt)
            if not data:
                continue
            for cve_id in _clean_cves(data.get("cve_ids")):
                entry.add_cve(cve_id)
            for version in data.get("versions") or []:
                text = str(version).strip()
                if text.lower() not in _UNSPECIFIED_VERSIONS:
                    entry.candidate_versions.add(text)
            for url in data.get("sources") or []:
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    entry.add_source(url)

    def _llm_package_name(self, identity: str, distribution: str) -> tuple[str | None, list[str]]:
        """Package name of ``identity`` on any distribution, researched by the model."""
        prompt = (
            "Use web search over any open source (distribution package indexes, vendor "
            f"docs).\nSoftware: {identity}\nOperating system / distribution: {distribution}\n"
            "Find the package name that installs this software with that distribution's "
            'package manager. Reply with only a JSON object: {"package_name": string or '
            'null, "sources": [urls]}.'
        )
        data = self._ask_llm("package_name", prompt)
        if not data:
            return None, []
        name = data.get("package_name")
        name = name.strip() if isinstance(name, str) else ""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+:_@/-]*", name):
            return None, []
        sources = [
            u for u in data.get("sources") or [] if isinstance(u, str) and u.startswith("http")
        ]
        return name, sources

    def _llm_preparation_procedure(
        self, identity: str, distribution: str, payload: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None, list[str]]:
        """Preparation procedure of ``identity`` on any distribution, researched by the model.

        Returns ``(procedure, package_name, sources)``; ``procedure`` is the validated,
        serialized ``PreparationProcedure`` or ``None``. Never raises.
        """
        package = payload.get("package_name")
        port = payload.get("expected_port")
        prompt = (
            "Use web search over any open source (vendor docs, distribution wikis, project "
            f"repositories).\nSoftware: {identity}\n"
            f"Version: {payload.get('version') or 'unspecified'}\n"
            f"Operating system / distribution: {distribution}\n"
            f"Known package name: {package or 'unknown'}\n"
            f"Expected port: {port if port else 'unknown'}\n"
            "Find how to install, configure, start and verify this service in a minimal "
            "container of that distribution, using its package manager. Reply with only a "
            'JSON object: {"package_name": string or null, "packages": [extra package '
            'names], "config_files": [{"path": absolute path, "content": text, "mode": '
            '"0644"}], "setup_commands": [shell commands run at build time], '
            '"start_command": [argv list that runs the service in the foreground], '
            '"service_name": string or null, "expected_port": integer or null, '
            '"sources": [urls]}. Use empty lists and null when unsure.'
        )
        data = self._ask_llm("preparation_procedure", prompt)
        if not data:
            return None, None, []
        sources = [
            u for u in data.get("sources") or [] if isinstance(u, str) and u.startswith("http")
        ]
        name = data.get("package_name")
        name = name.strip() if isinstance(name, str) else ""
        package_name = name if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+:_@/-]*", name) else None
        raw = {
            key: data[key]
            for key in (
                "packages",
                "config_files",
                "setup_commands",
                "start_command",
                "service_name",
                "expected_port",
            )
            if data.get(key) not in (None, [], "")
        }
        try:
            from app.services.environment.on_demand_install import (
                is_usable_procedure,
                parse_preparation_procedure,
            )

            parsed = parse_preparation_procedure(raw)
            if parsed is None or not is_usable_procedure(parsed):
                return None, package_name, sources
            if parsed.start_command and parsed.expected_port is None:
                return None, package_name, sources
            return parsed.model_dump(mode="json"), package_name, sources
        except Exception:  # noqa: BLE001 -- an invalid researched procedure is no procedure
            return None, package_name, sources

    # -- Research -----------------------------------------------------------

    def _research_entries(self, entries: list[_Entry], unassigned: list[dict[str, Any]]) -> None:
        """Corroborate confirmed entries and research what the others miss."""
        for vulnerability in unassigned:
            self._resolve_unassigned(entries, vulnerability)
        for entry in list(entries):
            if entry.confirmed:
                self._corroborate(entry)
            else:
                self._resolve_missing(entry)

    def research(self, query: str) -> list[dict[str, Any]]:
        """The single research path: web-search the ``query`` and return structured hits.

        Goes through the injected test seam when there is one, else through the chat
        model with the native web-search tool bound. Empty once degraded or over the
        budget. Never raises: a failure degrades the run to STIX-only (recorded in the
        trace).
        """
        if self._degraded is not None:
            return []
        if len(self._research_calls) >= MAX_RESEARCH_CALLS:
            if not self._budget_noted:
                self._budget_noted = True
                self._note("research_budget_exhausted", {"max_calls": MAX_RESEARCH_CALLS})
            return []
        record: dict[str, Any] = {"tool": "web_search", "query": query}
        try:
            if self._research_tool is not None:
                raw = self._research_tool(query) or []
            else:
                raw = self._research_with_model(query)
            hits = [h for h in raw if isinstance(h, dict)]
        except Exception as exc:  # noqa: BLE001 -- any failure degrades to STIX-only
            record["status"] = "unavailable"
            record["error_type"] = type(exc).__name__
            self._research_calls.append(record)
            self._degraded = type(exc).__name__
            self._note("research_unavailable", {"error_type": self._degraded})
            return []
        record["status"] = "ok"
        record["hits"] = len(hits)
        self._research_calls.append(record)
        return hits

    def _research_with_model(self, query: str) -> list[dict[str, Any]]:
        """Ask the web-search-bound chat model for structured hits about ``query``."""
        prompt = (
            "You are a vulnerability researcher. Use web search over any open source "
            "(vendor advisories, CVE/NVD/MITRE records, CISA KEV, release notes).\n"
            f"Task: {query}\n"
            'Reply with only a JSON object: {"hits": [{"cve_id": "CVE-YYYY-NNNN" or null, '
            '"product": string or null, "versions": [exact version strings], '
            '"published": "YYYY-MM-DD" or null, "url": string or null}]}. '
            "Use an empty list when nothing is found."
        )
        data = _parse_json_object(_reply_text(self._bound_model().invoke(prompt)))
        hits = data.get("hits") if data else None
        return [h for h in hits if isinstance(h, dict)] if isinstance(hits, list) else []

    def _lookup_cve(self, cve_id: str) -> list[dict[str, Any]]:
        """Research records of one CVE (product, versions, disclosure date), cached."""
        if cve_id not in self._cve_cache:
            self._cve_cache[cve_id] = self.research(
                f"Find the public record of {cve_id}: affected product, exact affected "
                "versions and the disclosure (published) date."
            )
        return self._cve_cache[cve_id]
    @staticmethod
    def _absorb(entry: _Entry, hits: list[dict[str, Any]], *, take_cves: bool) -> None:
        """Merge hit provenance, dates, versions and (optionally) CVE ids into ``entry``."""
        for hit in hits:
            entry.add_source(hit.get("url"))
            published = _parse_date(hit.get("published"))
            if published is not None:
                entry.dates.append(published)
            product = hit.get("product")
            product_matches = isinstance(product, str) and _names_match(product, entry.identity)
            if take_cves and product_matches:
                cve_id = hit.get("cve_id")
                if isinstance(cve_id, str) and _CVE_RE.fullmatch(cve_id):
                    entry.add_cve(cve_id.upper())
            if product_matches:
                for version in hit.get("versions") or []:
                    if str(version).lower() not in _UNSPECIFIED_VERSIONS:
                        entry.candidate_versions.add(str(version))

    def _corroborate(self, entry: _Entry) -> None:
        """Query research for a STIX-confirmed entry without changing its confirmed data."""
        for cve_id in entry.cve_ids[:MAX_CVE_LOOKUPS_PER_SOFTWARE]:
            self._absorb(entry, self._lookup_cve(cve_id), take_cves=False)

    def _resolve_missing(self, entry: _Entry) -> None:
        """Research the CVE ids, version and dates a STIX entry does not carry."""
        if not entry.cve_ids:
            self._absorb_keyword_cves(
                entry,
                self.research(
                    f"Find CVE ids affecting the software {entry.identity}, with the "
                    "affected product, exact affected versions and disclosure date of each."
                ),
            )
            entry.version_researched = True
        for cve_id in entry.cve_ids[:MAX_CVE_LOOKUPS_PER_SOFTWARE]:
            self._absorb(entry, self._lookup_cve(cve_id), take_cves=False)
        if not entry.exact_version and not entry.version_researched:
            self._absorb(
                entry,
                self.research(
                    f"Find the exact vulnerable version and the disclosure date of known "
                    f"exploited vulnerabilities in {entry.identity}."
                ),
                take_cves=False,
            )
            entry.version_researched = True

    def _absorb_keyword_cves(self, entry: _Entry, hits: list[dict[str, Any]]) -> None:
        """Take the CVE ids of keyword hits whose product matches the entry's identity."""
        added = 0
        for hit in hits:
            cve_id, product = hit.get("cve_id"), hit.get("product")
            if (
                added >= MAX_CVES_FROM_KEYWORD_SEARCH
                or not isinstance(cve_id, str)
                or not _CVE_RE.fullmatch(cve_id)
                or not isinstance(product, str)
                or not _names_match(product, entry.identity)
            ):
                continue
            if cve_id.upper() not in entry.cve_ids:
                added += 1
            self._absorb(entry, [hit], take_cves=True)

    def _resolve_unassigned(self, entries: list[_Entry], vulnerability: dict[str, Any]) -> None:
        """Find the product behind a STIX vulnerability that names no known software."""
        stix_source = f"stix:{vulnerability['stix_id']}"
        for cve_id in vulnerability["cve_ids"]:
            hits = self._lookup_cve(cve_id)
            products = [
                h["product"]
                for h in hits
                if isinstance(h.get("product"), str) and h["product"].lower() != "n/a"
            ]
            product = products[0] if products else None
            identity = _pretty_product(product) if product else str(vulnerability["name"])
            entry = next((e for e in entries if _names_match(e.identity, identity)), None)
            if entry is None:
                entry = _Entry(identity=identity)
                entries.append(entry)
            entry.add_cve(cve_id)
            entry.add_source(stix_source)
            self._absorb(entry, hits, take_cves=False)

    # -- Result assembly ----------------------------------------------------

    def _to_finding(self, entry: _Entry, stix: _StixIntel) -> SoftwareFinding:
        """Build the typed finding: exact version, or a disclosure-anchored range."""
        version = entry.exact_version
        if version is None and len(entry.candidate_versions) == 1:
            version = next(iter(entry.candidate_versions))
        version_range = None
        if version is None:
            version_range = self._fallback_range(entry, stix)
        return SoftwareFinding(
            identity=entry.identity,
            exact_version=version,
            version_range=version_range,
            cve_ids=list(entry.cve_ids),
            sources=list(entry.sources),
        )

    def _fallback_range(self, entry: _Entry, stix: _StixIntel) -> VersionRange:
        """Disclosure-anchored window: about one year before the date through the date.

        ``lower`` and ``upper`` hold the ISO dates bounding the release window; the
        install step picks the release nearest ``upper``.
        """
        anchor = min(entry.dates) if entry.dates else stix.first_seen
        reason = (
            f"No exact version of {entry.identity} found in STIX or research; applied the "
            "disclosure-date fallback window. A release too close to the start of the range "
            "risks predating the vulnerable functionality, so the release nearest the "
            "disclosure date is the safer default."
        )
        if anchor is None:
            reason += " No disclosure or reference date was found, so the range is open."
        if (self._degraded or self._llm_degraded) is not None:
            reason += " Research was unavailable, so only STIX data was used."
        return VersionRange(
            lower=(anchor - timedelta(days=FALLBACK_WINDOW_DAYS)).isoformat() if anchor else None,
            upper=anchor.isoformat() if anchor else None,
            disclosure_date=anchor,
            fallback_reason=reason,
        )

    # -- Trace --------------------------------------------------------------

    def _note(self, code: str, detail: dict[str, Any]) -> None:
        """Record a notable event in the Phase_Log (never raises)."""
        if self._recorder is None:
            return
        try:
            self._recorder.validation(None, code, detail)
        except Exception:  # noqa: BLE001 -- logging must not break the phase
            return

    def _append_trace(self, stix: _StixIntel, finding: IntelFinding) -> None:
        """Append the phase's AgentTrace; research queries only, never credentials."""
        if self._trace_sink is None:
            return
        tools = ["stix_read", *(["web_search"] if self._research_calls else [])]
        self._trace_sink.append(
            {
                "phase": AgentPhase.INTEL.value,
                "iteration": None,
                "agent_input": {
                    "modeling": None,
                    "retrieved_experience": None,
                    "attack_context": None,
                    "prior_artifacts": {
                        "stix_software": [row["stix_id"] for row in stix.software],
                        "stix_vulnerabilities": [row["stix_id"] for row in stix.vulnerabilities],
                    },
                },
                "processing": {
                    "llm_prompt": None,
                    "llm_response": None,
                    "reasoning": None,
                    "tools_invoked": tools,
                    "repair_attempts": 0,
                    "repair_hints": None,
                    "research_calls": list(self._research_calls),
                    "research_degraded": (self._degraded or self._llm_degraded) is not None,
                    "research_degraded_reason": self._degraded or self._llm_degraded,
                    "llm_calls": list(self._llm_calls),
                    "software_count": len(finding.software),
                },
            }
        )


def build_agent(
    *,
    session: Any = None,
    trace_sink: list[dict] | None = None,
    recorder: Any = None,
    research_tool: ResearchTool | None = None,
    chat_model: Any = None,
) -> AiIntelAgent:
    """Build the :class:`AiIntelAgent`.

    Without an injected ``chat_model`` the chat model is built lazily with
    ``make_chat_model()`` on the first research call and the endpoint's web-search tool
    is bound to it. The ``research_tool`` is an injectable test seam only; no structured
    HTTP source is a default. When a ``research_tool`` is injected without a
    ``chat_model``, the LLM step is skipped.
    Construction performs no I/O.
    """
    return AiIntelAgent(
        session=session,
        trace_sink=trace_sink,
        recorder=recorder,
        research_tool=research_tool,
        chat_model=chat_model,
    )


def _gather(
    state: AgentState, session: Any, sink: list[dict], recorder: Any = None
) -> IntelFinding:
    """Gather hook of the intel phase: run :class:`AiIntelAgent` for the campaign."""
    agent = build_agent(session=session, trace_sink=sink, recorder=recorder)
    return agent.gather(state.get("campaign_id", "") or "")


def merge_findings(prior: Any, new: IntelFinding) -> IntelFinding:
    """Merge a refreshed finding into the prior one without discarding either.

    Software is matched by normalized identity. For a match, ``new`` wins on the
    exact version and range when it has one, the prior values are kept otherwise
    (an exact version always replaces a range), and CVE ids and sources are united in
    first-seen order. Software only the prior finding has is kept. An unreadable
    ``prior`` is ignored.
    """
    try:
        previous = prior if isinstance(prior, IntelFinding) else IntelFinding.model_validate(prior)
    except Exception:  # noqa: BLE001 -- a malformed prior artifact must not block the merge
        return new

    merged: dict[str, SoftwareFinding] = {}
    for software in previous.software:
        merged[_normalize_name(software.identity)] = software.model_copy(deep=True)
    for software in new.software:
        key = _normalize_name(software.identity)
        old = merged.get(key)
        if old is None:
            merged[key] = software.model_copy(deep=True)
            continue
        exact = software.exact_version or old.exact_version
        merged[key] = SoftwareFinding(
            identity=old.identity or software.identity,
            exact_version=exact,
            version_range=None if exact else (software.version_range or old.version_range),
            cve_ids=list(dict.fromkeys([*old.cve_ids, *software.cve_ids])),
            sources=list(dict.fromkeys([*old.sources, *software.sources])),
        )
    return IntelFinding(
        campaign_id=new.campaign_id or previous.campaign_id,
        software=list(merged.values()),
        origin=new.origin,
    )


def _is_callout(state: AgentState) -> dict | None:
    """The pending ``information_need`` when this run of the phase answers one, else None."""
    need = state.get("information_need")
    if isinstance(need, dict) and need.get("from_phase") == AgentPhase.INTEL.value:
        return need
    return None


def _run_package_name_callout(
    state: AgentState, session: Any, sink: list[dict], recorder: Any, need: dict
) -> dict:
    """Answer a ``package_name`` need.

    The router clears ``information_need`` when the callout returns, so the answer
    travels in ``artifacts["package_name_answer"]`` (the environment phase reads it on
    resume). ``artifacts["intel"]`` is left untouched and nothing is persisted here:
    the environment phase owns the ``package_name_mapping`` cache-back.
    """
    campaign_id = state.get("campaign_id", "") or ""
    payload = need.get("payload")
    agent = build_agent(session=session, trace_sink=sink, recorder=recorder)
    answer = agent.resolve_package_name(campaign_id, payload if isinstance(payload, dict) else {})

    iteration = state.get("iteration", 0)
    for trace in sink:
        if trace.get("iteration") is None:
            trace["iteration"] = iteration

    artifacts = dict(state.get("artifacts") or {})
    artifacts[PACKAGE_NAME_ANSWER_KEY] = answer
    return {
        "artifacts": artifacts,
        "history": [
            {
                "node": "intel",
                "campaign_id": campaign_id,
                "callout": True,
                "asked_by": need.get("asked_by"),
                "kind": PACKAGE_NAME_KIND,
                "package_name": answer["package_name"],
            }
        ],
        "traces": sink,
    }


def _run_preparation_procedure_callout(
    state: AgentState, session: Any, sink: list[dict], recorder: Any, need: dict
) -> dict:
    """Answer a ``preparation_procedure`` need; the answer travels in its own artifact key."""
    campaign_id = state.get("campaign_id", "") or ""
    payload = need.get("payload")
    agent = build_agent(session=session, trace_sink=sink, recorder=recorder)
    answer = agent.resolve_preparation_procedure(
        campaign_id, payload if isinstance(payload, dict) else {}
    )

    iteration = state.get("iteration", 0)
    for trace in sink:
        if trace.get("iteration") is None:
            trace["iteration"] = iteration

    artifacts = dict(state.get("artifacts") or {})
    artifacts[PREPARATION_PROCEDURE_ANSWER_KEY] = answer
    return {
        "artifacts": artifacts,
        "history": [
            {
                "node": "intel",
                "campaign_id": campaign_id,
                "callout": True,
                "asked_by": need.get("asked_by"),
                "kind": PREPARATION_PROCEDURE_KIND,
                "procedure_found": answer["procedure"] is not None,
            }
        ],
        "traces": sink,
    }


def _run_node(state: AgentState, session: Any, sink: list[dict], recorder: Any = None) -> dict:
    """Run the intel phase and return the state delta with ``artifacts["intel"]``.

    When the phase runs as a callout (a pending ``information_need`` names intel), the
    new finding is merged into the artifact already in the state instead of replacing it.
    """
    campaign_id = state.get("campaign_id", "") or ""
    resolved_session = session if session is not None else state.get("_session")
    pending = _is_callout(state)
    if pending is not None and pending.get("kind") == PACKAGE_NAME_KIND:
        return _run_package_name_callout(state, resolved_session, sink, recorder, pending)
    if pending is not None and pending.get("kind") == PREPARATION_PROCEDURE_KIND:
        return _run_preparation_procedure_callout(state, resolved_session, sink, recorder, pending)
    finding = _gather(state, resolved_session, sink, recorder)

    iteration = state.get("iteration", 0)
    for trace in sink:
        if trace.get("iteration") is None:
            trace["iteration"] = iteration

    artifacts = dict(state.get("artifacts") or {})
    need = _is_callout(state)
    prior = artifacts.get("intel")
    if need is not None and prior:
        finding = merge_findings(prior, finding)
    artifacts["intel"] = finding.model_dump(mode="json")

    entry: dict[str, Any] = {
        "node": "intel",
        "campaign_id": campaign_id,
        "origin": finding.origin.value,
        "software_count": len(finding.software),
    }
    if need is not None:
        entry["callout"] = True
        entry["asked_by"] = need.get("asked_by")

    return {
        "artifacts": artifacts,
        "history": [entry],
        "traces": sink,
    }


def node(state: AgentState, *, session: Any = None) -> dict:
    """LangGraph node. Writes the Phase_Log of the attempt, also when it fails."""
    from app.services.ai.phase_log import begin_phase_log, finish_phase_log

    resolved_session = session if session is not None else state.get("_session")
    recorder = begin_phase_log(state, "intel", resolved_session)
    sink: list[dict] = []
    failure: BaseException | None = None
    delta: dict | None = None
    try:
        delta = _run_node(state, session, sink, recorder)
        return delta
    except BaseException as exc:
        failure = exc
        raise
    finally:
        finish_phase_log(
            recorder,
            failed=failure is not None,
            traces=sink,
            output=((delta or {}).get("artifacts") or {}).get("intel"),
            exc=failure,
            session=resolved_session,
        )


def persist_phase_output(
    session: Any,
    iteration_id: int,
    finding: IntelFinding,
    *,
    trace: dict | None = None,
) -> Any:
    """Run_Service hook: persist the intel artifact as an ``agent_phase_outputs`` row.

    Only ``add``s and ``flush``es onto the injected session; the caller owns the
    transaction boundary. Writes the 1:1 trace row when ``trace`` is supplied.
    """
    from app.models.domain import AgentPhaseOutput
    from app.models.enums import AgentPhase

    phase_output = AgentPhaseOutput(
        iteration_id=iteration_id,
        phase=AgentPhase.INTEL,
        origin=TranslationSource.AI_GENERATED,
        payload=finding.model_dump(mode="json"),
    )
    session.add(phase_output)
    session.flush()

    from app.services.ai.agents._trace import persist_phase_trace

    persist_phase_trace(session, phase_output, trace)
    return phase_output

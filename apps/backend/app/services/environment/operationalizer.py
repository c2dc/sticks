"""Operationalization seam: ``OperationalizerByOrigin`` + curation.

This module defines the **per-origin extension point** of the operationalization phase
(Operationalization) in the agentic pipeline. It separates *how* a Campaign is
operationalized (today by curation, reading the curated artifacts from disk;
tomorrow by an AI agent) from the *rest* of the system, so a ``ai_generated``
implementation can be plugged in later **without** changing this signature (Req.
8.6, 16.2, 16.4), following the precedent of ``FlowGenerator`` (the flow phase) and
``EnvironmentProvisioner`` (the environment phase).

Dual Output (two **separate** typed artifacts — Req. 8.4, 8.7):

``ProducedOperationalization``
    The typed (Pydantic) result of the operationalization phase — carries **the ordered Abilities**
    (as a ``OperationalizationOutput``, with
    ``atomic_ordering`` and ``translation_source``) and **the
    ``EnvironmentParameters``** derived from the commands and techniques. The two
    artifacts live in distinct fields, never mixed.

``OperationalizerByOrigin``
    A :class:`typing.Protocol` ``@runtime_checkable`` with two operations —
    ``origin() -> TranslationSource`` and
    ``operationalize(campaign, flow) -> ProducedOperationalization``. Any object
    exposing the two signatures satisfies the protocol (structural duck typing),
    with no explicit inheritance.

The AI implementation is ``AiOperationalizer`` (`services/ai/agents/op_agent.py`).

_Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 11.3, 11.4, 16.2_
"""

from __future__ import annotations

import re
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from app.models.enums import TranslationSource
from app.services.emulation.views import OperationalizationOutput
from app.services.environment.operationalization import (
    EnvironmentParameters,
    RequiredService,
)
from app.services.environment.requirements import (
    NegotiationResult,
    TechniqueEnvironmentRequirements,
)
from app.services.flow.flow_view import FlowView

# ---------------------------------------------------------------------------
# Typed DTO of the operationalization phase output (task 5.2)
# ---------------------------------------------------------------------------


class ProducedOperationalization(BaseModel):
    """The operationalization phase output — the **two** separate typed artifacts (Req. 8.4, 8.7).

    the operationalization phase has a **dual** output: the Abilities ordered by
    the attack flow and the environment parameters derived from the commands. These
    live in **distinct** fields of this result, never mixed (Req. 8.7):

    Attributes:
        campaign_id: *Slug* of the operationalized Campaign.
        abilities: 1st artifact — the :class:`~app.services.emulation.views.OperationalizationOutput`
            with the Abilities (command per executor), the order
            (``atomic_ordering``), the Adversary and ``translation_source``
            (``curadoria_humana``) — (Req. 8.2, 8.5, 8.6). ``None`` when the operationalization is
            suppressed (no upstream technique — Req. 8.1).
        parameters: 2nd artifact — the
            :class:`~app.services.environment.operationalization.EnvironmentParameters`
            derived from the commands (hosts/services/``network_context``),
            destined for the environment phase (Req. 8.3, 8.4).
        environment_requirements: per-technique needs (hosts, OS, ports, services,
            files, dependencies) keyed by ``technique_id`` (design D13).
        negotiation: outcome of the ``op_agent``/``env_agent`` negotiation
            (rounds, objections and the planned emulability per technique,
            design D14).
        origin: Operationalization origin — ``curadoria_humana`` today;
            extensible to ``ai_generated`` without changing the model (Req. 8.6,
            16.2, 16.4).
    """

    campaign_id: str
    abilities: OperationalizationOutput | None = None
    parameters: EnvironmentParameters
    environment_requirements: dict[str, TechniqueEnvironmentRequirements] = Field(
        default_factory=dict
    )
    negotiation: NegotiationResult = Field(default_factory=NegotiationResult)
    origin: TranslationSource = TranslationSource.HUMAN_CURATION


# ---------------------------------------------------------------------------
# Per-origin seam (Protocol) — the operationalization phase (task 5.2)
# ---------------------------------------------------------------------------


@runtime_checkable
class OperationalizerByOrigin(Protocol):
    """Per-**origin** operationalization phase seam — Req. 8.6, 16.2.

    A ``@runtime_checkable Protocol`` that defines the **extension point** of the
    operationalization, following the precedent of the other per-origin seams
    (``FlowGenerator`` in the flow phase, ``EnvironmentProvisioner`` in the environment phase): each
    origin (``curadoria_humana`` today, ``ai_generated`` in the future) is an
    implementation interchangeable by injection, **without** redesign (Req. 16.2,
    16.4).

    Any object that exposes these operations satisfies the protocol — no explicit
    inheritance is required (structural duck typing):

    - ``origin()`` — the :class:`~app.models.enums.TranslationSource` this
      implementation stamps on the output (``ProducedOperationalization.origin``
      and ``EnvironmentParameters.origin``).
    - ``operationalize(campaign, flow)`` — produces the **two** typed operationalization phase
      artifacts (ordered Abilities + ``EnvironmentParameters``) from the
      Campaign's *slug* and the attack flow (flow phase output).

    The AI implementation is ``AiOperationalizer`` (Req. 16.2).
    """

    def origin(self) -> TranslationSource:
        """The :class:`~app.models.enums.TranslationSource` of this implementation."""
        ...

    def operationalize(self, campaign: str, flow: FlowView) -> ProducedOperationalization:
        """Produce the two operationalization phase artifacts (Abilities + ``EnvironmentParameters``).

        ``flow`` is the flow phase output (the chosen attack flow); the curation
        implementation uses its presence as a signal of the curated path and
        derives the parameters from the persisted data (no network, no AI —
        Req. 11.3, 11.4).
        """
        ...


# ---------------------------------------------------------------------------
# Pure service-inference heuristic from the commands (Req. 8.3)
# ---------------------------------------------------------------------------

# Patterns (regex) → readable description of the service/vulnerability to
# provision. Pure and deterministic; applied over the attacker commands and the
# target setup commands of a technique. The order is stable for a
# deterministic output.
_SERVICE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bflask\b", re.IGNORECASE), "Flask server (HTTP)"),
    (re.compile(r"\bport=\"?(\d+)\"?|:(\d{2,5})\b"), "HTTP service on an exposed port"),
    (re.compile(r"\bsshpass\b|\bssh\b", re.IGNORECASE), "SSH access"),
    (re.compile(r"\bsudo\b|\bNOPASSWD\b", re.IGNORECASE), "passwordless sudo"),
    (re.compile(r"\bnc\b|\bnetcat\b|/dev/tcp/", re.IGNORECASE), "listener/reverse shell (netcat)"),
    (re.compile(r"\bchmod \+s\b|setuid\(", re.IGNORECASE), "SUID binary (privilege escalation)"),
    (re.compile(r"\bdnsmasq\b|\bdig\b|dnsutils", re.IGNORECASE), "DNS service"),
    (re.compile(r"docker\.sock", re.IGNORECASE), "exposed Docker socket"),
    (re.compile(r"\bxmrig\b", re.IGNORECASE), "miner (xmrig)"),
)


def _software_version_text(software: dict) -> str | None:
    """Readable version of an intel software entry: exact version, else the range."""
    exact = software.get("exact_version")
    if exact:
        return str(exact)
    version_range = software.get("version_range")
    if isinstance(version_range, dict):
        lower, upper = version_range.get("lower"), version_range.get("upper")
        if lower and upper:
            return f"{lower} - {upper}"
        if lower or upper:
            return str(lower or upper)
    return None


def _intel_software(intel: dict | None) -> list[dict]:
    """Valid software entries (with an ``identity``) of an intel finding dump."""
    if not isinstance(intel, dict):
        return []
    entries = intel.get("software")
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, dict) and str(e.get("identity") or "").strip()]


def render_intel_facts(intel: dict | None) -> str:
    """Text block naming the identified software, for the command-drafting prompt.

    Returns an empty string when there is no usable intel, so callers behave
    exactly as before.
    """
    lines: list[str] = []
    for software in _intel_software(intel):
        line = f"- {str(software['identity']).strip()}"
        version = _software_version_text(software)
        if version:
            line += f" version {version}"
        cves = [str(c) for c in software.get("cve_ids") or [] if c]
        if cves:
            line += f" ({', '.join(cves)})"
        lines.append(line)
    if not lines:
        return ""
    return (
        "Identified software the campaign targets (use these real names and versions "
        "in the commands when relevant):\n" + "\n".join(lines)
    )


def _apply_intel(
    services: list[RequiredService], text: str, intel: dict | None
) -> list[RequiredService]:
    """Fill identity/version/CVEs on services that map to identified software.

    A service maps to a software when the software identity appears (whole word,
    case-insensitive) in the commands text or in the service description.
    """
    entries = _intel_software(intel)
    if not entries:
        return services
    result: list[RequiredService] = []
    for service in services:
        update: dict = {}
        for software in entries:
            identity = str(software["identity"]).strip()
            pattern = re.compile(rf"(?<!\w){re.escape(identity)}(?!\w)", re.IGNORECASE)
            if pattern.search(text) or pattern.search(service.description):
                update = {
                    "software_identity": identity,
                    "software_version": _software_version_text(software),
                    "cve_ids": [str(c) for c in software.get("cve_ids") or [] if c],
                }
                break
        result.append(service.model_copy(update=update) if update else service)
    return result


def _infer_services(
    commands: list[str], technique: str | None, intel: dict | None = None
) -> list[RequiredService]:
    """Infer services/vulnerabilities to provision from ``commands``.

    Pure and deterministic: matches each pattern of :data:`_SERVICE_PATTERNS`
    against the concatenated text of the commands (attacker commands + target
    setup commands of a technique) and returns one :class:`RequiredService` per
    unique matched pattern, stamping ``origin_technique`` with the technique's
    ``technique_id`` when available (Req. 8.3). It accesses neither network nor AI.

    When ``intel`` (an ``IntelFinding`` dump) is given, services that map to an
    identified software also carry its identity, version and CVE ids (Req. 3.2).
    Without intel the result is exactly the same as before.
    """
    if not commands:
        return []
    text = "\n".join(commands)
    services: list[RequiredService] = []
    seen: set[str] = set()
    for pattern, description in _SERVICE_PATTERNS:
        if description in seen:
            continue
        if pattern.search(text):
            services.append(RequiredService(description=description, origin_technique=technique))
            seen.add(description)
    return _apply_intel(services, text, intel)


__all__ = [
    "OperationalizerByOrigin",
    "ProducedOperationalization",
]

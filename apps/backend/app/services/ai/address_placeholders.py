"""Address placeholders: keep lab IPs out of LLM prompts, restore them after.

Prompts carry symbolic tokens such as ``{{KALI_IP}}`` instead of real lab
addresses. After the LLM answers, :func:`resolve_address_placeholders`
replaces each known token with its concrete address and reports unknown ones
so the caller can discard the command (``unknown_address_placeholder``).

The table is built from ``ATTACKER_STATIC_IPS`` (the Fixed_Attacker addresses). A
container with several addresses gets one token per address: the first is
``{{NAME_IP}}``, the next ``{{NAME_IP_2}}`` and so on, in the order of
``ATTACKER_STATIC_IPS``.

Both directions use a single ``re.sub`` with a function replacer, so inserted
text is never rescanned and backslashes, ``$`` or digits stay literal.
Concrete values contain no ``{{...}}`` token, so resolving an already
resolved text changes nothing.

Role tokens (``{{TARGET_<ROLE>_IP}}``, ``{{TARGET_<ROLE>_<NETWORK_KEY>_IP}}`` and the
alias spellings of the Target_Plan) are **deferred**: the table lists their
spellings in ``deferred`` without an address, because the real address is
leased later, in the environment phase. :func:`resolve_address_placeholders`
keeps them intact and does not report them as unknown. Binding them to leased
addresses is the job of ``app.services.environment.address_binder``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.services.environment.target_plan import TargetPlan

# Any token shaped like an address placeholder, known or not.
_TOKEN_RE = re.compile(r"\{\{[A-Za-z][A-Za-z0-9_]*_IP(?:_\d+)?\}\}")

# An IPv4 literal that is not part of a longer dotted/numeric run.
_IPV4_RE = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.]*\d)")


class PlaceholderTable(BaseModel):
    """Maps each Address_Placeholder to its concrete lab address."""

    entries: dict[str, str] = Field(default_factory=dict)  # "{{KALI_IP}}" -> "192.168.10.20"
    # Role tokens of the Target_Plan: valid spellings with no address yet (bound later).
    deferred: frozenset[str] = Field(default_factory=frozenset)

    def reverse(self) -> dict[str, str]:
        """Concrete address -> placeholder."""
        return {value: token for token, value in self.entries.items()}


class AddressResolution(BaseModel):
    """Result of resolving placeholders in a text."""

    text: str
    unknown_tokens: list[str] = Field(default_factory=list)


def build_placeholder_table(plan: TargetPlan | None = None) -> PlaceholderTable:
    """Build the placeholder table from ``ATTACKER_STATIC_IPS`` and, optionally, a plan.

    Attacker tokens carry their fixed address. With a ``plan``, every spelling of its
    token table (short, long and alias forms) goes into ``deferred``.
    """
    # Lazy import: the environment package imports ``app.services.ai`` modules.
    from app.services.environment.lab_topology import ATTACKER_STATIC_IPS

    counts: dict[str, int] = {}
    entries: dict[str, str] = {}
    for address, container in ATTACKER_STATIC_IPS.items():
        base = re.sub(r"[^A-Z0-9]+", "_", container.upper()).strip("_")
        counts[base] = counts.get(base, 0) + 1
        suffix = "" if counts[base] == 1 else f"_{counts[base]}"
        entries[f"{{{{{base}_IP{suffix}}}}}"] = address
    deferred: frozenset[str] = frozenset()
    if plan is not None:
        from app.services.environment.target_plan import build_token_table

        deferred = frozenset(build_token_table(plan))
    return PlaceholderTable(entries=entries, deferred=deferred)


def mask_addresses(text: str, table: PlaceholderTable) -> str:
    """Replace every lab address in ``text`` with its placeholder (prompt side)."""
    if not text:
        return text
    reverse = table.reverse()

    def _mask(match: re.Match[str]) -> str:
        return reverse.get(match.group(0), match.group(0))

    return _IPV4_RE.sub(_mask, text)


def resolve_address_placeholders(text: str, table: PlaceholderTable) -> AddressResolution:
    """Replace known placeholders with concrete addresses (after the LLM call).

    Unknown tokens are kept in the text and listed, in order of first
    appearance and without duplicates, in ``unknown_tokens``. Deferred role
    tokens are kept intact and are not unknown.
    """
    unknown: list[str] = []

    def _resolve(match: re.Match[str]) -> str:
        token = match.group(0)
        value = table.entries.get(token)
        if value is None:
            if token in table.deferred:
                return token
            if token not in unknown:
                unknown.append(token)
            return token
        return value

    return AddressResolution(text=_TOKEN_RE.sub(_resolve, text or ""), unknown_tokens=unknown)

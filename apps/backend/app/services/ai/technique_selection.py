"""Deterministic Technique_Set selection (Selection_Policy).

Pure function: no I/O, no randomness. The same inputs (in any order) always
give the same ordered Technique_Set. The LLM never picks techniques.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Literal

from pydantic import BaseModel, Field

SELECTION_POLICY_VERSION = "1"

ExclusionReason = Literal[
    "no_candidate_for_platform",
    "no_command_in_pool",
    "over_size_limit",
    "revoked_or_deprecated",
]

_TECHNIQUE_ID = re.compile(r"^T(\d+)(?:\.(\d+))?$", re.IGNORECASE)


class Exclusion(BaseModel):
    """A technique left out of the Technique_Set, with the reason code."""

    technique_id: str
    reason_code: ExclusionReason


class Selection(BaseModel):
    """Ordered Technique_Set plus the exclusions, in natural id order."""

    technique_set: list[str] = Field(default_factory=list)
    exclusions: list[Exclusion] = Field(default_factory=list)


def natural_technique_key(technique_id: str) -> tuple[int, int, int, str]:
    """Sort key: ``T1059`` < ``T1059.001`` < ``T1059.002`` < ``T1100``.

    Ids that do not look like ATT&CK ids sort after all valid ones, by text.
    """
    match = _TECHNIQUE_ID.match(technique_id)
    if match is None:
        return (1, 0, 0, technique_id)
    sub = int(match.group(2)) if match.group(2) is not None else -1
    return (0, int(match.group(1)), sub, technique_id)


def _matches_platform(entry: dict, platform: str) -> bool:
    value = entry.get("platform")
    return isinstance(value, str) and value.strip().lower() == platform


def select_techniques(
    campaign_techniques: Iterable[str],
    pool_lookup: Callable[[str], list[dict]],
    platform: str,
    max_size: int | None,
) -> Selection:
    """Select the Technique_Set of a Run.

    Duplicates are removed and ids are sorted in natural order. A technique
    with no pool entry is excluded as ``no_command_in_pool``; one whose entries
    do not match ``platform`` is excluded as ``no_candidate_for_platform``.
    When ``max_size`` is set, the first ``max_size`` eligible techniques are
    kept and the rest are excluded as ``over_size_limit``.
    """
    wanted = platform.strip().lower()
    ordered = sorted(set(campaign_techniques), key=natural_technique_key)

    eligible: list[str] = []
    exclusions: list[Exclusion] = []
    for technique_id in ordered:
        pool = pool_lookup(technique_id)
        if not pool:
            exclusions.append(
                Exclusion(technique_id=technique_id, reason_code="no_command_in_pool")
            )
        elif not any(_matches_platform(entry, wanted) for entry in pool):
            exclusions.append(
                Exclusion(technique_id=technique_id, reason_code="no_candidate_for_platform")
            )
        else:
            eligible.append(technique_id)

    if max_size is not None:
        limit = max(max_size, 0)
        for technique_id in eligible[limit:]:
            exclusions.append(Exclusion(technique_id=technique_id, reason_code="over_size_limit"))
        eligible = eligible[:limit]

    exclusions.sort(key=lambda item: natural_technique_key(item.technique_id))
    return Selection(technique_set=eligible, exclusions=exclusions)

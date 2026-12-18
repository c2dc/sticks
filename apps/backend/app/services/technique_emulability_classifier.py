"""Target-based, lazy classifier that fills ``technique_emulability``.

Emulability depends on the TARGET of the technique: can the target run in a Docker
Linux container? The command base (``technique_commands``, Atomic Red Team) is a
reference only. The agent creates the commands, so nothing here reads it.

The rule is a pure function of data in ``stix_campaign_techniques`` (``tactic`` and
``platforms``, the lowercase ``x_mitre_platforms`` list) and the technique id. Steps,
in order:

1. ``dispensable``: the technique happens outside the target. Reason codes:
   ``pre_platform`` (platforms == ``['pre']``), ``off_target_tactic`` (every tactic is
   reconnaissance or resource-development), ``social_engineering`` (T1566.*, T1534,
   T1598.*, T1204.*, T1656, T1684.*).
2. ``container``: platforms include ``linux`` or ``containers`` (reason codes
   ``linux_platform`` / ``container_platform``). This covers T1190, T1059.* and every
   technique with a Linux variant.
3. ``not_container``: platforms are known but contain no Linux or containers. Reason
   codes: ``windows_only``, ``macos_only``, ``network_device``, ``hypervisor`` (esxi),
   ``cloud_service`` (iaas / saas / identity provider / office suite) and
   ``no_linux_platform`` as the fallback (e.g. windows + macos, or mixed groups).

Unknown platforms (NULL or empty list): the safe, documented choice is to NOT assume
a container. The technique is ``container`` (reason ``platform_unknown_linux_family``)
only when its base id belongs to :data:`LINUX_CAPABLE_FAMILIES`, techniques that are
known to run on Linux targets regardless of recorded platforms. Otherwise it is
``not_container`` with reason ``platform_data_missing``.

Classification is applied lazily by :func:`ensure_classified`: only ids without a
stored row (or whose row has no ``reason_code``) are classified. It upserts and
flushes. The caller owns the commit.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.domain import (
    StixCampaign,
    StixCampaignTechnique,
    StixTechnique,
    TechniqueEmulability,
)
from app.models.enums import TechniqueEmulabilityKind

OFF_TARGET_TACTICS = frozenset({"reconnaissance", "resource-development"})
SOCIAL_ENGINEERING_PREFIXES = ("T1566", "T1534", "T1598", "T1204", "T1656", "T1684")
CONTAINER_PLATFORMS = frozenset({"linux", "containers"})

# Base ids used when the platform list is unknown: families that run on Linux targets.
LINUX_CAPABLE_FAMILIES = frozenset(
    {
        "T1190",  # exploit public-facing application
        "T1059",  # command and scripting interpreter
        "T1068",  # privilege escalation exploit
        "T1105",  # ingress tool transfer
        "T1083",  # file and directory discovery
        "T1082",  # system information discovery
        "T1057",  # process discovery
        "T1070",  # indicator removal
        "T1053",  # scheduled task / job (cron)
        "T1552",  # unsecured credentials
    }
)

_PLATFORM_REASON = {
    "windows": "windows_only",
    "macos": "macos_only",
    "network devices": "network_device",
    "esxi": "hypervisor",
    "iaas": "cloud_service",
    "saas": "cloud_service",
    "identity provider": "cloud_service",
    "office suite": "cloud_service",
}


@dataclass(frozen=True)
class EmulabilityVerdict:
    """Kind of a technique plus the short code that explains it."""

    kind: TechniqueEmulabilityKind
    reason_code: str


def is_social_engineering(technique_id: str) -> bool:
    """True when the id is a social-engineering technique or one of its sub-techniques."""
    return technique_id.split(".", 1)[0] in SOCIAL_ENGINEERING_PREFIXES


def classify_technique(
    technique_id: str, tactics: Iterable[str], platforms: Sequence[str] | None
) -> EmulabilityVerdict:
    """Pure target-based classification of one technique (see the module docstring)."""
    tactic_set = {t.strip().lower() for t in tactics if t and t.strip()}
    platform_set = {p.strip().lower() for p in (platforms or []) if p and p.strip()}

    if platform_set == {"pre"}:
        return EmulabilityVerdict(TechniqueEmulabilityKind.DISPENSABLE, "pre_platform")
    if is_social_engineering(technique_id):
        return EmulabilityVerdict(TechniqueEmulabilityKind.DISPENSABLE, "social_engineering")
    if tactic_set and tactic_set <= OFF_TARGET_TACTICS:
        return EmulabilityVerdict(TechniqueEmulabilityKind.DISPENSABLE, "off_target_tactic")

    if not platform_set:
        if technique_id.split(".", 1)[0] in LINUX_CAPABLE_FAMILIES:
            return EmulabilityVerdict(
                TechniqueEmulabilityKind.CONTAINER, "platform_unknown_linux_family"
            )
        return EmulabilityVerdict(TechniqueEmulabilityKind.NOT_CONTAINER, "platform_data_missing")

    if "linux" in platform_set:
        return EmulabilityVerdict(TechniqueEmulabilityKind.CONTAINER, "linux_platform")
    if "containers" in platform_set:
        return EmulabilityVerdict(TechniqueEmulabilityKind.CONTAINER, "container_platform")

    reasons = {_PLATFORM_REASON.get(p, "no_linux_platform") for p in platform_set}
    reason = reasons.pop() if len(reasons) == 1 else "no_linux_platform"
    return EmulabilityVerdict(TechniqueEmulabilityKind.NOT_CONTAINER, reason)


def load_technique_facts(
    session: Session, package_id: int, technique_ids: Iterable[str]
) -> dict[str, tuple[set[str], list[str] | None]]:
    """Tactics and platforms (``None`` when never recorded) per technique id of a package.

    Facts come from ``stix_techniques`` of the package. A technique missing there falls
    back to ``stix_campaign_techniques`` of the same package (union of its rows).
    """
    ids = sorted({t.strip() for t in technique_ids if t and t.strip()})
    facts: dict[str, tuple[set[str], list[str] | None]] = {}
    if not ids:
        return facts
    for technique_id, tactics, platforms in session.execute(
        select(StixTechnique.technique_id, StixTechnique.tactics, StixTechnique.platforms).where(
            StixTechnique.package_id == package_id, StixTechnique.technique_id.in_(ids)
        )
    ).all():
        facts[technique_id] = (
            {str(t).strip().lower() for t in (tactics or []) if t and str(t).strip()},
            sorted({str(p).strip().lower() for p in platforms if p}) if platforms else None,
        )

    missing = [t for t in ids if t not in facts]
    if missing:
        tactics_by_id: dict[str, set[str]] = {}
        platforms_by_id: dict[str, set[str] | None] = {}
        for technique_id, tactic, platforms in session.execute(
            select(
                StixCampaignTechnique.technique_id,
                StixCampaignTechnique.tactic,
                StixCampaignTechnique.platforms,
            )
            .join(StixCampaign, StixCampaign.id == StixCampaignTechnique.campaign_id)
            .where(
                StixCampaign.package_id == package_id,
                StixCampaignTechnique.technique_id.in_(missing),
            )
        ).all():
            bucket = tactics_by_id.setdefault(technique_id, set())
            if tactic and tactic.strip():
                bucket.add(tactic.strip().lower())
            if platforms:
                current = platforms_by_id.get(technique_id) or set()
                current.update(str(p).strip().lower() for p in platforms if p)
                platforms_by_id[technique_id] = current
            else:
                platforms_by_id.setdefault(technique_id, None)
        for technique_id in missing:
            found = platforms_by_id.get(technique_id)
            facts[technique_id] = (
                tactics_by_id.get(technique_id, set()),
                sorted(found) if found else None,
            )
    return facts


def ensure_classified(
    session: Session, package_id: int, technique_ids: Iterable[str]
) -> dict[str, EmulabilityVerdict]:
    """Classify the given ids with no stored verdict in the package; return all verdicts.

    Ids with a stored row that has a ``reason_code`` are returned as stored. Ids with
    no row, or a row without ``reason_code``, are classified with
    :func:`classify_technique`, upserted (``package_id``, ``reason_code``,
    ``classified_at``) and flushed. No commit.
    """
    ids = sorted({t.strip() for t in technique_ids if t and t.strip()})
    if not ids:
        return {}
    existing = {
        row.technique_id: row
        for row in session.execute(
            select(TechniqueEmulability).where(
                TechniqueEmulability.package_id == package_id,
                TechniqueEmulability.technique_id.in_(ids),
            )
        ).scalars()
    }
    verdicts: dict[str, EmulabilityVerdict] = {}
    pending: list[str] = []
    for technique_id in ids:
        row = existing.get(technique_id)
        if row is not None and row.reason_code:
            verdicts[technique_id] = EmulabilityVerdict(row.emulability, row.reason_code)
        else:
            pending.append(technique_id)

    if pending:
        facts = load_technique_facts(session, package_id, pending)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        for technique_id in pending:
            tactics, platforms = facts[technique_id]
            verdict = classify_technique(technique_id, tactics, platforms)
            verdicts[technique_id] = verdict
            row = existing.get(technique_id)
            if row is None:
                session.add(
                    TechniqueEmulability(
                        package_id=package_id,
                        technique_id=technique_id,
                        emulability=verdict.kind,
                        reason_code=verdict.reason_code,
                        classified_at=now,
                    )
                )
            else:
                row.emulability = verdict.kind
                row.reason_code = verdict.reason_code
                row.classified_at = now
        session.flush()
    return verdicts


def classify_package(
    session: Session, package_id: int, *, include_inactive: bool = False
) -> dict[str, EmulabilityVerdict]:
    """Classify and persist every active technique of the package (flush, no commit).

    Revoked and deprecated techniques are skipped unless ``include_inactive`` is true.
    """
    query = select(StixTechnique.technique_id).where(StixTechnique.package_id == package_id)
    if not include_inactive:
        query = query.where(StixTechnique.revoked.is_(False), StixTechnique.deprecated.is_(False))
    return ensure_classified(session, package_id, session.execute(query).scalars().all())


def resolve_campaign_package_id(session: Session, campaign_id: str) -> int | None:
    """Id of the STIX package a campaign is read from (``None`` when there is none)."""
    from app.services.ai.campaign_platform import _campaign_technique_ids

    _ids, package = _campaign_technique_ids(session, campaign_id)
    return package.id if package is not None else None


__all__ = [
    "EmulabilityVerdict",
    "classify_package",
    "classify_technique",
    "ensure_classified",
    "is_social_engineering",
    "load_technique_facts",
    "resolve_campaign_package_id",
]

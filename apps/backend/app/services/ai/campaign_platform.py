"""Campaign platform: the operating system family of a campaign.

The campaign table has no platform column, so the platform is derived from the
ATT&CK data: the ``x_mitre_platforms`` of the attack-patterns of the campaign
techniques are counted for ``windows``, ``linux`` and ``macos``. The platform with
the highest count wins. A tie resolves in the fixed order ``windows``, ``linux``,
``macos``. When no technique carries platform data, :class:`PlatformUnknownError`
is raised (the Run then fails with the cause ``platform_unknown``).

The counting itself (:func:`count_platforms`, :func:`decide_platform`) is pure.
:func:`resolve_campaign_platform` reads the campaign techniques from the database
and the attack-patterns from the stored STIX bundle of the package.

_Requirements: 7.1, 7.5, 7.6_
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models.domain import (
    Ability,
    StixCampaign,
    StixCampaignTechnique,
    StixPackage,
)
from app.services.stix.bundle_store import get_bundle_store

__all__ = [
    "PLATFORM_ORDER",
    "SUPPORTED_EMULATION_PLATFORM",
    "CampaignPlatform",
    "PlatformDecision",
    "PlatformUnknownError",
    "count_platforms",
    "decide_platform",
    "resolve_campaign_platform",
    "resolve_platform_counts",
]

logger = logging.getLogger(__name__)

CampaignPlatform = Literal["windows", "linux", "macos"]

# Platform every Run emulates. The lab is Docker-only, so only Linux is supported.
# Windows emulation needs VMs; when VM support lands, this is the value to change.
SUPPORTED_EMULATION_PLATFORM: CampaignPlatform = "linux"

# Tie-break order (Req. 7.1).
PLATFORM_ORDER: tuple[CampaignPlatform, ...] = ("windows", "linux", "macos")

_PLATFORM_ALIASES: dict[str, CampaignPlatform] = {
    "windows": "windows",
    "linux": "linux",
    "macos": "macos",
    "mac os": "macos",
    "os x": "macos",
}


class PlatformUnknownError(Exception):
    """No technique of the campaign carries platform data (Req. 7.6)."""


class PlatformDecision(BaseModel):
    """The chosen platform and the counts behind it (stored in the Run_Manifest)."""

    platform: CampaignPlatform
    counts: dict[str, int]


def _normalize(value: Any) -> CampaignPlatform | None:
    if not isinstance(value, str):
        return None
    return _PLATFORM_ALIASES.get(value.strip().lower())


def count_platforms(platforms_by_technique: Iterable[Iterable[str]]) -> dict[str, int]:
    """Count the platforms over the techniques, one vote per technique and platform.

    Platforms other than windows, linux and macos (for example ``Containers``) are
    ignored. The result always has the three keys, in ``PLATFORM_ORDER``.
    """
    counts: dict[str, int] = dict.fromkeys(PLATFORM_ORDER, 0)
    for platforms in platforms_by_technique:
        seen = {p for p in (_normalize(v) for v in platforms) if p is not None}
        for name in seen:
            counts[name] += 1
    return counts


def decide_platform(counts: Mapping[str, int]) -> PlatformDecision:
    """Pick the highest count; ties resolve in ``PLATFORM_ORDER``.

    Raises :class:`PlatformUnknownError` when every count is zero.
    """
    full = {name: int(counts.get(name, 0)) for name in PLATFORM_ORDER}
    best = max(full.values())
    if best <= 0:
        raise PlatformUnknownError("no technique of the campaign carries platform data")
    chosen = next(name for name in PLATFORM_ORDER if full[name] == best)
    return PlatformDecision(platform=chosen, counts=full)


def _external_attack_id(obj: Mapping[str, Any]) -> str | None:
    for ref in obj.get("external_references") or []:
        if isinstance(ref, Mapping) and ref.get("source_name") == "mitre-attack":
            external_id = ref.get("external_id")
            if isinstance(external_id, str):
                return external_id
    return None


def platforms_by_technique_id(
    bundle: Mapping[str, Any], technique_ids: Iterable[str]
) -> dict[str, list[str]]:
    """Map each wanted technique id to the ``x_mitre_platforms`` of its attack-pattern.

    A non-revoked, non-deprecated attack-pattern is preferred when the bundle holds
    several objects with the same ATT&CK id. Ids without platform data are omitted.
    """
    wanted = set(technique_ids)
    found: dict[str, tuple[bool, list[str]]] = {}
    for obj in bundle.get("objects") or []:
        if not isinstance(obj, Mapping) or obj.get("type") != "attack-pattern":
            continue
        attack_id = _external_attack_id(obj)
        if attack_id is None or attack_id not in wanted:
            continue
        platforms = obj.get("x_mitre_platforms")
        if not isinstance(platforms, list) or not platforms:
            continue
        active = not (obj.get("revoked") or obj.get("x_mitre_deprecated"))
        previous = found.get(attack_id)
        if previous is None or (active and not previous[0]):
            found[attack_id] = (active, [str(p) for p in platforms])
    return {attack_id: platforms for attack_id, (_, platforms) in found.items()}


def _campaign_technique_ids(
    session: Session, campaign_id: str
) -> tuple[list[str], StixPackage | None]:
    """Technique ids of the campaign and the STIX package they come from.

    STIX campaign techniques are used when the campaign matches a STIX campaign
    (latest package first). Otherwise the abilities of the campaign are used and the
    latest package that has a stored bundle supplies the platform data.
    """
    stix_campaign = session.execute(
        select(StixCampaign)
        .join(StixPackage, StixPackage.id == StixCampaign.package_id)
        .where(or_(StixCampaign.curated_slug == campaign_id, StixCampaign.stix_id == campaign_id))
        .order_by(StixPackage.downloaded_at.desc(), StixPackage.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if stix_campaign is not None:
        ids = session.execute(
            select(StixCampaignTechnique.technique_id).where(
                StixCampaignTechnique.campaign_id == stix_campaign.id
            )
        ).scalars()
        package = session.get(StixPackage, stix_campaign.package_id)
        technique_ids = sorted(set(ids))
        if technique_ids:
            return technique_ids, package

    ability_ids = session.execute(
        select(Ability.technique_id).where(
            Ability.campaign_id == campaign_id, Ability.technique_id.is_not(None)
        )
    ).scalars()
    package = session.execute(
        select(StixPackage)
        .where(StixPackage.sha256.is_not(None))
        .order_by(StixPackage.downloaded_at.desc(), StixPackage.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return sorted({t for t in ability_ids if t}), package


def _load_bundle(package: StixPackage) -> dict[str, Any] | None:
    """Read the stored bundle of the package; ``None`` when it cannot be read."""
    try:
        if package.sha256:
            raw = get_bundle_store().open(package.sha256)
        elif package.bundle_path:
            raw = Path(package.bundle_path).read_bytes()
        else:
            return None
        bundle = json.loads(raw)
    except (OSError, ValueError) as exc:
        logger.warning("STIX bundle of package %s is not readable: %s", package.id, exc)
        return None
    return bundle if isinstance(bundle, dict) else None


def _stored_platforms(
    session: Session, package: StixPackage, technique_ids: list[str]
) -> dict[str, list[str]]:
    """Platforms saved on ``stix_campaign_techniques`` of the package, by technique id."""
    rows = session.execute(
        select(StixCampaignTechnique.technique_id, StixCampaignTechnique.platforms)
        .join(StixCampaign, StixCampaign.id == StixCampaignTechnique.campaign_id)
        .where(
            StixCampaign.package_id == package.id,
            StixCampaignTechnique.technique_id.in_(technique_ids),
            StixCampaignTechnique.platforms.is_not(None),
        )
    ).all()
    return {tid: list(platforms) for tid, platforms in rows if platforms}


def resolve_platform_counts(session: Session, campaign_id: str) -> dict[str, int]:
    """Count the platforms of the campaign techniques, for information only.

    The platforms saved on the technique rows are used first; techniques without a
    saved value fall back to the stored STIX bundle. Never raises for missing data:
    the result is ``{}`` when the campaign has no techniques, no STIX package or no
    platform data.
    """
    technique_ids, package = _campaign_technique_ids(session, campaign_id)
    if not technique_ids or package is None:
        return {}
    by_technique = _stored_platforms(session, package, technique_ids)
    missing = [t for t in technique_ids if t not in by_technique]
    if missing:
        bundle = _load_bundle(package)
        if bundle is not None:
            by_technique.update(platforms_by_technique_id(bundle, missing))
    if not by_technique:
        return {}
    return count_platforms(by_technique.values())


def resolve_campaign_platform(session: Session, campaign_id: str) -> PlatformDecision:
    """Derive the Campaign_Platform from the STIX data of the campaign techniques.

    Raises :class:`PlatformUnknownError` when the campaign has no techniques, the
    bundle is unavailable, or no technique carries platform data.
    """
    technique_ids, package = _campaign_technique_ids(session, campaign_id)
    if not technique_ids:
        raise PlatformUnknownError(f"campaign {campaign_id!r} has no techniques")
    if package is None:
        raise PlatformUnknownError("no STIX package is available")
    bundle = _load_bundle(package)
    if bundle is None:
        raise PlatformUnknownError(f"the STIX bundle of package {package.id} is unavailable")
    by_technique = platforms_by_technique_id(bundle, technique_ids)
    return decide_platform(count_platforms(by_technique.values()))

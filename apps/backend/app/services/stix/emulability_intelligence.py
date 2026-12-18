"""Emulability intelligence of a STIX package version.

The figures come from the full technique catalog of the version (``stix_techniques``)
joined with the verdicts stored in ``technique_emulability``. The verdicts are computed
the first time they are needed (:func:`classify_package`), persisted, and reused
afterwards; nothing is recomputed once stored.

Scopes:

* ``all_techniques``: every ACTIVE technique of the version (not revoked, not
  deprecated). Revoked and deprecated techniques are excluded from every figure and
  only counted in ``techniques_revoked_or_deprecated``.
* ``campaign_used``: the active techniques used by at least one campaign of the
  version (``stix_campaign_techniques`` of that package).

Note: ATT&CK Enterprise has no explicit ``firmware`` platform. The closest platforms
are ``network devices`` and ``esxi`` (hypervisor).

This module has two layers: pure aggregation (:func:`build_emulability`, no I/O) and
:class:`EmulabilityIntelligenceReader`, which reads the database and lazily persists
the verdicts of a package (it commits only that cache).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.domain import (
    StixCampaign,
    StixCampaignTechnique,
    StixPackage,
    StixTechnique,
    TechniqueEmulability,
)
from app.models.enums import TechniqueEmulabilityKind
from app.services.stix.stix_package_read_service import (
    StixPackageNotPersistedError,
    StixPackageReadService,
)
from app.services.stix.stix_service import _semantic_version_key
from app.services.technique_emulability_classifier import classify_package

SCOPE = "all_techniques"
BLOCKING_LIST_CAP = 200
OTHER_COMBINATIONS_CAP = 10

# --- Single place of the mapping reason code / platform -> owner's categories -------

# Classifier reason codes that need a VM (target runs a non-Linux OS or a hypervisor).
VM_CANDIDATE_REASONS = frozenset({"windows_only", "macos_only", "hypervisor"})
# Classifier reason codes whose target is hardware or a cloud service (out of scope).
OUT_OF_SCOPE_REASONS = frozenset({"network_device", "cloud_service"})

LINUX_PLATFORMS = frozenset({"linux", "containers"})
CLOUD_PLATFORMS = frozenset({"iaas", "saas", "identity provider", "office suite"})

# Fixed display order.
TARGET_CATEGORIES = (
    "windows_only",
    "linux_capable",
    "macos_only",
    "windows_macos",
    "network_devices",
    "hypervisor_esxi",
    "cloud_services",
    "pre_attack",
    "other_mixed",
)


def target_category(platforms: Iterable[str]) -> str:
    """Mutually exclusive target category of a technique, by platforms.

    Precedence (first match wins):

    1. ``pre_attack``: platforms == ``['pre']``.
    2. ``linux_capable``: lists ``linux`` or ``containers`` (as the classifier does, so a
       windows+linux technique is not ``windows_only``).
    3. ``windows_only``: platforms == ``['windows']``.
    4. ``macos_only``: platforms == ``['macos']``.
    5. ``windows_macos``: platforms == ``['windows', 'macos']`` (windows and macos, no
       linux or containers).
    6. ``network_devices``: platforms == ``['network devices']``.
    7. ``hypervisor_esxi``: platforms == ``['esxi']``.
    8. ``cloud_services``: non-empty and every platform is iaas, saas, identity provider
       or office suite.
    9. ``other_mixed``: everything else, i.e. any other mix (e.g. windows + saas, or
       macos + network devices) and unknown (empty) platforms. The platform combinations
       that land here are reported in ``other_combinations``.
    """
    pset = {p.strip().lower() for p in platforms if p and p.strip()}
    if pset == {"pre"}:
        return "pre_attack"
    if pset & LINUX_PLATFORMS:
        return "linux_capable"
    if pset == {"windows"}:
        return "windows_only"
    if pset == {"macos"}:
        return "macos_only"
    if pset == {"windows", "macos"}:
        return "windows_macos"
    if pset == {"network devices"}:
        return "network_devices"
    if pset == {"esxi"}:
        return "hypervisor_esxi"
    if pset and pset <= CLOUD_PLATFORMS:
        return "cloud_services"
    return "other_mixed"


# --- Response models -----------------------------------------------------------------


class KindCounts(BaseModel):
    """Technique counts per classifier kind."""

    container: int = 0
    dispensable: int = 0
    not_container: int = 0


class ReasonCount(BaseModel):
    """Technique count of one classifier reason code."""

    reason_code: str
    kind: str
    count: int


class PlatformCount(BaseModel):
    """Techniques that list a platform (a technique counts once per platform)."""

    platform: str
    count: int


class CategoryCount(BaseModel):
    """Techniques in one mutually exclusive target category."""

    category: str
    count: int


class PlatformCombination(BaseModel):
    """A platform combination of the ``other_mixed`` category and its technique count."""

    platforms: list[str]
    count: int


class EmulabilitySummary(BaseModel):
    """Headline numbers.

    ``emulable_in_container`` = kind container; ``dispensable`` = kind dispensable;
    ``vm_candidates`` = windows_only + macos_only + hypervisor verdicts;
    ``out_of_scope_targets`` = network_device + cloud_service verdicts.
    """

    emulable_in_container: int = 0
    dispensable: int = 0
    vm_candidates: int = 0
    out_of_scope_targets: int = 0


class CampaignUsedSummary(BaseModel):
    """Headline figures of the active techniques used by at least one campaign."""

    techniques_total: int = 0
    by_kind: KindCounts = Field(default_factory=KindCounts)
    summary: EmulabilitySummary = Field(default_factory=EmulabilitySummary)


class CampaignUsedEmulability(CampaignUsedSummary):
    """Campaign-used scope with the breakdowns the screen toggles between."""

    by_reason: list[ReasonCount] = Field(default_factory=list)
    by_target_category: list[CategoryCount] = Field(default_factory=list)
    other_combinations: list[PlatformCombination] = Field(default_factory=list)


class StixPackageEmulability(BaseModel):
    """``GET /api/stix/bases/{version}/emulability`` payload.

    The main figures are for the scope ``all_techniques`` (active techniques).
    ``techniques_total`` equals ``techniques_total_active``.
    """

    version: str
    scope: Literal["all_techniques"] = SCOPE
    techniques_total: int = 0
    techniques_total_active: int = 0
    techniques_revoked_or_deprecated: int = 0
    platform_data_available: bool = False
    by_kind: KindCounts = Field(default_factory=KindCounts)
    summary: EmulabilitySummary = Field(default_factory=EmulabilitySummary)
    by_reason: list[ReasonCount] = Field(default_factory=list)
    by_platform: list[PlatformCount] = Field(default_factory=list)
    by_target_category: list[CategoryCount] = Field(default_factory=list)
    other_combinations: list[PlatformCombination] = Field(default_factory=list)
    blocking_techniques_by_reason: dict[str, list[str]] = Field(default_factory=dict)
    campaign_used: CampaignUsedEmulability = Field(default_factory=CampaignUsedEmulability)


class StixVersionEmulabilityRow(BaseModel):
    """One row of ``GET /api/stix/emulability/versions`` (version comparison).

    Figures are for all active techniques; ``campaign_used`` has the same figures for
    the subset used by campaigns.
    """

    version: str
    techniques_total: int = 0
    techniques_revoked_or_deprecated: int = 0
    platform_data_available: bool = False
    by_kind: KindCounts = Field(default_factory=KindCounts)
    summary: EmulabilitySummary = Field(default_factory=EmulabilitySummary)
    campaign_used: CampaignUsedSummary = Field(default_factory=CampaignUsedSummary)


# --- Pure aggregation ------------------------------------------------------------------


@dataclass(frozen=True)
class TechniqueRecord:
    """An active technique with its platforms and stored verdict."""

    technique_id: str
    platforms: Sequence[str] | None
    kind: str
    reason_code: str


@dataclass
class _Aggregate:
    kinds: KindCounts
    summary: EmulabilitySummary
    reasons: list[ReasonCount]
    platforms: list[PlatformCount]
    categories: list[CategoryCount]
    combinations: list[PlatformCombination]
    blocking: dict[str, list[str]]


def _aggregate(records: Iterable[TechniqueRecord]) -> _Aggregate:
    kinds = KindCounts()
    summary = EmulabilitySummary()
    reasons: dict[tuple[str, str], int] = defaultdict(int)
    platform_counts: dict[str, int] = defaultdict(int)
    category_counts: dict[str, int] = dict.fromkeys(TARGET_CATEGORIES, 0)
    combos: dict[tuple[str, ...], int] = defaultdict(int)
    blocking: dict[str, list[str]] = defaultdict(list)

    for rec in records:
        setattr(kinds, rec.kind, getattr(kinds, rec.kind) + 1)
        reasons[(rec.reason_code, rec.kind)] += 1
        pset = sorted({p.strip().lower() for p in (rec.platforms or []) if p and p.strip()})
        for platform in pset:
            platform_counts[platform] += 1
        category = target_category(pset)
        category_counts[category] += 1
        if category == "other_mixed":
            combos[tuple(pset)] += 1

        if rec.kind == TechniqueEmulabilityKind.CONTAINER.value:
            summary.emulable_in_container += 1
        elif rec.kind == TechniqueEmulabilityKind.DISPENSABLE.value:
            summary.dispensable += 1
        else:
            blocking[rec.reason_code].append(rec.technique_id)
            if rec.reason_code in VM_CANDIDATE_REASONS:
                summary.vm_candidates += 1
            elif rec.reason_code in OUT_OF_SCOPE_REASONS:
                summary.out_of_scope_targets += 1

    return _Aggregate(
        kinds=kinds,
        summary=summary,
        reasons=[
            ReasonCount(reason_code=code, kind=kind, count=count)
            for (code, kind), count in sorted(
                reasons.items(), key=lambda item: (-item[1], item[0][0])
            )
        ],
        platforms=[
            PlatformCount(platform=name, count=count)
            for name, count in sorted(platform_counts.items(), key=lambda item: (-item[1], item[0]))
        ],
        categories=[
            CategoryCount(category=name, count=category_counts[name]) for name in TARGET_CATEGORIES
        ],
        combinations=[
            PlatformCombination(platforms=list(combo), count=count)
            for combo, count in sorted(combos.items(), key=lambda item: (-item[1], item[0]))[
                :OTHER_COMBINATIONS_CAP
            ]
        ],
        blocking={code: sorted(ids)[:BLOCKING_LIST_CAP] for code, ids in sorted(blocking.items())},
    )


def build_emulability(
    version: str,
    active: Sequence[TechniqueRecord],
    campaign_used_ids: Iterable[str],
    revoked_or_deprecated: int = 0,
) -> StixPackageEmulability:
    """Aggregate the active techniques of a version (pure, no I/O).

    ``active`` are the non revoked, non deprecated techniques with their verdicts.
    ``campaign_used_ids`` are the technique ids used by at least one campaign; only the
    active ones among them count. When no active technique has platforms,
    ``platform_data_available`` is false and the figures stay zero (only the totals are
    reported).
    """
    total = len(active)
    base = StixPackageEmulability(
        version=version,
        techniques_total=total,
        techniques_total_active=total,
        techniques_revoked_or_deprecated=revoked_or_deprecated,
    )
    if not any(rec.platforms for rec in active):
        return base

    used_ids = set(campaign_used_ids)
    used = [rec for rec in active if rec.technique_id in used_ids]
    everything = _aggregate(active)
    subset = _aggregate(used)

    base.platform_data_available = True
    base.by_kind = everything.kinds
    base.summary = everything.summary
    base.by_reason = everything.reasons
    base.by_platform = everything.platforms
    base.by_target_category = everything.categories
    base.other_combinations = everything.combinations
    base.blocking_techniques_by_reason = everything.blocking
    base.campaign_used = CampaignUsedEmulability(
        techniques_total=len(used),
        by_kind=subset.kinds,
        summary=subset.summary,
        by_reason=subset.reasons,
        by_target_category=subset.categories,
        other_combinations=subset.combinations,
    )
    return base


def to_version_row(report: StixPackageEmulability) -> StixVersionEmulabilityRow:
    """Compact comparison row of a full report."""
    return StixVersionEmulabilityRow(
        version=report.version,
        techniques_total=report.techniques_total_active,
        techniques_revoked_or_deprecated=report.techniques_revoked_or_deprecated,
        platform_data_available=report.platform_data_available,
        by_kind=report.by_kind,
        summary=report.summary,
        campaign_used=CampaignUsedSummary(
            techniques_total=report.campaign_used.techniques_total,
            by_kind=report.campaign_used.by_kind,
            summary=report.campaign_used.summary,
        ),
    )


# --- Database access -------------------------------------------------------------------


class EmulabilityIntelligenceReader:
    """Builds the read models from ``stix_techniques`` and the stored verdicts.

    Reading a package classifies and persists its verdicts when they are missing
    (lazy cache, idempotent) and commits only that cache.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def _package_id(self, version: str) -> int:
        package_id = self._session.execute(
            select(StixPackage.id).where(StixPackage.version == version)
        ).scalar_one_or_none()
        if package_id is None:
            raise StixPackageNotPersistedError(version)
        return package_id

    def _catalog(self, package_id: int) -> list[tuple[str, list[str] | None, bool]]:
        """``(technique_id, platforms, active)`` of every technique of the package."""
        rows = self._session.execute(
            select(
                StixTechnique.technique_id,
                StixTechnique.platforms,
                StixTechnique.revoked,
                StixTechnique.deprecated,
            ).where(StixTechnique.package_id == package_id)
        ).all()
        return [
            (tid, [str(p) for p in platforms] if platforms else None, not (revoked or deprecated))
            for tid, platforms, revoked, deprecated in rows
        ]

    def _report(self, version: str, package_id: int) -> StixPackageEmulability:
        catalog = self._catalog(package_id)
        active_ids = {tid for tid, _, active in catalog if active}
        if active_ids:
            # Lazy cache: classify and store only what is missing, then keep that only.
            classify_package(self._session, package_id)
            self._session.commit()
        verdicts = {
            tid: (kind.value, reason or "")
            for tid, kind, reason in self._session.execute(
                select(
                    TechniqueEmulability.technique_id,
                    TechniqueEmulability.emulability,
                    TechniqueEmulability.reason_code,
                ).where(TechniqueEmulability.package_id == package_id)
            ).all()
        }
        active = [
            TechniqueRecord(tid, platforms, *verdicts[tid])
            for tid, platforms, is_active in sorted(catalog)
            if is_active and tid in verdicts
        ]
        used_ids = set(
            self._session.execute(
                select(StixCampaignTechnique.technique_id)
                .join(StixCampaign, StixCampaign.id == StixCampaignTechnique.campaign_id)
                .where(StixCampaign.package_id == package_id)
                .distinct()
            ).scalars()
        )
        return build_emulability(version, active, used_ids, len(catalog) - len(active_ids))

    def package_emulability(self, version: str) -> StixPackageEmulability:
        """Full report of one persisted version.

        Raises:
            StixPackageNotPersistedError: when the version is not persisted.
        """
        return self._report(version, self._package_id(version))

    def versions_emulability(self) -> list[StixVersionEmulabilityRow]:
        """One comparison row per persisted version, newest first.

        A version without platform data is reported with ``platform_data_available``
        false and its verdicts are not computed.
        """
        versions = sorted(
            StixPackageReadService(self._session).list_persisted_versions(),
            key=_semantic_version_key,
            reverse=True,
        )
        rows: list[StixVersionEmulabilityRow] = []
        for version in versions:
            package_id = self._package_id(version)
            has_platforms = any(
                platforms for _, platforms, active in self._catalog(package_id) if active
            )
            if has_platforms:
                rows.append(to_version_row(self._report(version, package_id)))
            else:
                catalog = self._catalog(package_id)
                active_count = sum(1 for _, _, active in catalog if active)
                rows.append(
                    StixVersionEmulabilityRow(
                        version=version,
                        techniques_total=active_count,
                        techniques_revoked_or_deprecated=len(catalog) - active_count,
                    )
                )
        return rows


__all__ = [
    "EmulabilityIntelligenceReader",
    "EmulabilitySummary",
    "StixPackageEmulability",
    "StixVersionEmulabilityRow",
    "build_emulability",
    "target_category",
    "to_version_row",
]

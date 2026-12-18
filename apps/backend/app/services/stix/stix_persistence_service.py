"""StixPersistenceService — transactional, idempotent persistence of a STIX
package into the database.

This service is the single point in the system that writes the STIX tables. It
receives a bundle **already in memory** (downloaded by
:meth:`~app.services.stix.stix_service.StixService.fetch_bundle_raw`). The
original bytes are written once to the bundle store
(:mod:`app.services.stix.bundle_store`) and the download URL, SHA-256 and file
path are recorded on the package row. The service then derives its structured content (type counts, campaigns, techniques per
campaign, actors and actor→campaign attributions) through the pure derivations of
:class:`~app.services.stix.stix_service.StixService` and persists it inside a
single transaction. Re-persisting a version is idempotent: the row in
``stix_packages`` keyed by ``version`` is reused and its derived content is
replaced deterministically.

It is driven by the ``stix_packages`` ingestion source
(:class:`~app.services.ingestion.runners.StixPackagesSourceRunner`).

Vector indexing hook (Req. 10.3)
--------------------------------
A ``Stix_Package_Version`` is a ``Pipeline_Input`` and must live in **both**
stores (Req. 10.1). The *semantic* half — indexing the version's campaigns into
the Vector_Store — is delegated to an **optional, injected**
:class:`StixVectorIndexer` invoked only **after** the relational commit succeeds.
The hook is additive and defensive: when no indexer is injected the behaviour is
exactly the relational-only one, and the hook never affects the ``persisted``
verdict of the committed write (Req. 10.6).

_Requirements: 1.1, 1.3, 1.4, 1.6, 2.1, 2.2, 2.3, 2.4, 4.6, 7.1, 9.2, 10.1, 10.3_
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.domain import (
    StixActor,
    StixActorCampaign,
    StixCampaign,
    StixCampaignSoftware,
    StixCampaignTechnique,
    StixCampaignVulnerability,
    StixPackage,
    StixTechnique,
    StixTypeCount,
    StixVulnerability,
    _utcnow,
)
from app.services.ai.campaign_platform import platforms_by_technique_id
from app.services.stix.bundle_store import BundleStore, get_bundle_store
from app.services.stix.stix_service import StixService

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Result DTO (design Component 1)
# ---------------------------------------------------------------------------


class StixPackagePersistedResult(BaseModel):
    """Outcome of persisting a STIX package (design Component 1).

    Returned by :meth:`StixPersistenceService.download_and_persist` and
    :meth:`StixPersistenceService.persist_bundle`. ``downloaded`` reports
    whether the bundle was (re)fetched/present and ``persisted`` whether the DB
    write committed successfully. ``counts_total`` is the sum of the per-type
    counts; ``campaigns_total`` and ``actors_total`` are the number of persisted
    campaigns and actors respectively.
    """

    version: str
    downloaded: bool
    persisted: bool
    counts_total: int
    campaigns_total: int
    actors_total: int


# ---------------------------------------------------------------------------
# Vector indexing hook (optional, injectable — task 16.1)
# ---------------------------------------------------------------------------


@runtime_checkable
class StixVectorIndexer(Protocol):
    """Indexes a persisted ``Stix_Package_Version`` into the Vector_Store.

    Structural contract satisfied by
    :class:`~app.services.stix.stix_vector_index_service.StixVectorIndexService`
    (its ``index_version_safe`` method). Kept as an injectable boundary so the
    persistence service can index the committed campaigns into pgvector without
    the relational-only tests needing a real embedder/pgvector: when no indexer
    is injected the hook is simply skipped (Req. 10.3).
    """

    def index_version_safe(self, version: str) -> Any:
        """Index the campaigns of ``version`` into the Vector_Store (best-effort)."""
        ...


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class StixPersistenceService:
    """Persist a STIX bundle (held in memory) transactionally and idempotently.

    The single point that writes the STIX tables. It reuses an injected
    :class:`StixService` for the download and the derivations (defaulting to a
    fresh instance when none is supplied) and writes through the provided
    SQLAlchemy ``Session``.
    """

    def __init__(
        self,
        session: Session,
        stix_service: StixService | None = None,
        *,
        vector_indexer: StixVectorIndexer | None = None,
        bundle_store: BundleStore | None = None,
    ) -> None:
        self._session = session
        # Where the original bundle bytes are kept; defaults to the configured
        # ``stix_bundle_dir`` when first needed.
        self._bundle_store = bundle_store
        self._stix_service = stix_service if stix_service is not None else StixService()
        # Optional Vector_Store indexer invoked after a successful commit so the
        # persisted version is also a Pipeline_Input in the vector store
        # (Req. 10.1, 10.3). Defaults to None so relational-only call sites and
        # tests never need a real embedder/pgvector.
        self._vector_indexer = vector_indexer

    def download_and_persist(self, version: str) -> StixPackagePersistedResult:
        """Download the bundle, keep its original bytes and persist it, idempotently.

        The single network egress is :meth:`StixService.fetch_bundle_raw` (which
        validates the version first). The original bytes are saved in the bundle
        store as ``<sha256>.json`` and ``source_url``, ``sha256`` and
        ``bundle_path`` are written on the ``stix_packages`` row. A failed
        download raises :class:`~app.services.stix.stix_service.StixDownloadError`
        before anything is written; a failed write rolls the session back.

        Args:
            version: The ATT&CK Enterprise version (e.g. ``"18.0"``).

        Returns:
            A :class:`StixPackagePersistedResult` with ``downloaded=True`` and
            ``persisted=True`` on success.
        """
        downloaded = self._stix_service.fetch_bundle_raw(version)
        # Keep the original bytes before touching the database, so the row never
        # points to a file that was not written (Req. 3.1, 3.2).
        store = self._bundle_store if self._bundle_store is not None else get_bundle_store()
        stored = store.save(downloaded.raw)
        provenance = {
            "source_url": downloaded.source_url,
            "sha256": stored.sha256,
            "bundle_path": str(stored.path),
        }
        return self._derive_and_write(version, downloaded.bundle, provenance=provenance)

    def rederive_from_stored_bundle(self, version: str) -> StixPackagePersistedResult:
        """Re-derive and persist an already-persisted version from its kept bundle.

        Never downloads. The bytes come from the bundle store by the row's
        ``sha256`` (falling back to ``bundle_path``). The write reuses the
        delete-and-insert path (single commit, idempotent) and leaves the
        provenance columns untouched. Vectors are not re-indexed: the campaigns
        are unchanged, only the derived software/vulnerability content is new.

        Raises:
            FileNotFoundError: the package row or its kept bundle is missing.
        """
        package = self._session.execute(
            select(StixPackage).where(StixPackage.version == version)
        ).scalar_one_or_none()
        if package is None:
            raise FileNotFoundError(f"STIX package v{version} is not persisted")
        raw: bytes | None = None
        if package.sha256:
            store = self._bundle_store if self._bundle_store is not None else get_bundle_store()
            try:
                raw = store.open(package.sha256)
            except (FileNotFoundError, ValueError):
                raw = None
        if raw is None and package.bundle_path:
            raw = Path(package.bundle_path).read_bytes()
        if raw is None:
            raise FileNotFoundError(f"no kept bundle for STIX package v{version}")
        bundle = json.loads(raw)
        if not isinstance(bundle, dict):
            raise ValueError(f"kept bundle for STIX package v{version} is not a JSON object")
        return self._derive_and_write(version, bundle, index_vectors=False)

    def persist_bundle(self, version: str, bundle: dict) -> StixPackagePersistedResult:
        """Persist an in-memory ``bundle`` for ``version`` (no network access).

        No original bytes are available here, so the provenance columns of an
        existing package row are left as they are.
        """
        return self._derive_and_write(version, bundle)

    # ------------------------------------------------------------------
    # Transactional derivation + write
    # ------------------------------------------------------------------

    def _derive_and_write(
        self,
        version: str,
        bundle: dict,
        *,
        provenance: dict[str, str] | None = None,
        index_vectors: bool = True,
    ) -> StixPackagePersistedResult:
        """Derive the structured content from ``bundle`` and write it.

        Derives the per-type counts, the campaigns, the techniques a campaign
        uses and the actor→campaign attributions, and persists ``stix_packages``
        + ``stix_type_counts`` + ``stix_campaigns`` + ``stix_campaign_techniques``
        + ``stix_actors`` + ``stix_actor_campaigns`` inside a single transaction,
        committing once (Req. 1.4).

        The write is idempotent per ``version`` (Req. 2.1-2.4): when a
        ``stix_packages`` row already exists for ``version`` it is reused (not
        duplicated), its ``downloaded_at`` is refreshed via :func:`_utcnow` and all
        derived child content for that package is cleared and re-inserted
        (delete-and-insert) within the same transaction.
        """
        # --- Derivation (pure, over the in-memory bundle) -------------------
        dashboard = self._stix_service.dashboard(version, bundle)
        campaigns = self._stix_service.list_campaigns(bundle)
        adversaries = self._stix_service.list_adversaries(bundle)

        # Techniques a campaign uses, keyed by the campaign stix_id, derived from
        # the "uses" relationships (campaign source_ref → attack-pattern target_ref).
        techniques_by_campaign = self._derive_campaign_techniques(bundle)
        # Rich per-campaign fields (external_id, aliases, first/last seen).
        details_by_campaign = self._derive_campaign_details(bundle)
        # `x_mitre_platforms` per ATT&CK id (lowercased), stored on each technique row.
        platforms_by_technique = self._derive_technique_platforms(bundle)
        # Full technique catalog (every attack-pattern, revoked/deprecated flagged).
        technique_catalog = self._derive_technique_catalog(bundle)
        # Software each campaign uses, and the package's vulnerabilities with
        # their campaign links.
        software_by_campaign = self._stix_service._derive_campaign_software(bundle)
        vulnerabilities, vulnerability_links = self._stix_service._derive_vulnerabilities(bundle)

        # --- Single transaction --------------------------------------------
        # Any failure after the bundle is available rolls the session back —
        # leaving the package unpersisted (Req. 9.2) — and re-raises for the
        # caller to map.
        try:
            result = self._write_derived_content(
                version,
                dashboard=dashboard,
                campaigns=campaigns,
                adversaries=adversaries,
                techniques_by_campaign=techniques_by_campaign,
                details_by_campaign=details_by_campaign,
                platforms_by_technique=platforms_by_technique,
                technique_catalog=technique_catalog,
                software_by_campaign=software_by_campaign,
                vulnerabilities=vulnerabilities,
                vulnerability_links=vulnerability_links,
                provenance=provenance,
            )
        except Exception:
            self._session.rollback()
            raise
        # Commit confirmed: index the just-committed campaigns into the
        # Vector_Store (best-effort, never affects ``persisted`` — Req. 10.6).
        if index_vectors:
            self._index_into_vector_store(version)
        return result

    def _index_into_vector_store(self, version: str) -> None:
        """Index the committed version into the Vector_Store (best-effort, Req. 10.3).

        No-op when no :class:`StixVectorIndexer` was injected. When one is present
        it is invoked via its degrade-safe ``index_version_safe``, so a
        Vector_Store outage never propagates to the already-committed write.
        """
        if self._vector_indexer is None:
            return
        self._vector_indexer.index_version_safe(version)

    def _write_derived_content(
        self,
        version: str,
        *,
        dashboard: Any,
        campaigns: Any,
        adversaries: Any,
        techniques_by_campaign: dict[str, list[dict[str, Any]]],
        details_by_campaign: dict[str, dict[str, Any]],
        platforms_by_technique: dict[str, list[str]],
        technique_catalog: list[dict[str, Any]],
        software_by_campaign: dict[str, list[dict[str, Any]]] | None = None,
        vulnerabilities: list[dict[str, Any]] | None = None,
        vulnerability_links: dict[str, list[str]] | None = None,
        provenance: dict[str, str] | None = None,
    ) -> StixPackagePersistedResult:
        """Write the derived content in a single transaction (rollback-wrapped).

        Called only by :meth:`_derive_and_write`, which wraps it so any failure
        during flush/insert/commit triggers a rollback (Req. 9.2). All writes for
        the package happen here and commit once (Req. 1.4).
        """
        # Reuse the existing row keyed by the UNIQUE ``version`` when present so
        # a re-persistence does not duplicate it (Req. 2.1); otherwise insert a
        # fresh one. ``downloaded_at`` is refreshed on every (re-)persistence
        # (Req. 2.4).
        package = self._session.execute(
            select(StixPackage).where(StixPackage.version == version)
        ).scalar_one_or_none()
        if package is None:
            package = StixPackage(
                version=version,
                name=f"Enterprise ATT&CK v{version}",
                downloaded_at=_utcnow(),
            )
            self._session.add(package)
        else:
            # Clear the previously derived child content for this package before
            # re-inserting it, so re-persisting the same version is deterministic
            # and leaves no duplicate rows (Req. 2.2).
            self._clear_package_content(package.id)
            package.name = f"Enterprise ATT&CK v{version}"
            package.downloaded_at = _utcnow()
        if provenance is not None:
            package.source_url = provenance["source_url"]
            package.sha256 = provenance["sha256"]
            package.bundle_path = provenance["bundle_path"]
        # Flush so the package id is assigned (fresh insert) and the deletes are
        # applied, all still inside the same open transaction. The package id is
        # then usable as the foreign key of the child rows.
        self._session.flush()

        counts_total = 0
        for type_count in dashboard.counts:
            counts_total += type_count.count
            self._session.add(
                StixTypeCount(
                    package_id=package.id,
                    stix_type=type_count.stix_type,
                    label=type_count.label,
                    count=type_count.count,
                    description=type_count.description,
                )
            )

        # Persist campaigns and keep a lookup from stix_id to the persisted row so
        # techniques and actor attributions can reference the right campaign id.
        campaign_row_by_stix_id: dict[str, StixCampaign] = {}
        for campaign in campaigns:
            detail = details_by_campaign.get(campaign.stix_id, {})
            # curated is True iff curated_slug is not null (Req. 4.6).
            campaign_row = StixCampaign(
                package_id=package.id,
                stix_id=campaign.stix_id,
                name=campaign.name,
                external_id=detail.get("external_id"),
                description=campaign.description,
                aliases=detail.get("aliases") or None,
                curated=campaign.curated_slug is not None,
                curated_slug=campaign.curated_slug,
                first_seen=detail.get("first_seen"),
                last_seen=detail.get("last_seen"),
            )
            self._session.add(campaign_row)
            campaign_row_by_stix_id.setdefault(campaign.stix_id, campaign_row)
        # Flush so campaign ids are assigned before wiring techniques/actors.
        self._session.flush()

        # Full technique catalog of the package (one row per ATT&CK id).
        for technique in technique_catalog:
            self._session.add(StixTechnique(package_id=package.id, **technique))

        # Techniques per campaign (unique per campaign_id + technique_id).
        for campaign_stix_id, techniques in techniques_by_campaign.items():
            campaign_row = campaign_row_by_stix_id.get(campaign_stix_id)
            if campaign_row is None:
                continue
            seen_technique_ids: set[str] = set()
            for technique in techniques:
                technique_id = technique.get("technique_id")
                if not isinstance(technique_id, str) or technique_id in seen_technique_ids:
                    continue
                seen_technique_ids.add(technique_id)
                self._session.add(
                    StixCampaignTechnique(
                        campaign_id=campaign_row.id,
                        technique_id=technique_id,
                        technique_name=technique.get("technique_name"),
                        tactic=technique.get("tactic"),
                        description=technique.get("description"),
                        platforms=platforms_by_technique.get(technique_id),
                    )
                )

        # Software each campaign uses (unique per campaign_id + stix_id).
        for campaign_stix_id, software_items in (software_by_campaign or {}).items():
            campaign_row = campaign_row_by_stix_id.get(campaign_stix_id)
            if campaign_row is None:
                continue
            seen_software_ids: set[str] = set()
            for software in software_items:
                software_stix_id = software.get("stix_id")
                if not isinstance(software_stix_id, str) or software_stix_id in seen_software_ids:
                    continue
                seen_software_ids.add(software_stix_id)
                self._session.add(
                    StixCampaignSoftware(
                        campaign_id=campaign_row.id,
                        stix_id=software_stix_id,
                        stix_type=software["stix_type"],
                        name=software["name"],
                        description=software.get("description"),
                    )
                )

        # Vulnerabilities of the package and their campaign links.
        vulnerability_row_by_stix_id: dict[str, StixVulnerability] = {}
        for vulnerability in vulnerabilities or []:
            vulnerability_stix_id = vulnerability["stix_id"]
            if vulnerability_stix_id in vulnerability_row_by_stix_id:
                continue
            vulnerability_row = StixVulnerability(
                package_id=package.id,
                stix_id=vulnerability_stix_id,
                name=vulnerability["name"],
                description=vulnerability.get("description"),
                cve_ids=list(vulnerability.get("cve_ids") or []),
            )
            self._session.add(vulnerability_row)
            vulnerability_row_by_stix_id[vulnerability_stix_id] = vulnerability_row
        # Flush so vulnerability ids are assigned before linking them.
        self._session.flush()
        for campaign_stix_id, linked_ids in (vulnerability_links or {}).items():
            campaign_row = campaign_row_by_stix_id.get(campaign_stix_id)
            if campaign_row is None:
                continue
            seen_vulnerability_ids: set[int] = set()
            for linked_id in linked_ids:
                vulnerability_row = vulnerability_row_by_stix_id.get(linked_id)
                if vulnerability_row is None or vulnerability_row.id in seen_vulnerability_ids:
                    continue
                seen_vulnerability_ids.add(vulnerability_row.id)
                self._session.add(
                    StixCampaignVulnerability(
                        campaign_id=campaign_row.id,
                        vulnerability_id=vulnerability_row.id,
                    )
                )

        # Actors (intrusion-sets) and the actor→campaign attributions. The
        # synthetic "no associated actor" group that list_adversaries appends for
        # unattributed campaigns is not a real intrusion-set, so it is skipped.
        actors_total = 0
        for adversary in adversaries:
            if adversary.stix_id == StixService.ADVERSARY_UNASSOCIATED_ID:
                continue
            actor_row = StixActor(
                package_id=package.id,
                stix_id=adversary.stix_id,
                name=adversary.name,
            )
            self._session.add(actor_row)
            self._session.flush()
            actors_total += 1

            seen_campaign_ids: set[int] = set()
            for campaign in adversary.campaigns:
                campaign_row = campaign_row_by_stix_id.get(campaign.stix_id)
                if campaign_row is None or campaign_row.id in seen_campaign_ids:
                    continue
                seen_campaign_ids.add(campaign_row.id)
                self._session.add(
                    StixActorCampaign(
                        actor_id=actor_row.id,
                        campaign_id=campaign_row.id,
                    )
                )

        # Single commit for the whole package (Req. 1.4).
        self._session.commit()

        return StixPackagePersistedResult(
            version=version,
            downloaded=True,
            persisted=True,
            counts_total=counts_total,
            campaigns_total=len(campaigns),
            actors_total=actors_total,
        )

    # ------------------------------------------------------------------
    # Idempotent delete-and-insert (clear a package's derived content)
    # ------------------------------------------------------------------

    def _clear_package_content(self, package_id: int) -> None:
        """Delete all derived child content of a package (delete-and-insert).

        Deletes in foreign-key order so no constraint is violated: the
        grandchildren (``stix_campaign_techniques`` referencing campaigns and
        ``stix_actor_campaigns`` referencing actors and campaigns) are removed
        first, then the children (``stix_type_counts``, ``stix_campaigns``,
        ``stix_actors``) of the package. The ``stix_packages`` row itself is kept
        and reused by the caller. Runs inside the caller's open transaction; the
        matching re-insert and the single commit happen in
        :meth:`_derive_and_write`.

        The grandchildren are located by the campaign/actor ids that belong to
        this package, queried from the session.
        """
        # Ids of this package's campaigns and actors, used to scope the
        # grandchildren deletions.
        campaign_ids = [
            row_id
            for (row_id,) in self._session.execute(
                select(StixCampaign.id).where(StixCampaign.package_id == package_id)
            ).all()
        ]
        actor_ids = [
            row_id
            for (row_id,) in self._session.execute(
                select(StixActor.id).where(StixActor.package_id == package_id)
            ).all()
        ]

        # Grandchildren first (they reference campaigns/actors).
        if campaign_ids:
            self._session.query(StixCampaignVulnerability).filter(
                StixCampaignVulnerability.campaign_id.in_(campaign_ids)
            ).delete(synchronize_session=False)
            self._session.query(StixCampaignSoftware).filter(
                StixCampaignSoftware.campaign_id.in_(campaign_ids)
            ).delete(synchronize_session=False)
            self._session.query(StixCampaignTechnique).filter(
                StixCampaignTechnique.campaign_id.in_(campaign_ids)
            ).delete(synchronize_session=False)
        if actor_ids or campaign_ids:
            self._session.query(StixActorCampaign).filter(
                StixActorCampaign.actor_id.in_(actor_ids)
            ).delete(synchronize_session=False)

        # Then the package's direct children.
        self._session.query(StixTypeCount).filter(StixTypeCount.package_id == package_id).delete(
            synchronize_session=False
        )
        self._session.query(StixTechnique).filter(StixTechnique.package_id == package_id).delete(
            synchronize_session=False
        )
        # Vulnerabilities after their campaign links (removed above).
        self._session.query(StixVulnerability).filter(
            StixVulnerability.package_id == package_id
        ).delete(synchronize_session=False)
        self._session.query(StixCampaign).filter(StixCampaign.package_id == package_id).delete(
            synchronize_session=False
        )
        self._session.query(StixActor).filter(StixActor.package_id == package_id).delete(
            synchronize_session=False
        )

    # ------------------------------------------------------------------
    # Bundle derivations (reusing the parse; following list_adversaries)
    # ------------------------------------------------------------------

    @staticmethod
    def _derive_campaign_techniques(
        bundle: dict[str, Any],
    ) -> dict[str, list[dict[str, Any]]]:
        """Map each campaign stix_id to the techniques it uses, from the bundle.

        Follows the ``list_adversaries`` pattern for walking relationships: it
        resolves the ``attack-pattern`` objects first, then walks the ``uses``
        relationships linking a campaign (``source_ref``) to an attack-pattern
        (``target_ref``). Each resolved technique carries ``technique_id`` (the
        ``external_id`` such as ``"T1059"``), ``technique_name`` (the object
        ``name``), ``tactic`` (the first ``kill_chain_phases`` ``phase_name``) and
        ``description``. Techniques without a usable ``external_id`` are skipped
        (they cannot key a ``stix_campaign_techniques`` row).
        """
        objects = bundle.get("objects")
        if not isinstance(objects, list):
            return {}

        # Resolve attack-pattern objects by their STIX id.
        attack_patterns_by_id: dict[str, dict[str, Any]] = {}
        for obj in objects:
            if not isinstance(obj, dict) or obj.get("type") != "attack-pattern":
                continue
            stix_id = obj.get("id")
            if not isinstance(stix_id, str):
                continue
            external_id = StixService._extract_external_id(obj)
            if external_id is None:
                continue

            raw_name = obj.get("name")
            technique_name = raw_name if isinstance(raw_name, str) and raw_name else None

            tactic: str | None = None
            phases = obj.get("kill_chain_phases")
            if isinstance(phases, list):
                for phase in phases:
                    if not isinstance(phase, dict):
                        continue
                    phase_name = phase.get("phase_name")
                    if isinstance(phase_name, str) and phase_name:
                        tactic = phase_name
                        break

            raw_description = obj.get("description")
            description = raw_description if isinstance(raw_description, str) else None

            attack_patterns_by_id[stix_id] = {
                "technique_id": external_id,
                "technique_name": technique_name,
                "tactic": tactic,
                "description": description,
            }

        # Walk the "uses" relationships: campaign (source_ref) → attack-pattern
        # (target_ref). Preserve order and avoid duplicate techniques per campaign.
        techniques_by_campaign: dict[str, list[dict[str, Any]]] = {}
        seen: dict[str, set[str]] = {}
        for obj in objects:
            if not isinstance(obj, dict) or obj.get("type") != "relationship":
                continue
            if obj.get("relationship_type") != "uses":
                continue
            source_ref = obj.get("source_ref")
            target_ref = obj.get("target_ref")
            if not isinstance(source_ref, str) or not isinstance(target_ref, str):
                continue
            if not source_ref.startswith("campaign--"):
                continue
            technique = attack_patterns_by_id.get(target_ref)
            if technique is None:
                continue

            seen_for_campaign = seen.setdefault(source_ref, set())
            technique_id = technique["technique_id"]
            if technique_id in seen_for_campaign:
                continue
            seen_for_campaign.add(technique_id)
            techniques_by_campaign.setdefault(source_ref, []).append(technique)

        return techniques_by_campaign

    @staticmethod
    def _derive_campaign_details(
        bundle: dict[str, Any],
    ) -> dict[str, dict[str, Any]]:
        """Map each campaign stix_id to its rich identity fields, from the bundle.

        Reads ``external_id`` (via ``external_references``), ``aliases``,
        ``first_seen`` and ``last_seen`` straight from each ``campaign`` object so
        the ``stix_campaigns`` rows are fully populated. These fields complement
        the ``stix_id`` / ``name`` / ``description`` / curated flag already carried
        by :meth:`StixService.list_campaigns`.
        """
        objects = bundle.get("objects")
        if not isinstance(objects, list):
            return {}

        details: dict[str, dict[str, Any]] = {}
        for obj in objects:
            if not isinstance(obj, dict) or obj.get("type") != "campaign":
                continue
            stix_id = obj.get("id")
            if not isinstance(stix_id, str):
                continue

            raw_aliases = obj.get("aliases")
            aliases = (
                [a for a in raw_aliases if isinstance(a, str) and a]
                if isinstance(raw_aliases, list)
                else []
            )
            raw_first_seen = obj.get("first_seen")
            raw_last_seen = obj.get("last_seen")

            details.setdefault(
                stix_id,
                {
                    "external_id": StixService._extract_external_id(obj),
                    "aliases": aliases,
                    "first_seen": raw_first_seen if isinstance(raw_first_seen, str) else None,
                    "last_seen": raw_last_seen if isinstance(raw_last_seen, str) else None,
                },
            )

        return details

    @staticmethod
    def _derive_technique_platforms(bundle: dict[str, Any]) -> dict[str, list[str]]:
        """Map each ATT&CK id to the lowercased, trimmed ``x_mitre_platforms``.

        Uses the non-revoked, non-deprecated attack-pattern when the bundle holds
        several objects with the same ATT&CK id. Ids without platform data are
        omitted (their column stays NULL).
        """
        objects = bundle.get("objects")
        if not isinstance(objects, list):
            return {}
        technique_ids = {
            attack_id
            for obj in objects
            if isinstance(obj, dict)
            and obj.get("type") == "attack-pattern"
            and (attack_id := StixService._extract_external_id(obj)) is not None
        }
        result: dict[str, list[str]] = {}
        for attack_id, platforms in platforms_by_technique_id(bundle, technique_ids).items():
            cleaned: list[str] = []
            for value in platforms:
                name = value.strip().lower()
                if name and name not in cleaned:
                    cleaned.append(name)
            if cleaned:
                result[attack_id] = cleaned
        return result

    def backfill_platforms(self, version: str, bundle: dict) -> int:
        """Fill ``platforms`` of the stored technique rows of ``version`` from ``bundle``.

        Updates rows in place (no delete, no re-insert) and commits once. Returns
        the number of technique rows that now hold platforms. Idempotent.
        """
        package = self._session.execute(
            select(StixPackage).where(StixPackage.version == version)
        ).scalar_one_or_none()
        if package is None:
            return 0
        platforms_map = self._derive_technique_platforms(bundle)
        rows = (
            self._session.execute(
                select(StixCampaignTechnique)
                .join(StixCampaign, StixCampaign.id == StixCampaignTechnique.campaign_id)
                .where(StixCampaign.package_id == package.id)
            )
            .scalars()
            .all()
        )
        updated = 0
        for row in rows:
            platforms = platforms_map.get(row.technique_id)
            if platforms is not None:
                row.platforms = platforms
                updated += 1
        self._session.commit()
        return updated

    @staticmethod
    def _derive_technique_catalog(bundle: dict[str, Any]) -> list[dict[str, Any]]:
        """Parse every `attack-pattern` of `bundle` into `stix_techniques` values.

        One entry per ATT&CK id. When several attack-patterns share an id, the
        non-revoked, non-deprecated one is kept (the first one otherwise), the same
        preference as `platforms_by_technique_id`. Platforms come from
        :meth:_derive_technique_platforms (None when absent).
        """
        objects = bundle.get("objects")
        if not isinstance(objects, list):
            return []
        platforms_map = StixPersistenceService._derive_technique_platforms(bundle)
        chosen: dict[str, tuple[bool, dict[str, Any]]] = {}
        for obj in objects:
            if not isinstance(obj, dict) or obj.get("type") != "attack-pattern":
                continue
            attack_id = StixService._extract_external_id(obj)
            if attack_id is None:
                continue
            revoked = bool(obj.get("revoked"))
            deprecated = bool(obj.get("x_mitre_deprecated"))
            active = not (revoked or deprecated)
            previous = chosen.get(attack_id)
            if previous is not None and not (active and not previous[0]):
                continue
            raw_name = obj.get("name")
            raw_description = obj.get("description")
            tactics: list[str] = []
            phases = obj.get("kill_chain_phases")
            if isinstance(phases, list):
                for phase in phases:
                    phase_name = phase.get("phase_name") if isinstance(phase, dict) else None
                    if isinstance(phase_name, str) and phase_name and phase_name not in tactics:
                        tactics.append(phase_name)
            chosen[attack_id] = (
                active,
                {
                    "technique_id": attack_id,
                    "name": raw_name if isinstance(raw_name, str) and raw_name else attack_id,
                    "description": raw_description if isinstance(raw_description, str) else None,
                    "tactics": tactics,
                    "platforms": platforms_map.get(attack_id),
                    "is_subtechnique": bool(obj.get("x_mitre_is_subtechnique")) or "." in attack_id,
                    "revoked": revoked,
                    "deprecated": deprecated,
                },
            )
        return [values for _, values in chosen.values()]

    def backfill_techniques(self, version: str, bundle: dict) -> int:
        """Insert or update the `stix_techniques` rows of an already persisted package.

        Touches no other child row and commits once. Returns the number of rows
        written (inserted or updated); 0 when the package does not exist. Idempotent.
        """
        package = self._session.execute(
            select(StixPackage).where(StixPackage.version == version)
        ).scalar_one_or_none()
        if package is None:
            return 0
        existing = {
            row.technique_id: row
            for row in self._session.execute(
                select(StixTechnique).where(StixTechnique.package_id == package.id)
            )
            .scalars()
            .all()
        }
        written = 0
        for values in self._derive_technique_catalog(bundle):
            row = existing.get(values["technique_id"])
            if row is None:
                self._session.add(StixTechnique(package_id=package.id, **values))
            else:
                for key, value in values.items():
                    setattr(row, key, value)
            written += 1
        self._session.commit()
        return written

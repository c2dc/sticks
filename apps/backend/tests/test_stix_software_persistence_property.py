"""Property test for STIX software/vulnerability persistence (spec task 2.3).

**Property 1: STIX persistence is idempotent and atomic**

Persisting the same package version twice leaves identical
``stix_campaign_software`` / ``stix_vulnerability`` / ``stix_campaign_vulnerability``
rows, and a persistence whose commit fails leaves the previously committed rows
untouched (rollback).

Runs the real :class:`StixPersistenceService` against a throwaway SQLite file.
No network.

**Validates: Requirements 1.1, 1.4, 1.5**
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.base import Base, import_models
from app.db.session import create_db_engine
from app.models.domain import (
    StixCampaign,
    StixCampaignSoftware,
    StixCampaignVulnerability,
    StixVulnerability,
)
from app.services.stix.stix_persistence_service import StixPersistenceService

_NAMES = st.lists(st.from_regex(r"[A-Za-z][A-Za-z0-9]{0,8}", fullmatch=True), min_size=1, max_size=3)
_CVE_NUMBERS = st.lists(st.integers(min_value=1000, max_value=9999), min_size=1, max_size=3)


def _sid(kind: str, index: int) -> str:
    return f"{kind}--00000000-0000-4000-8000-{index:012d}"


def _bundle(software_names: list[str], cve_numbers: list[int]) -> dict[str, Any]:
    campaign = _sid("campaign", 1)
    objects: list[dict[str, Any]] = [{"type": "campaign", "id": campaign, "name": "C1"}]
    for index, name in enumerate(software_names):
        software = _sid("tool", index)
        objects.append({"type": "tool", "id": software, "name": name})
        objects.append(
            {
                "type": "relationship",
                "id": _sid("relationship", index),
                "relationship_type": "uses",
                "source_ref": campaign,
                "target_ref": software,
            }
        )
    for index, number in enumerate(cve_numbers):
        vulnerability = _sid("vulnerability", index)
        objects.append(
            {
                "type": "vulnerability",
                "id": vulnerability,
                "name": f"CVE-2024-{number}",
                "external_references": [
                    {"source_name": "cve", "external_id": f"CVE-2024-{number}"}
                ],
            }
        )
        objects.append(
            {
                "type": "relationship",
                "id": _sid("relationship", 100 + index),
                "relationship_type": "related-to",
                "source_ref": campaign,
                "target_ref": vulnerability,
            }
        )
    return {"type": "bundle", "id": "bundle--00000000-0000-4000-8000-000000000001", "objects": objects}


def _snapshot(session: Session) -> tuple[list[tuple], list[tuple], list[tuple]]:
    software = sorted(
        session.execute(
            select(StixCampaign.stix_id, StixCampaignSoftware.stix_id, StixCampaignSoftware.name)
            .join(StixCampaign, StixCampaign.id == StixCampaignSoftware.campaign_id)
        ).all()
    )
    vulnerabilities = sorted(
        (r.stix_id, r.name, tuple(r.cve_ids or []))
        for r in session.execute(select(StixVulnerability)).scalars()
    )
    links = sorted(
        session.execute(
            select(StixCampaign.stix_id, StixVulnerability.stix_id)
            .select_from(StixCampaignVulnerability)
            .join(StixCampaign, StixCampaign.id == StixCampaignVulnerability.campaign_id)
            .join(StixVulnerability, StixVulnerability.id == StixCampaignVulnerability.vulnerability_id)
        ).all()
    )
    return [tuple(r) for r in software], vulnerabilities, [tuple(r) for r in links]


@settings(
    max_examples=10,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@given(names=_NAMES, cves=_CVE_NUMBERS, other_names=_NAMES)
def test_stix_persistence_is_idempotent_and_atomic(
    names: list[str], cves: list[int], other_names: list[str]
) -> None:
    """Property 1: repeat persist is a no-op on rows; a failed commit rolls back."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="stix_persist_"))
    engine = create_db_engine(Settings(database_url=f"sqlite:///{(tmp_dir / 'stix.db').as_posix()}"))
    try:
        import_models()
        Base.metadata.create_all(bind=engine)
        factory: sessionmaker[Session] = sessionmaker(
            bind=engine, autoflush=False, expire_on_commit=False, future=True
        )
        bundle = _bundle(names, cves)

        with factory() as session:
            StixPersistenceService(session).persist_bundle("18.0", bundle)
            first = _snapshot(session)
        assert len(first[0]) == len(names)
        assert len(first[1]) == len(cves)
        assert len(first[2]) == len(cves)

        with factory() as session:
            StixPersistenceService(session).persist_bundle("18.0", bundle)
            assert _snapshot(session) == first

        # Atomicity: a different bundle whose commit fails must leave `first` intact.
        with factory() as session:
            def _failing_commit() -> None:
                raise RuntimeError("commit failed")

            session.commit = _failing_commit  # type: ignore[method-assign]
            with pytest.raises(RuntimeError):
                StixPersistenceService(session).persist_bundle(
                    "18.0", _bundle(other_names + ["zzz-extra"], [1])
                )
        with factory() as session:
            assert _snapshot(session) == first
    finally:
        engine.dispose()
        shutil.rmtree(tmp_dir, ignore_errors=True)

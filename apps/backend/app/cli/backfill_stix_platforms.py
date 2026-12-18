"""Backfill platforms and the full technique catalog of stored STIX versions.

Usage::

    uv run python -m app.cli.backfill_stix_platforms --version 20.1 --version 19.1
    uv run python -m app.cli.backfill_stix_platforms --all

For each version the stored bundle is used when the package row has a ``sha256`` and
``bundle_path`` that the bundle store verifies. Otherwise the public MITRE bundle is
downloaded once, saved in the bundle store and ``source_url``, ``sha256`` and
``bundle_path`` are written on the existing ``stix_packages`` row.

The campaign technique ``platforms`` and the ``stix_techniques`` rows are then filled
in place. The package is not persisted again, so every child row id stays the same.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.session import get_sessionmaker
from app.models.domain import StixPackage, StixTechnique
from app.services.stix.bundle_store import get_bundle_store
from app.services.stix.stix_persistence_service import StixPersistenceService
from app.services.stix.stix_service import StixService


def _load_bundle(session: Session, package: StixPackage) -> tuple[dict, str, str]:
    """Return ``(bundle, sha256, origin)``; download only when no verified copy exists."""
    store = get_bundle_store()
    if package.sha256 and package.bundle_path and store.verify(package.sha256) == "ok":
        return json.loads(store.open(package.sha256)), package.sha256, "stored"
    downloaded = StixService().fetch_bundle_raw(package.version)
    stored = store.save(downloaded.raw)
    package.source_url = downloaded.source_url
    package.sha256 = stored.sha256
    package.bundle_path = str(stored.path)
    session.commit()
    return downloaded.bundle, stored.sha256, "downloaded"


def _backfill_version(session: Session, version: str) -> bool:
    package = session.execute(
        select(StixPackage).where(StixPackage.version == version)
    ).scalar_one_or_none()
    if package is None:
        print(f"v{version}: STIX package is not stored; skipped.")
        return False
    try:
        bundle, sha256, origin = _load_bundle(session, package)
    except Exception as exc:  # noqa: BLE001 - report the failure and continue with the others
        session.rollback()
        print(f"v{version}: FAILED to obtain the bundle: {exc}")
        return False

    service = StixPersistenceService(session)
    with_platforms = service.backfill_platforms(version, bundle)
    written = service.backfill_techniques(version, bundle)
    active = session.execute(
        select(func.count())
        .select_from(StixTechnique)
        .where(
            StixTechnique.package_id == package.id,
            StixTechnique.revoked.is_(False),
            StixTechnique.deprecated.is_(False),
        )
    ).scalar_one()
    print(f"v{version} ({origin})")
    print(f"  campaign technique rows with platforms: {with_platforms}")
    print(f"  stix_techniques rows written: {written}")
    print(f"  active (not revoked, not deprecated): {active}")
    print(f"  sha256: {sha256}")
    return True


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli.backfill_stix_platforms",
        description="Backfill technique platforms and the technique catalog of stored versions.",
    )
    parser.add_argument(
        "--version",
        action="append",
        default=[],
        help="ATT&CK Enterprise version, e.g. 20.1. Can be repeated.",
    )
    parser.add_argument("--all", action="store_true", help="Every persisted version.")
    args = parser.parse_args(argv)
    if not args.version and not args.all:
        parser.error("pass at least one --version or --all")

    with get_sessionmaker()() as session:
        versions: list[str] = list(dict.fromkeys(args.version))
        if args.all:
            stored = session.execute(select(StixPackage.version)).scalars().all()
            versions = list(dict.fromkeys([*versions, *stored]))
        results = [_backfill_version(session, version) for version in versions]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())

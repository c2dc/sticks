"""Classify the latest STIX package and derive the container emulability of its campaigns.

Usage::

    uv run python -m app.cli.derive_emulability

Classifies every active technique of the latest STIX package
(:func:`classify_package`, stored per package), then derives every campaign of that
package with :class:`ContainerEmulabilityService`. The verdicts are cached in
``technique_emulability``, so the derivation is cheap. Commits once and prints a
summary. Re-running is safe.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from collections.abc import Sequence

from sqlalchemy import select


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli.derive_emulability",
        description="Classify the latest package and derive container_emulability per campaign.",
    )
    parser.parse_args(argv)

    from app.db.session import SessionLocal
    from app.models.domain import StixCampaign, StixPackage
    from app.services.container_emulability_service import ContainerEmulabilityService
    from app.services.technique_emulability_classifier import classify_package

    with SessionLocal() as session:
        package = session.execute(
            select(StixPackage)
            .order_by(StixPackage.downloaded_at.desc(), StixPackage.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if package is None:
            print("No STIX package in the database.")
            return 1

        classified = classify_package(session, package.id)
        kinds = Counter(v.kind.value for v in classified.values())
        campaigns = (
            session.execute(select(StixCampaign).where(StixCampaign.package_id == package.id))
            .scalars()
            .all()
        )
        service = ContainerEmulabilityService(session)
        verdicts: Counter[str] = Counter()
        for campaign in campaigns:
            result = service.derive(campaign.curated_slug or campaign.stix_id)
            verdicts["emulable" if result.container_emulable else "not_emulable"] += 1
        session.commit()

    print(f"Package v{package.version}: {len(campaigns)} campaigns")
    print(f"Techniques classified: {len(classified)} {dict(sorted(kinds.items()))}")
    print(f"Campaigns derived: {dict(sorted(verdicts.items()))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

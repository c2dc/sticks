"""Fill the exposed ports of the ``image_catalog`` rows (requirement 7).

Usage::

    uv run python -m app.cli.enrich_image_ports [--curated-only] [--max N] [--report]

Without options the curated port map is applied and the registry backfill runs with the
budget ``STICKS_IMAGE_PORT_ENRICHMENT_MAX_PER_RUN`` (``--max N`` replaces it for this run).
``--curated-only`` skips the registry backfill. ``--report`` makes no network request and no
write: it prints the row counts per enrichment state and per ports source.

The summary is printed as JSON. Exit code 0 also when the run was rate limited or the registry
was unreachable (the reason is in the summary). Exit code 1 only when the database is unreachable.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict


def _non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return number


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli.enrich_image_ports",
        description="Fill the exposed ports of the image catalog rows.",
    )
    parser.add_argument(
        "--curated-only",
        action="store_true",
        help="apply the curated port map only, skip the registry backfill",
    )
    parser.add_argument(
        "--max",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="registry rows to process in this run (default: the configured budget)",
    )
    parser.add_argument(
        "--report",
        action="store_true",
        help="print the row counts per enrichment state and ports source; no network, no write",
    )
    args = parser.parse_args(argv)

    from sqlalchemy.exc import OperationalError

    try:
        if args.report:
            output = _report()
        else:
            output = _run(curated_only=args.curated_only, max_rows=args.max)
    except OperationalError as exc:
        print(f"database unreachable: {exc.__class__.__name__}", file=sys.stderr)
        return 1

    print(json.dumps(output, indent=2, default=str))
    return 0


def _report() -> dict[str, object]:
    """Count the catalog rows per enrichment state and ports source (read only)."""
    from sqlalchemy import func, select

    from app.db.session import SessionLocal
    from app.models.domain import ImageCatalog

    with SessionLocal() as session:
        rows = session.execute(
            select(
                ImageCatalog.enrichment_state,
                ImageCatalog.ports_source,
                func.count(),
            ).group_by(ImageCatalog.enrichment_state, ImageCatalog.ports_source)
        ).all()

    by_state: dict[str, int] = {}
    by_source: dict[str, int] = {}
    groups = []
    for state, source, count in rows:
        state_key = str(state)
        source_key = "none" if source is None else str(source)
        by_state[state_key] = by_state.get(state_key, 0) + count
        by_source[source_key] = by_source.get(source_key, 0) + count
        groups.append({"enrichment_state": state_key, "ports_source": source_key, "count": count})
    return {
        "total": sum(by_state.values()),
        "by_enrichment_state": by_state,
        "by_ports_source": by_source,
        "groups": groups,
    }


def _run(*, curated_only: bool, max_rows: int | None) -> dict[str, object]:
    """Apply the curated map and, unless skipped, run the registry backfill."""
    from app.core.config import get_settings
    from app.db.session import SessionLocal
    from app.services.docker_registry_client import DockerRegistryClient
    from app.services.image_port_enrichment_service import EnrichmentSummary, PortEnricher

    settings = get_settings()
    budget = settings.image_port_enrichment_max_per_run if max_rows is None else max_rows

    with SessionLocal() as session:
        source = None
        if not curated_only:
            source = DockerRegistryClient(
                username=settings.docker_hub_username,
                token=settings.docker_hub_token,
                timeout=float(settings.image_port_enrichment_timeout_seconds),
            )
        enricher = PortEnricher(session, source=source, checkpoint=session.commit)
        curated_written = enricher.apply_curated()
        session.commit()

        if curated_only:
            summary = EnrichmentSummary(
                curated_written=curated_written, still_pending=enricher.pending_count()
            )
        else:
            summary = enricher.enrich_from_registry(max_rows=budget)
            session.commit()

    result: dict[str, object] = asdict(summary)
    result["curated_only"] = curated_only
    result["max_rows"] = None if curated_only else budget
    if summary.rate_limited:
        result["reason"] = "registry_rate_limited"
    elif summary.registry_unreachable:
        result["reason"] = "registry_unreachable"
    return result


if __name__ == "__main__":
    sys.exit(main())

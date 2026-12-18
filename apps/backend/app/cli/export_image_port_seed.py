"""Export the enriched ``image_catalog`` rows as a versioned JSON seed.

Usage::

    uv run python -m app.cli.export_image_port_seed [--output PATH]

Read only and offline: it selects every row whose ``enrichment_state`` is ``done`` or
``unavailable`` (never ``pending``) and writes ``ops/database/seeds/image_catalog_ports.json``
(or ``--output``) as a JSON array sorted by ``image`` then ``target_os``. An ``unavailable`` row
keeps ``ports: null`` so "checked, found nothing" differs from "never checked".

Exit code 0 on success, 1 when the database is unreachable.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path


def main(argv: Sequence[str] | None = None) -> int:
    from app.services.image_port_enrichment_service import IMAGE_PORT_SEED_PATH

    parser = argparse.ArgumentParser(
        prog="python -m app.cli.export_image_port_seed",
        description="Export the enriched image catalog ports as a JSON seed.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=IMAGE_PORT_SEED_PATH,
        help="seed file to write (default: ops/database/seeds/image_catalog_ports.json)",
    )
    args = parser.parse_args(argv)

    from sqlalchemy.exc import OperationalError

    try:
        entries = _collect()
    except OperationalError as exc:
        print(f"database unreachable: {exc.__class__.__name__}", file=sys.stderr)
        return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(entries, indent=1, ensure_ascii=False) + "\n"
    args.output.write_text(text, encoding="utf-8", newline="\n")
    print(
        json.dumps(
            {"output": str(args.output), "rows": len(entries), "bytes": len(text.encode("utf-8"))}
        )
    )
    return 0


def _collect() -> list[dict[str, object]]:
    """Read the done and unavailable rows, sorted by image then target OS."""
    from sqlalchemy import select

    from app.db.session import SessionLocal
    from app.models.domain import ImageCatalog

    with SessionLocal() as session:
        rows = session.scalars(
            select(ImageCatalog)
            .where(ImageCatalog.enrichment_state.in_(("done", "unavailable")))
        ).all()
        # Sort in Python so the order does not depend on the database collation.
        rows = sorted(rows, key=lambda r: (r.image, r.target_os))
        return [
            {
                "image": row.image,
                "target_os": row.target_os,
                "ports": None if row.ports is None else list(row.ports),
                "ports_source": row.ports_source,
                "ports_checked_at": (
                    row.ports_checked_at.isoformat() if row.ports_checked_at else None
                ),
                "enrichment_state": row.enrichment_state,
                # The seed file keeps the historical ``services`` key (data format).
                "services": (
                    list(row.port_services) if isinstance(row.port_services, list) else None
                ),
            }
            for row in rows
        ]


if __name__ == "__main__":
    sys.exit(main())

"""Prune old tracked target images (requirement 15).

Usage::

    uv run python -m app.cli.prune_images [--dry-run]

Applies the keep policy from the settings (``STICKS_TARGET_IMAGE_KEEP_LAST`` and
``STICKS_TARGET_IMAGE_KEEP_DAYS``) and prints the report. With ``--dry-run`` nothing is removed.
Exit code 1 when an image failed to be removed.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli.prune_images",
        description="Remove tracked target images outside the keep policy.",
    )
    parser.add_argument("--dry-run", action="store_true", help="report only, remove nothing")
    args = parser.parse_args(argv)

    from dataclasses import asdict

    from app.core.config import get_settings
    from app.services.environment.image_pruner import ImagePruner, PrunePolicy

    policy = PrunePolicy.from_settings(get_settings())
    report = ImagePruner().run(policy, dry_run=args.dry_run)
    print(json.dumps(asdict(report), indent=2, default=str))
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())

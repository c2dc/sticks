"""Export the Log_Bundle from the command line.

Usage::

    uv run python -m app.cli.export_logs [--run-id N ...] [--include-stix]

Without ``--run-id`` every Run is exported. The zip is written to the OS temp directory
(``<temp>/sticks/exports``) and its path is printed. The database is read in read-only mode.

_Requirements: 12.1, 12.5, 12.8_
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from app.services.export.log_exporter import LogExporter, read_only_session


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli.export_logs",
        description="Build the Sticks Log_Bundle zip in the OS temp directory.",
    )
    parser.add_argument(
        "--run-id",
        dest="run_ids",
        type=int,
        action="append",
        help="Run id to export; repeat the option for several Runs (default: all Runs).",
    )
    parser.add_argument(
        "--include-stix",
        action="store_true",
        help="Include the original STIX bundle files.",
    )
    args = parser.parse_args(argv)

    with read_only_session() as session:
        zip_path = LogExporter(session).build(args.run_ids, include_stix=args.include_stix)
    print(zip_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())

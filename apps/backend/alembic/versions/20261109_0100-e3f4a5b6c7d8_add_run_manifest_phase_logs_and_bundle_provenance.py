"""Add run manifest, termination cause, phase logs and bundle provenance.

Additive, reversible migration:

* ``agent_runs``: nullable JSON ``termination_cause`` and ``manifest``.
* ``stix_packages``: nullable ``source_url``, ``sha256`` (64 chars) and
  ``bundle_path``.
* ``phase_logs``: new table with one row per phase attempt of a run, unique on
  ``(run_id, phase, attempt)``.

Existing rows need no backfill. The downgrade drops only what is added here.

Revision ID: e3f4a5b6c7d8
Revises: d2e3f4a5b6c7
Create Date: 2026-11-09 01:00:00.000000+00:00

"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e3f4a5b6c7d8"
down_revision: Union[str, None] = "d2e3f4a5b6c7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the new nullable columns and create ``phase_logs``."""
    with op.batch_alter_table("agent_runs") as batch:
        batch.add_column(sa.Column("termination_cause", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("manifest", sa.JSON(), nullable=True))
    with op.batch_alter_table("stix_packages") as batch:
        batch.add_column(sa.Column("source_url", sa.String(), nullable=True))
        batch.add_column(sa.Column("sha256", sa.String(64), nullable=True))
        batch.add_column(sa.Column("bundle_path", sa.String(), nullable=True))
    op.create_table(
        "phase_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("agent_runs.id"), nullable=False),
        sa.Column("phase", sa.String(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.Column("input_ref", sa.JSON(), nullable=False),
        sa.Column("entries", sa.JSON(), nullable=False),
        sa.Column("output", sa.JSON(), nullable=True),
        sa.Column("errors", sa.JSON(), nullable=False),
        sa.UniqueConstraint("run_id", "phase", "attempt", name="uq_phase_logs_run_phase_attempt"),
    )


def downgrade() -> None:
    """Drop ``phase_logs`` and the added columns."""
    op.drop_table("phase_logs")
    with op.batch_alter_table("stix_packages") as batch:
        batch.drop_column("bundle_path")
        batch.drop_column("sha256")
        batch.drop_column("source_url")
    with op.batch_alter_table("agent_runs") as batch:
        batch.drop_column("manifest")
        batch.drop_column("termination_cause")

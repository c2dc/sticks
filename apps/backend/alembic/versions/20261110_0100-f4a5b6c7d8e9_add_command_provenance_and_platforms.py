"""Add command provenance, technique platforms and emulability reason.

Additive, reversible migration:

* ``technique_commands``: nullable ``created_by_run_id`` (FK ``agent_runs.id``,
  ON DELETE SET NULL) and ``model``.
* ``stix_campaign_techniques``: nullable JSON ``platforms``.
* ``technique_emulability``: nullable ``reason_code`` and ``classified_at``.

Existing rows need no backfill. The downgrade drops only what is added here.

Revision ID: f4a5b6c7d8e9
Revises: e3f4a5b6c7d8
Create Date: 2026-11-10 01:00:00.000000+00:00

"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f4a5b6c7d8e9"
down_revision: Union[str, None] = "e3f4a5b6c7d8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_FK_NAME = "fk_technique_commands_created_by_run_id_agent_runs"


def upgrade() -> None:
    """Add the new nullable columns."""
    with op.batch_alter_table("technique_commands") as batch:
        batch.add_column(sa.Column("created_by_run_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("model", sa.String(), nullable=True))
        batch.create_foreign_key(
            _FK_NAME,
            "agent_runs",
            ["created_by_run_id"],
            ["id"],
            ondelete="SET NULL",
        )
    with op.batch_alter_table("stix_campaign_techniques") as batch:
        batch.add_column(sa.Column("platforms", sa.JSON(), nullable=True))
    with op.batch_alter_table("technique_emulability") as batch:
        batch.add_column(sa.Column("reason_code", sa.String(), nullable=True))
        batch.add_column(sa.Column("classified_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    """Drop the added columns."""
    with op.batch_alter_table("technique_emulability") as batch:
        batch.drop_column("classified_at")
        batch.drop_column("reason_code")
    with op.batch_alter_table("stix_campaign_techniques") as batch:
        batch.drop_column("platforms")
    with op.batch_alter_table("technique_commands") as batch:
        batch.drop_constraint(_FK_NAME, type_="foreignkey")
        batch.drop_column("model")
        batch.drop_column("created_by_run_id")

"""Create the preparation_procedure_mapping table.

Additive, reversible migration (campaign-intel-and-service-identity task 13.3):

* ``preparation_procedure_mapping`` - cached per-distribution preparation
  procedure, UNIQUE (software_identity, distribution, version)

Revision ID: b2c3d4e5f6a8
Revises: a1b2c3d4e5f7
Create Date: 2026-11-13 05:00:00.000000+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b2c3d4e5f6a8"
down_revision: Union[str, None] = "a1b2c3d4e5f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "preparation_procedure_mapping",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("software_identity", sa.String(), nullable=False),
        sa.Column("distribution", sa.String(), nullable=False),
        sa.Column("version", sa.String(), nullable=True),
        sa.Column("procedure", sa.JSON(), nullable=False),
        sa.Column("source", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "software_identity",
            "distribution",
            "version",
            name="uq_preparation_procedure_mapping_identity_distribution_version",
        ),
    )


def downgrade() -> None:
    op.drop_table("preparation_procedure_mapping")

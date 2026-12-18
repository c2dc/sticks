"""Create the package_name_mapping table.

Additive, reversible migration (campaign-intel-and-service-identity task 12.1):

* ``package_name_mapping`` - cached per-distribution package name,
  UNIQUE (software_identity, distribution, version)

Revision ID: a1b2c3d4e5f7
Revises: f0a1b2c3d4e5
Create Date: 2026-11-13 04:00:00.000000+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a1b2c3d4e5f7"
down_revision: Union[str, None] = "f0a1b2c3d4e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "package_name_mapping",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("software_identity", sa.String(), nullable=False),
        sa.Column("distribution", sa.String(), nullable=False),
        sa.Column("package_name", sa.String(), nullable=False),
        sa.Column("version", sa.String(), nullable=True),
        sa.Column("source", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "software_identity",
            "distribution",
            "version",
            name="uq_package_name_mapping_identity_distribution_version",
        ),
    )


def downgrade() -> None:
    op.drop_table("package_name_mapping")

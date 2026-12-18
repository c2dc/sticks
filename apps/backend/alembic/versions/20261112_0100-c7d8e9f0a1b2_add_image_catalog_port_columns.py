"""Add the port enrichment columns to ``image_catalog``.

Additive, reversible migration (image-catalog-port-enrichment task 1.1):

* ``ports``: JSON, nullable (``NULL`` = unknown, ``[]`` = known none);
* ``ports_source``: String, nullable (``curated`` | ``inspection`` | ``registry``);
* ``ports_checked_at``: DateTime, nullable;
* ``enrichment_state``: String, not null, ``server_default='pending'``, with a
  check constraint on ``pending`` | ``done`` | ``unavailable``.

Existing rows keep every other column unchanged and become ``pending`` with
``ports`` ``NULL``. The downgrade drops the constraint and the four columns.

Revision ID: c7d8e9f0a1b2
Revises: b6c7d8e9f0a1
Create Date: 2026-11-12 01:00:00.000000+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c7d8e9f0a1b2"
down_revision: Union[str, None] = "b6c7d8e9f0a1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CONSTRAINT = "ck_image_catalog_enrichment_state"


def upgrade() -> None:
    with op.batch_alter_table("image_catalog") as batch:
        batch.add_column(sa.Column("ports", sa.JSON(none_as_null=True), nullable=True))
        batch.add_column(sa.Column("ports_source", sa.String(), nullable=True))
        batch.add_column(sa.Column("ports_checked_at", sa.DateTime(), nullable=True))
        batch.add_column(
            sa.Column(
                "enrichment_state",
                sa.String(),
                nullable=False,
                server_default="pending",
            )
        )
        batch.create_check_constraint(
            _CONSTRAINT,
            "enrichment_state IN ('pending', 'done', 'unavailable')",
        )


def downgrade() -> None:
    with op.batch_alter_table("image_catalog") as batch:
        batch.drop_constraint(_CONSTRAINT, type_="check")
        batch.drop_column("enrichment_state")
        batch.drop_column("ports_checked_at")
        batch.drop_column("ports_source")
        batch.drop_column("ports")

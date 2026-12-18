"""Rename ``image_catalog.services`` to ``port_services`` and add ``software_identity``.

Additive, reversible migration (campaign-intel-and-service-identity task 1.3):

* ``services`` -> ``port_services``: pure rename, data preserved (meaning unchanged:
  port-derived protocol categories);
* ``software_identity``: JSON, nullable (list of ``{name, version|null}``).

The downgrade drops ``software_identity`` and renames ``port_services`` back.

Revision ID: f0a1b2c3d4e5
Revises: e9f0a1b2c3d4
Create Date: 2026-11-13 03:00:00.000000+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f0a1b2c3d4e5"
down_revision: Union[str, None] = "e9f0a1b2c3d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("image_catalog") as batch:
        batch.alter_column("services", new_column_name="port_services")
        batch.add_column(sa.Column("software_identity", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("image_catalog") as batch:
        batch.drop_column("software_identity")
        batch.alter_column("port_services", new_column_name="services")

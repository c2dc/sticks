"""Add stix_techniques and make technique_emulability per package.

Additive, reversible migration (pipeline-v2 task 17.1):

* creates ``stix_techniques`` (the full ATT&CK catalog of each STIX package);
* drops and recreates ``technique_emulability`` with a surrogate id, a
  ``package_id`` FK and UNIQUE (package_id, technique_id), because the verdict
  depends on the platforms of the technique in that version.

The old table is expected to be empty. The upgrade aborts if it is not.
The downgrade restores the previous shape (``technique_id`` primary key,
``emulability``, ``reason_code``, ``classified_at``) and drops ``stix_techniques``.

Revision ID: a5b6c7d8e9f0
Revises: f4a5b6c7d8e9
Create Date: 2026-11-10 02:00:00.000000+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a5b6c7d8e9f0"
down_revision: Union[str, None] = "f4a5b6c7d8e9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_EMULABILITY_CHECK = "emulability IN ('container', 'dispensable', 'not_container')"
_CHECK_NAME = "ck_technique_emulability_kind"


def _emulability_columns_head() -> list[sa.Column]:
    return [
        sa.Column("emulability", sa.String(), nullable=False),
        sa.Column("reason_code", sa.String(), nullable=True),
        sa.Column("classified_at", sa.DateTime(), nullable=True),
    ]


def upgrade() -> None:
    bind = op.get_bind()
    count = bind.execute(sa.text("SELECT COUNT(*) FROM technique_emulability")).scalar_one()
    if count:
        raise RuntimeError(
            f"technique_emulability has {count} rows; expected it to be empty. "
            "Aborting: the table is recreated without data migration."
        )

    op.create_table(
        "stix_techniques",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("package_id", sa.Integer(), nullable=False),
        sa.Column("technique_id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("tactics", sa.JSON(), nullable=False),
        sa.Column("platforms", sa.JSON(), nullable=True),
        sa.Column("is_subtechnique", sa.Boolean(), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("deprecated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.ForeignKeyConstraint(["package_id"], ["stix_packages.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "package_id", "technique_id", name="uq_stix_techniques_package_technique"
        ),
    )
    op.create_index("ix_stix_techniques_package_id", "stix_techniques", ["package_id"])

    op.drop_table("technique_emulability")
    op.create_table(
        "technique_emulability",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("package_id", sa.Integer(), nullable=False),
        sa.Column("technique_id", sa.String(), nullable=False),
        *_emulability_columns_head(),
        sa.ForeignKeyConstraint(["package_id"], ["stix_packages.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "package_id", "technique_id", name="uq_technique_emulability_package_technique"
        ),
        sa.CheckConstraint(_EMULABILITY_CHECK, name=_CHECK_NAME),
    )


def downgrade() -> None:
    op.drop_table("technique_emulability")
    op.create_table(
        "technique_emulability",
        sa.Column("technique_id", sa.String(), nullable=False),
        *_emulability_columns_head(),
        sa.PrimaryKeyConstraint("technique_id"),
        sa.CheckConstraint(_EMULABILITY_CHECK, name=_CHECK_NAME),
    )
    op.drop_index("ix_stix_techniques_package_id", table_name="stix_techniques")
    op.drop_table("stix_techniques")

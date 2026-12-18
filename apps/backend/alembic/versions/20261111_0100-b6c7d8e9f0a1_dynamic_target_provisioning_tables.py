"""Add the dynamic target provisioning tables.

Additive, reversible migration (dynamic-target-provisioning task 1.1):

* ``run_targets``: one dynamic target per Run and role;
* ``target_network_leases``: subnet leased per Run and planned network;
* ``target_ip_leases``: address leased per Run, role and network;
* ``image_facts``: cached image introspection by digest;
* ``image_usage``: image usage bookkeeping for the prune policy.

Partial unique indexes carry both ``postgresql_where`` and ``sqlite_where``.
No existing table or row is touched. The downgrade drops the five tables.

Revision ID: b6c7d8e9f0a1
Revises: a5b6c7d8e9f0
Create Date: 2026-11-11 01:00:00.000000+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b6c7d8e9f0a1"
down_revision: Union[str, None] = "a5b6c7d8e9f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_LIVE = "state IN ('active', 'quarantined')"
_ACTIVE = "state = 'active'"


def _partial_unique(name: str, table: str, columns: list[str], where: str) -> None:
    op.create_index(
        name,
        table,
        columns,
        unique=True,
        sqlite_where=sa.text(where),
        postgresql_where=sa.text(where),
    )


def upgrade() -> None:
    op.create_table(
        "run_targets",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("campaign_id", sa.String(), nullable=False),
        sa.Column("role_key", sa.String(), nullable=False),
        sa.Column("container_name", sa.String(), nullable=False),
        sa.Column("container_id", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("spec", sa.JSON(), nullable=False),
        sa.Column("image_ref", sa.String(), nullable=True),
        sa.Column("image_digest", sa.String(), nullable=True),
        sa.Column("image_source", sa.String(), nullable=True),
        sa.Column("prepared_image_ref", sa.String(), nullable=True),
        sa.Column("build_hash", sa.String(), nullable=True),
        sa.Column("preparation", sa.JSON(), nullable=True),
        sa.Column("step_ids", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("removed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["run_id"], ["agent_runs.id"]),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "role_key", name="uq_run_targets_run_role"),
    )

    op.create_table(
        "target_network_leases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("campaign_id", sa.String(), nullable=False),
        sa.Column("network_key", sa.String(), nullable=False),
        sa.Column("network_name", sa.String(), nullable=False),
        sa.Column("network_id", sa.String(), nullable=True),
        sa.Column("subnet", sa.String(), nullable=False),
        sa.Column("gateway", sa.String(), nullable=False),
        sa.Column("attacker_reachable", sa.Boolean(), nullable=False),
        sa.Column("depth", sa.Integer(), nullable=False),
        sa.Column("rationale", sa.String(), nullable=False),
        sa.Column("plan_source", sa.String(), nullable=False),
        sa.Column("hint_cidr", sa.String(), nullable=True),
        sa.Column("hint_honored", sa.Boolean(), nullable=True),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("leased_at", sa.DateTime(), nullable=False),
        sa.Column("released_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["run_id"], ["agent_runs.id"]),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaigns.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    _partial_unique(
        "uq_target_network_leases_live_subnet", "target_network_leases", ["subnet"], _LIVE
    )
    _partial_unique(
        "uq_target_network_leases_active_run_key",
        "target_network_leases",
        ["run_id", "network_key"],
        _ACTIVE,
    )

    op.create_table(
        "target_ip_leases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("role_key", sa.String(), nullable=False),
        sa.Column("network_key", sa.String(), nullable=False),
        sa.Column("network_lease_id", sa.Integer(), nullable=False),
        sa.Column("subnet", sa.String(), nullable=False),
        sa.Column("ip", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("leased_at", sa.DateTime(), nullable=False),
        sa.Column("released_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["run_id"], ["agent_runs.id"]),
        sa.ForeignKeyConstraint(["network_lease_id"], ["target_network_leases.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    _partial_unique(
        "uq_target_ip_leases_live_subnet_ip", "target_ip_leases", ["subnet", "ip"], _LIVE
    )
    _partial_unique(
        "uq_target_ip_leases_active_run_role_network",
        "target_ip_leases",
        ["run_id", "role_key", "network_key"],
        _ACTIVE,
    )

    op.create_table(
        "image_facts",
        sa.Column("digest", sa.String(), nullable=False),
        sa.Column("facts", sa.JSON(), nullable=False),
        sa.Column("introspection_version", sa.Integer(), nullable=False),
        sa.Column("introspected_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("digest"),
    )

    op.create_table(
        "image_usage",
        sa.Column("image_id", sa.String(), nullable=False),
        sa.Column("image_ref", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("first_used_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=False),
        sa.Column("use_count", sa.Integer(), nullable=False),
        sa.Column("last_run_id", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("image_id"),
    )


def downgrade() -> None:
    op.drop_table("image_usage")
    op.drop_table("image_facts")
    op.drop_index("uq_target_ip_leases_active_run_role_network", table_name="target_ip_leases")
    op.drop_index("uq_target_ip_leases_live_subnet_ip", table_name="target_ip_leases")
    op.drop_table("target_ip_leases")
    op.drop_index("uq_target_network_leases_active_run_key", table_name="target_network_leases")
    op.drop_index("uq_target_network_leases_live_subnet", table_name="target_network_leases")
    op.drop_table("target_network_leases")
    op.drop_table("run_targets")

"""Add ``intel`` to the AgentPhase value set.

Reversible migration (campaign-intel-and-service-identity task 1.1). The columns
backed by ``AgentPhase`` (``native_enum=False``, VARCHAR + named CHECK) are
regenerated to the new value set:

* ``agent_iterations.refined_phase`` (nullable) - ``ck_agent_iterations_refined_phase``
* ``agent_phase_outputs.phase`` (NOT NULL) - ``ck_agent_phase_outputs_phase``
* ``experience_memory.phase`` (NOT NULL) - ``ck_experience_memory_phase``

``intel`` is a new value, so no existing row is converted. The downgrade restores
the previous five-value CHECKs and aborts, without changing anything, when a row
still holds ``intel`` (it could not satisfy the restored CHECK).

Revision ID: d8e9f0a1b2c3
Revises: c7d8e9f0a1b2
Create Date: 2026-11-13 01:00:00.000000+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d8e9f0a1b2c3"
down_revision: Union[str, None] = "c7d8e9f0a1b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PREVIOUS_VALUES: tuple[str, ...] = (
    "operationalization",
    "flow",
    "environment",
    "execution",
    "evaluation",
)
_NEW_VALUES: tuple[str, ...] = ("intel", *_PREVIOUS_VALUES)

# (table, column, check constraint name)
_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("agent_iterations", "refined_phase", "ck_agent_iterations_refined_phase"),
    ("agent_phase_outputs", "phase", "ck_agent_phase_outputs_phase"),
    ("experience_memory", "phase", "ck_experience_memory_phase"),
)


def _check_expr(column: str, values: Sequence[str]) -> str:
    """Render ``column IN ('v1', ...)`` from fixed module literals (no user input)."""
    in_list = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({in_list})"


def _check_names(table: str) -> set[str]:
    return {
        c["name"] for c in sa.inspect(op.get_bind()).get_check_constraints(table) if c.get("name")
    }


def _regenerate(values: Sequence[str]) -> None:
    for table, column, name in _COLUMNS:
        with op.batch_alter_table(table) as batch:
            if name in _check_names(table):
                batch.drop_constraint(name, type_="check")
            batch.create_check_constraint(name, _check_expr(column, values))


def upgrade() -> None:
    _regenerate(_NEW_VALUES)


def downgrade() -> None:
    bind = op.get_bind()
    for table, column, _name in _COLUMNS:
        count = bind.execute(
            sa.text(f"SELECT COUNT(*) FROM {table} WHERE {column} = 'intel'")  # noqa: S608 -- module constants only
        ).scalar_one()
        if count:
            raise RuntimeError(
                f"Downgrade aborted: {table}.{column} holds {count} 'intel' row(s); "
                "remove them before downgrading."
            )
    _regenerate(_PREVIOUS_VALUES)

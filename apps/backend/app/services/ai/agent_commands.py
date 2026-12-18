"""Storage of the commands the Operationalizer creates (``source="agent_generated"``).

Atomic Red Team is a reference. When no Atomic candidate fits the Linux target the
agent creates the command, and the system keeps it in ``technique_commands`` so later
Runs can reuse it as a candidate. Each stored row records the Run that created it and
the model that wrote it.

Every call opens its own short session on the same database as the working session
and commits at once, like the Phase_Log: the stored command must outlive a rollback
of the Run's working transaction.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

AGENT_GENERATED_SOURCE = "agent_generated"
AGENT_COMMAND_PLATFORM = "linux"

#: ``(technique_id, executor, command) -> technique_commands.id`` (``None`` when not stored).
CommandStore = Callable[[str, str, str], int | None]


def store_agent_command(
    session: Session,
    *,
    technique_id: str,
    executor: str,
    command: str,
    run_id: int | None,
    model: str | None,
) -> int:
    """Insert the created command if absent and return the row id (no commit).

    Idempotent by ``(technique_id, command_hash, source)``: the check runs before the
    insert, and an existing row is returned unchanged. The hash is the one the Atomic
    Red Team ingest uses, so the key means the same thing for every source.
    """
    from app.models.domain import TechniqueCommand
    from app.services.atomic_red_team_ingest_service import AtomicRedTeamIngestService

    text = command.strip()
    command_hash = AtomicRedTeamIngestService._command_hash(text)
    existing = session.execute(
        select(TechniqueCommand.id).where(
            TechniqueCommand.technique_id == technique_id,
            TechniqueCommand.command_hash == command_hash,
            TechniqueCommand.source == AGENT_GENERATED_SOURCE,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return int(existing)
    row = TechniqueCommand(
        technique_id=technique_id,
        command=text,
        executor=executor,
        platform=AGENT_COMMAND_PLATFORM,
        source=AGENT_GENERATED_SOURCE,
        command_hash=command_hash,
        input_arguments={},
        created_by_run_id=run_id,
        model=model,
    )
    session.add(row)
    session.flush()
    return int(row.id)


def make_command_store(
    session: Session | None, *, run_id: int | None, model: str | None
) -> CommandStore | None:
    """Build the callable the agent uses to store a created command.

    Returns ``None`` without a session (the agent then keeps the command only in its
    own output). A storage error is logged and yields ``None``: the command is still
    proposed, it just is not reusable by later Runs.
    """
    if session is None:
        return None
    bind = session.get_bind()

    def store(technique_id: str, executor: str, command: str) -> int | None:
        own = Session(bind=bind)
        try:
            row_id = store_agent_command(
                own,
                technique_id=technique_id,
                executor=executor,
                command=command,
                run_id=run_id,
                model=model,
            )
            own.commit()
            return row_id
        except Exception:
            logger.exception("Could not store the command created for %s.", technique_id)
            own.rollback()
            return None
        finally:
            own.close()

    return store


def run_model_name(session: Session | None, run_id: int | None) -> str | None:
    """Read the LLM model name frozen in the Run_Manifest (``llm_model``)."""
    if session is None or run_id is None:
        return None
    try:
        from app.models.domain import AgentRun

        bind = session.get_bind()
        with Session(bind=bind) as own:
            run = own.get(AgentRun, run_id)
            manifest: dict[str, Any] = (run.manifest if run is not None else None) or {}
            value = manifest.get("llm_model")
            return value if isinstance(value, str) and value else None
    except Exception:
        logger.exception("Could not read the model name of run %s.", run_id)
        return None

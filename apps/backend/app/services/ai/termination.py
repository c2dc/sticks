"""Termination causes and glossaries for agent Runs.

Every Run in a terminal status stores a :class:`TerminationCause` explaining why
it ended. The glossaries below are the single source of truth for the meaning of
each Run status and each cause code, used by the log README and the API docs.

_Requirements: 1.1, 1.6_
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel

from app.models.enums import AgentRunStatus


class TerminationCode(StrEnum):
    """Machine-readable reason a Run ended.

    The free text ``abandoned`` is intentionally not a member (Req. 1.6).
    """

    VERDICT_PASSED = "verdict_passed"
    ABORTED_BY_RESEARCHER = "aborted_by_researcher"
    ITERATION_LIMIT_REACHED = "iteration_limit_reached"
    INTERRUPTED_BY_RESTART = "interrupted_by_restart"
    PHASE_FAILED = "phase_failed"
    EMPTY_TECHNIQUE_SET = "empty_technique_set"
    PLATFORM_UNKNOWN = "platform_unknown"
    REQUIRES_WINDOWS_VM = "requires_windows_vm"


class TerminationCause(BaseModel):
    """Why a Run reached a terminal status."""

    code: TerminationCode
    message: str
    phase: str | None = None
    detail_code: str | None = None  # for phase_failed: the LLM failure class


@dataclass(frozen=True, slots=True)
class StatusInfo:
    """Meaning of a Run status and whether it is terminal."""

    meaning: str
    terminal: bool


STATUS_GLOSSARY: dict[AgentRunStatus, StatusInfo] = {
    AgentRunStatus.PENDING: StatusInfo(
        meaning="The Run was created and has not started yet.",
        terminal=False,
    ),
    AgentRunStatus.RUNNING: StatusInfo(
        meaning="A phase of the Run is executing.",
        terminal=False,
    ),
    AgentRunStatus.AWAITING_APPROVAL: StatusInfo(
        meaning="The Run is paused after a phase, waiting for the researcher to approve the next one.",
        terminal=False,
    ),
    AgentRunStatus.COMPLETED: StatusInfo(
        meaning="The Run finished and the evaluation returned a passing verdict.",
        terminal=True,
    ),
    AgentRunStatus.FAILED: StatusInfo(
        meaning="The Run stopped because of an error or because the backend stopped before it finished.",
        terminal=True,
    ),
    AgentRunStatus.ABORTED: StatusInfo(
        meaning=(
            "The Run was stopped by the researcher, or reached the iteration limit "
            "without a passing verdict."
        ),
        terminal=True,
    ),
}

CAUSE_GLOSSARY: dict[TerminationCode, str] = {
    TerminationCode.VERDICT_PASSED: "The evaluation returned a passing verdict.",
    TerminationCode.ABORTED_BY_RESEARCHER: "The researcher aborted the Run.",
    TerminationCode.ITERATION_LIMIT_REACHED: (
        "The refinement loop reached the iteration limit without a passing verdict."
    ),
    TerminationCode.INTERRUPTED_BY_RESTART: (
        "The backend stopped before the Run finished, and the Run was reconciled as failed on restart."
    ),
    TerminationCode.PHASE_FAILED: (
        "A phase raised an error. The cause names the phase, an error code and a message."
    ),
    TerminationCode.EMPTY_TECHNIQUE_SET: "The selection policy produced no technique to operationalize.",
    TerminationCode.PLATFORM_UNKNOWN: "The platform of the campaign targets could not be determined.",
    TerminationCode.REQUIRES_WINDOWS_VM: (
        "This campaign requires Windows emulation, which is still under implementation. "
        "For now only campaigns that can be emulated in Docker containers are supported."
    ),
}

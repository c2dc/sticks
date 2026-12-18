"""Phase_Log recorder: one structured log per phase attempt (Req. 2.2, 2.3, 2.5, 2.6).

A :class:`PhaseLogRecorder` collects, in order, the prompts and raw responses of
the LLM calls, the validations, the command replacements, the output and the
errors of one phase attempt. ``flush`` persists them as one ``phase_logs`` row.

A failure while recording or writing a log is logged and never propagates, so a
log problem cannot fail a Run.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

REDACTED = "[REDACTED]"

_SECRET_KEY_RE = re.compile(r"api_?key|token|secret|password", re.IGNORECASE)
# Settings fields whose value is a secret (matched by field name).
_SECRET_FIELD_RE = re.compile(r"key|token|secret|password", re.IGNORECASE)
# Values shorter than this are not treated as secrets when matched by value,
# to avoid blanking ordinary short text.
_MIN_SECRET_VALUE_LEN = 4


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _loaded_secret_values() -> set[str]:
    """Return the secret values currently loaded in the application settings."""
    try:
        from app.core.config import get_settings

        settings = get_settings()
        values: set[str] = set()
        for name in type(settings).model_fields:
            if not _SECRET_FIELD_RE.search(name):
                continue
            value = getattr(settings, name, None)
            if hasattr(value, "get_secret_value"):
                value = value.get_secret_value()
            if isinstance(value, str) and len(value) >= _MIN_SECRET_VALUE_LEN:
                values.add(value)
        return values
    except Exception:
        logger.exception("could not load secret values for phase log redaction")
        return set()


def redact(obj: Any, secrets: set[str] | None = None) -> Any:
    """Return a copy of ``obj`` without configuration secrets.

    Values of dict keys matching ``api_key|token|secret|password`` are replaced,
    and any string containing a loaded secret value has that value replaced.
    The structure of the input is kept. Only configuration values are redacted:
    free text such as Atomic argument values is left alone unless it equals a
    loaded secret.
    """
    known = _loaded_secret_values() if secrets is None else secrets
    return _redact(obj, known)


def _redact(obj: Any, secrets: set[str]) -> Any:
    if isinstance(obj, dict):
        return {
            key: (REDACTED if isinstance(key, str) and _SECRET_KEY_RE.search(key) else _redact(value, secrets))
            for key, value in obj.items()
        }
    if isinstance(obj, list):
        return [_redact(item, secrets) for item in obj]
    if isinstance(obj, tuple):
        return [_redact(item, secrets) for item in obj]
    if isinstance(obj, str):
        text = obj
        for secret in secrets:
            if secret and secret in text:
                text = text.replace(secret, REDACTED)
        return text
    return obj


class PhaseLogRecorder:
    """Collects the log of one attempt of one phase of a Run."""

    def __init__(self, run_id: int, phase: str, attempt: int) -> None:
        self.run_id = run_id
        self.phase = phase
        self.attempt = attempt
        self.started_at = _utcnow()
        self._input_ref: dict[str, Any] = {}
        self._entries: list[dict[str, Any]] = []
        self._output: Any | None = None
        self._errors: list[dict[str, Any]] = []
        self._seq = 0

    # ---- recording (never raises) -------------------------------------------

    def _append(self, entry_type: str, **fields: Any) -> None:
        try:
            self._seq += 1
            self._entries.append(
                {"seq": self._seq, "type": entry_type, **fields, "at": _utcnow().isoformat() + "Z"}
            )
        except Exception:
            logger.exception("phase log: could not record %s entry", entry_type)

    def record(self, entry_type: str, **fields: Any) -> None:
        """Record an entry of a type that has no dedicated method (never raises)."""
        self._append(entry_type, **fields)

    def set_input(self, input_ref: dict[str, Any]) -> None:
        """Record identifiers of the input data, not the full data (Req. 2.6)."""
        try:
            self._input_ref = dict(input_ref)
        except Exception:
            logger.exception("phase log: could not record input")

    def llm_call(self, step_id: str | None, prompt: str, response: str, kind: str = "main") -> None:
        """Record one prompt and its raw response, in call order (Req. 2.3)."""
        self._append("llm_call", step_id=step_id, kind=kind, prompt=prompt, response=response)

    def validation(self, step_id: str | None, code: str, detail: dict[str, Any] | None = None) -> None:
        """Record a validation result or a discard reason (by ``code``)."""
        self._append("validation", step_id=step_id, code=code, detail=detail or {})

    def replacement(self, step_id: str, before: str, after: str, table_used: list[str]) -> None:
        """Record a command before and after address placeholder resolution."""
        self._append("replacement", step_id=step_id, before=before, after=after, table_used=list(table_used))

    def set_output(self, output: Any) -> None:
        """Record the validated output of the phase."""
        self._output = output

    def error(self, code: str, message: str, step_id: str | None = None) -> None:
        """Record an error of the phase attempt."""
        try:
            self._errors.append({"code": code, "message": message, "step_id": step_id})
        except Exception:
            logger.exception("phase log: could not record error")

    # ---- persistence ---------------------------------------------------------

    def flush(self, session: Session, status: str) -> None:
        """Persist the log as one ``phase_logs`` row. Never raises (Req. 2.6).

        Re-flushing the same (run, phase, attempt) updates the existing row.
        """
        try:
            from app.models.domain import PhaseLog

            payload = {
                "status": status,
                "ended_at": _utcnow(),
                "input_ref": redact(self._input_ref),
                "entries": redact(self._entries),
                "output": redact(self._output) if self._output is not None else None,
                "errors": redact(self._errors),
            }
            row = session.execute(
                select(PhaseLog).where(
                    PhaseLog.run_id == self.run_id,
                    PhaseLog.phase == self.phase,
                    PhaseLog.attempt == self.attempt,
                )
            ).scalar_one_or_none()
            if row is None:
                session.add(PhaseLog(run_id=self.run_id, phase=self.phase, attempt=self.attempt, started_at=self.started_at, **payload))
            else:
                for key, value in payload.items():
                    setattr(row, key, value)
            session.commit()
        except Exception:
            logger.exception(
                "phase log: could not write log (run=%s phase=%s attempt=%s); the run continues",
                self.run_id,
                self.phase,
                self.attempt,
            )
            try:
                session.rollback()
            except Exception:
                logger.exception("phase log: rollback failed")


# ---- node wrapper helpers ----------------------------------------------------
#
# The phase nodes (flow, operationalization, environment) call ``begin_phase_log``
# before the agent runs and ``finish_phase_log`` in a ``finally`` block, so a phase
# that fails still writes its log. The log is written through its OWN short
# session: ``flush`` commits (and rolls back on error), which must never touch
# the run-wide transaction the Run_Service owns. ``agent_phase_traces`` is not
# involved and stays unchanged.


def _own_session(session: Session | None) -> Session:
    """Open a short-lived session on the same database as ``session`` (or ``SessionLocal``)."""
    if session is not None:
        return Session(bind=session.get_bind())
    from app.db.session import SessionLocal

    return SessionLocal()


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        import json

        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def begin_phase_log(
    state: Any, phase: str, session: Session | None = None
) -> PhaseLogRecorder | None:
    """Create the recorder of the next attempt of ``phase``, or ``None`` when not loggable.

    Returns ``None`` (and the phase runs without a log) when the state carries no
    ``run_id`` (for example a run checkpointed before this field existed) or when
    the attempt number cannot be read. Never raises.
    """
    try:
        run_id = state.get("run_id")
        if not isinstance(run_id, int):
            return None
        from sqlalchemy import func

        from app.models.domain import PhaseLog

        own = _own_session(session)
        try:
            last = own.execute(
                select(func.max(PhaseLog.attempt)).where(
                    PhaseLog.run_id == run_id, PhaseLog.phase == phase
                )
            ).scalar_one_or_none()
        finally:
            own.close()
        recorder = PhaseLogRecorder(run_id, phase, (last or 0) + 1)
        recorder.set_input(
            {"campaign_id": state.get("campaign_id"), "iteration": state.get("iteration", 0)}
        )
        return recorder
    except Exception:
        logger.exception("phase log: could not start the log of phase %s", phase)
        return None


def finish_phase_log(
    recorder: PhaseLogRecorder | None,
    *,
    failed: bool,
    traces: list[dict] | None = None,
    output: Any = None,
    exc: BaseException | None = None,
    session: Session | None = None,
) -> None:
    """Copy the collected prompts, responses, output and error, then flush. Never raises."""
    if recorder is None:
        return
    try:
        for trace in traces or []:
            processing = trace.get("processing") or {}
            prompt = processing.get("llm_prompt")
            response = processing.get("llm_response")
            if prompt is None and response is None:
                continue
            if isinstance(prompt, list) and isinstance(response, list) and len(prompt) == len(response):
                for p, r in zip(prompt, response, strict=True):
                    recorder.llm_call(None, _as_text(p), _as_text(r))
            else:
                recorder.llm_call(None, _as_text(prompt), _as_text(response))
        if output is not None:
            recorder.set_output(output)
        if exc is not None:
            recorder.error(type(exc).__name__, str(exc))
        own = _own_session(session)
        try:
            recorder.flush(own, "failed" if failed else "ok")
        finally:
            own.close()
    except Exception:
        logger.exception("phase log: could not finish the log of phase %s", recorder.phase)

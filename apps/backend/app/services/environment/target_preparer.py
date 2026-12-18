"""Target preparation: build the Prepared_Image and run the runtime steps (Requirement 7).

``TargetPreparer.prepare(plan)`` executes a :class:`PreparationPlan` in two parts:

* ``bake`` steps are grouped into one generated Dockerfile (``FROM <digest>``, then ``RUN`` and
  ``COPY`` of inline files). The image is built through the daemon default build network (no
  ``--network`` flag, so no Attack_Network or lab network is ever attached), labeled with the
  Build_Hash (``sticks.build_hash``) and tagged ``sticks-prepared/<role>:<hash12>``. When an image
  with that tag already carries the same Build_Hash it is reused and no build runs (Req. 7.5, 7.6).
* ``runtime_online`` and ``runtime_offline`` steps are attached to the result as
  :class:`RuntimeStep` objects. The existing subphases run them later with
  :meth:`TargetPreparer.run_runtime_steps`, once per phase, through ``exec_in`` in argument-list
  form and without a host shell (Req. 7.7). A ``start_service`` step with ``wait_for_port`` then
  polls the port inside the target until it accepts a connection or the configured timeout
  expires; a timeout fails the step (Req. 7.8).

Every step, bake or runtime, ends in one :class:`PreparationStepRecord` (step, phase, origin, exit
code, duration) handed to ``on_record`` (Req. 7.9). A failed step raises
:class:`TargetPreparationError`, which carries the failed step and the last output lines so the
caller can fail the environment phase at ``prepare_target`` (Req. 7.10).

The Build_Hash covers the role, the base digest, the generated Dockerfile and the content of every
inline file. Runtime steps are not part of it, so changing them never forces a rebuild.

_Requirements: 7.5, 7.6, 7.7, 7.8, 7.9, 7.10_
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field

from app.core.config import Settings, get_settings
from app.services.environment.build_cache import (
    BUILD_HASH_LABEL,
    DockerImageLabelReader,
    ImageLabelReader,
    ImageNotFoundError,
    ReuseDecision,
)
from app.services.environment.compose_executor import CommandResult, LogLine
from app.services.environment.lab_labels import (
    LABEL_MANAGED,
    LABEL_TARGET_ROLE,
    MANAGED_TRUE,
)
from app.services.environment.preparation import (
    InstallPackage,
    PreparationPhase,
    PreparationPlan,
    PreparationStep,
    RunSetupCommand,
    StartService,
    WriteFile,
)

__all__ = [
    "PREPARED_IMAGE_REPOSITORY",
    "PREPARE_STEP",
    "PreparationStepRecord",
    "PreparedTarget",
    "RuntimeStep",
    "TargetPreparationError",
    "TargetPreparer",
    "build_dockerfile",
    "compute_prepared_build_hash",
    "prepared_image_tag",
]

#: Phase_Log step name of the preparation sub-step (design: ``prepare_target``).
PREPARE_STEP = "prepare_target"

#: Repository prefix of every Prepared_Image tag: ``sticks-prepared/<role>:<hash12>``.
PREPARED_IMAGE_REPOSITORY = "sticks-prepared"

#: Number of trailing output lines kept in a failure.
_TAIL_LINES = 20

#: Pause between two port probes of a ``start_service`` wait.
_PORT_POLL_SECONDS = 1.0

#: Exit code of the probe script when the target has no tool to test a port.
_NO_PROBE_TOOL = 127

#: LogLine subphase of each runtime phase (the existing environment subphases).
_SUBPHASE = {
    PreparationPhase.RUNTIME_ONLINE: "build_online",
    PreparationPhase.RUNTIME_OFFLINE: "runtime_isolated",
}

_TAG_UNSAFE = re.compile(r"[^a-z0-9_.-]+")

# Port probe run inside the target. ``$1`` is the port. Exit 0 means it accepts a connection.
_PORT_PROBE_SCRIPT = (
    'if command -v bash >/dev/null 2>&1; then bash -c "exec 3<>/dev/tcp/127.0.0.1/\\$0" "$1";'
    ' elif command -v nc >/dev/null 2>&1; then nc -z 127.0.0.1 "$1";'
    ' elif command -v python3 >/dev/null 2>&1; then python3 -c "import socket,sys;'
    'socket.create_connection((\'127.0.0.1\',int(sys.argv[1])),2).close()" "$1";'
    f" else exit {_NO_PROBE_TOOL}; fi"
)

# Write a file from argv. ``$1`` path, ``$2`` content, ``$3`` mode. No host shell involved.
_WRITE_FILE_SCRIPT = 'mkdir -p "$(dirname "$1")" && printf %s "$2" > "$1" && chmod "$3" "$1"'

# Start a service in the background keeping its argument list intact (``"$@"``).
_START_SERVICE_SCRIPT = 'nohup "$@" >/dev/null 2>&1 &'


# --------------------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------------------


class PreparationStepRecord(BaseModel):
    """Audit entry of one ended step (Req. 7.9)."""

    role_key: str
    step: str  # the primitive kind: run_command, install_package, write_file, start_service
    phase: PreparationPhase
    origin: str
    exit_code: int
    duration_ms: int
    detail: str | None = None  # for example "reused prepared image" or the failure reason

    def as_phase_log_entry(self) -> dict[str, Any]:
        """The ``preparation_step`` Phase_Log entry (without ``seq``)."""
        entry: dict[str, Any] = {
            "type": "preparation_step",
            "role_key": self.role_key,
            "step": self.step,
            "phase": self.phase.value,
            "origin": self.origin,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
        }
        if self.detail:
            entry["detail"] = self.detail
        return entry


class RuntimeStep(BaseModel):
    """A ``runtime_online`` or ``runtime_offline`` step attached to a target."""

    step: PreparationStep
    argv: list[str]  # run through exec_in, never through a host shell
    wait_for_port: int | None = None

    @property
    def phase(self) -> PreparationPhase:
        return self.step.phase


class PreparedTarget(BaseModel):
    """Result of :meth:`TargetPreparer.prepare`."""

    role_key: str
    image_ref: str  # prepared tag, or the base digest when the plan has no bake step
    build_hash: str | None = None  # None when nothing was baked
    reused: bool = False  # True when a matching Prepared_Image made the build unnecessary
    runtime_steps: list[RuntimeStep] = Field(default_factory=list)
    records: list[PreparationStepRecord] = Field(default_factory=list)

    def steps_for(self, phase: PreparationPhase) -> list[RuntimeStep]:
        return [s for s in self.runtime_steps if s.phase is phase]


class TargetPreparationError(RuntimeError):
    """A preparation step failed. The caller fails the phase at ``prepare_target`` (Req. 7.10)."""

    def __init__(self, record: PreparationStepRecord, tail: list[str]) -> None:
        reason = record.detail or f"exit code {record.exit_code}"
        super().__init__(
            f"{PREPARE_STEP} failed at {record.step} ({record.phase.value}) "
            f"of role {record.role_key}: {reason}"
        )
        self.record = record
        self.tail = tail


# --------------------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------------------


def _install_script(manager: str, packages: list[str]) -> str:
    names = " ".join(shlex.quote(p) for p in packages)
    apt = (
        "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y "
        f"--no-install-recommends {names} && rm -rf /var/lib/apt/lists/*"
    )
    apk = f"apk add --no-cache {names}"
    dnf = f"dnf install -y {names} && dnf clean all"
    yum = f"yum install -y {names} && yum clean all"
    scripts = {"apt": apt, "apk": apk, "dnf": dnf, "yum": yum}
    if manager in scripts:
        return scripts[manager]
    # "auto": pick the first package manager present in the image.
    return (
        f"if command -v apt-get >/dev/null 2>&1; then {apt}; "
        f"elif command -v apk >/dev/null 2>&1; then {apk}; "
        f"elif command -v dnf >/dev/null 2>&1; then {dnf}; "
        f"elif command -v yum >/dev/null 2>&1; then {yum}; "
        "else echo 'no supported package manager' >&2; exit 1; fi"
    )


def _is_bake(step: PreparationStep) -> bool:
    return step.phase is PreparationPhase.BAKE


def build_dockerfile(plan: PreparationPlan) -> tuple[str, dict[str, str]]:
    """Generate the Dockerfile of the ``bake`` steps.

    Returns the Dockerfile text and ``{context relative path: file content}`` for every
    ``write_file`` step (copied with ``COPY`` and then ``chmod``). Pure and deterministic.
    """
    lines = [f"FROM {plan.base_image_digest}"]
    files: dict[str, str] = {}
    for step in plan.steps:
        if not _is_bake(step):
            continue
        if isinstance(step, RunSetupCommand):
            lines.append("RUN " + json.dumps(["/bin/sh", "-c", step.command]))
        elif isinstance(step, InstallPackage):
            script = _install_script(step.manager, step.packages)
            lines.append("RUN " + json.dumps(["/bin/sh", "-c", script]))
        elif isinstance(step, WriteFile):
            source = f"files/{len(files)}"
            files[source] = step.content
            lines.append(f"COPY {source} {json.dumps(step.path)}")
            lines.append(
                "RUN "
                + json.dumps(["/bin/sh", "-c", f"chmod {step.mode} {shlex.quote(step.path)}"])
            )
        else:
            # StartService is a runtime concept: a container started at build time cannot persist.
            raise ValueError("start_service cannot run in the bake phase")
    return "\n".join(lines) + "\n", files


def compute_prepared_build_hash(plan: PreparationPlan) -> str:
    """Build_Hash of the Prepared_Image: role, base digest, Dockerfile and inline file contents."""
    dockerfile, files = build_dockerfile(plan)
    payload = {
        "version": "sticks.prepared_image.v1",
        "role_key": plan.role_key,
        "base_image_digest": plan.base_image_digest,
        "dockerfile": dockerfile,
        "files": dict(sorted(files.items())),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def prepared_image_tag(role_key: str, build_hash: str) -> str:
    """``sticks-prepared/<role>:<hash12>``; the role is lowercased and made tag-safe."""
    role = _TAG_UNSAFE.sub("-", role_key.lower()).strip("-.") or "target"
    return f"{PREPARED_IMAGE_REPOSITORY}/{role}:{build_hash[:12]}"


def _runtime_argv(step: PreparationStep) -> list[str]:
    if isinstance(step, RunSetupCommand):
        return ["bash", "-lc", step.command]
    if isinstance(step, InstallPackage):
        return ["sh", "-c", _install_script(step.manager, step.packages)]
    if isinstance(step, WriteFile):
        return ["sh", "-c", _WRITE_FILE_SCRIPT, "sh", step.path, step.content, step.mode]
    if isinstance(step, StartService):
        return ["sh", "-c", _START_SERVICE_SCRIPT, "sh", *step.start_command]
    raise ValueError(f"unsupported step {type(step).__name__}")  # pragma: no cover


class _ExecInExecutor(Protocol):
    def exec_in(
        self, container: str, argv: list[str], *, on_log: Callable[[LogLine], None]
    ) -> CommandResult: ...


def _tail(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()][-_TAIL_LINES:]


# --------------------------------------------------------------------------------------
# Preparer
# --------------------------------------------------------------------------------------


class TargetPreparer:
    """Bake the Prepared_Image of a plan and run its runtime steps."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        read_image_label: ImageLabelReader | None = None,
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        docker_binary: str = "docker",
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings if settings is not None else get_settings()
        self._read_label: ImageLabelReader = (
            read_image_label if read_image_label is not None else DockerImageLabelReader()
        )
        self._run = run
        self._docker = docker_binary
        self._sleep = sleep
        self._clock = clock

    # -- bake -----------------------------------------------------------------------

    def decide_reuse(self, image_ref: str, build_hash: str) -> ReuseDecision:
        """Reuse the image only when its ``sticks.build_hash`` label equals ``build_hash``."""
        try:
            label = self._read_label(image_ref, BUILD_HASH_LABEL)
        except ImageNotFoundError:
            return ReuseDecision("rebuild", "image_missing", build_hash, None)
        except Exception:  # noqa: BLE001 -- equality cannot be proven, so rebuild
            return ReuseDecision("rebuild", "image_missing", build_hash, None)
        if not label:
            return ReuseDecision("rebuild", "label_missing", build_hash, None)
        if label == build_hash:
            return ReuseDecision("reuse", "hash_equal", build_hash, label)
        return ReuseDecision("rebuild", "hash_mismatch", build_hash, label)

    def prepare(
        self,
        plan: PreparationPlan,
        *,
        on_log: Callable[[LogLine], None],
        on_record: Callable[[PreparationStepRecord], None] | None = None,
    ) -> PreparedTarget:
        """Bake the ``bake`` steps (or reuse the image) and attach the runtime steps."""
        record_sink = on_record or (lambda _record: None)
        result = PreparedTarget(role_key=plan.role_key, image_ref=plan.base_image_digest)
        result.runtime_steps = [
            RuntimeStep(
                step=step,
                argv=_runtime_argv(step),
                wait_for_port=step.wait_for_port if isinstance(step, StartService) else None,
            )
            for step in plan.steps
            if not _is_bake(step)
        ]
        bake_steps = [s for s in plan.steps if _is_bake(s)]
        if bake_steps:
            self._bake(plan, bake_steps, result, on_log, record_sink)
        return result

    def _bake(
        self,
        plan: PreparationPlan,
        bake_steps: list[PreparationStep],
        result: PreparedTarget,
        on_log: Callable[[LogLine], None],
        record_sink: Callable[[PreparationStepRecord], None],
    ) -> None:
        build_hash = compute_prepared_build_hash(plan)
        tag = prepared_image_tag(plan.role_key, build_hash)
        result.build_hash = build_hash
        result.image_ref = tag

        decision = self.decide_reuse(tag, build_hash)
        if decision.action == "reuse":
            on_log(
                LogLine(PREPARE_STEP, "info", f"reusing prepared image {tag} ({decision.reason})")
            )
            result.reused = True
            self._record_all(result, bake_steps, 0, 0, "reused prepared image", record_sink)
            return

        on_log(LogLine(PREPARE_STEP, "info", f"building prepared image {tag} ({decision.reason})"))
        started = self._clock()
        exit_code, output = self._docker_build(plan, tag, build_hash, on_log)
        duration_ms = int((self._clock() - started) * 1000)
        detail = None if exit_code == 0 else "docker build failed"
        # One build covers every bake step, so each shares the build exit code and duration.
        records = self._record_all(result, bake_steps, exit_code, duration_ms, detail, record_sink)
        if exit_code != 0:
            failed = records[0]
            raise TargetPreparationError(failed, _tail(output))

    @staticmethod
    def _record_all(
        result: PreparedTarget,
        steps: list[PreparationStep],
        exit_code: int,
        duration_ms: int,
        detail: str | None,
        record_sink: Callable[[PreparationStepRecord], None],
    ) -> list[PreparationStepRecord]:
        records = [
            PreparationStepRecord(
                role_key=result.role_key,
                step=step.kind,
                phase=step.phase,
                origin=step.origin,
                exit_code=exit_code,
                duration_ms=duration_ms,
                detail=detail,
            )
            for step in steps
        ]
        for record in records:
            result.records.append(record)
            record_sink(record)
        return records

    def _docker_build(
        self,
        plan: PreparationPlan,
        tag: str,
        build_hash: str,
        on_log: Callable[[LogLine], None],
    ) -> tuple[int, str]:
        dockerfile, files = build_dockerfile(plan)
        scratch_root = Path(tempfile.gettempdir()) / "sticks"
        scratch_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch_root, prefix="prepare-") as tmp:
            context = Path(tmp)
            (context / "Dockerfile").write_text(dockerfile, encoding="utf-8", newline="\n")
            for relative, content in files.items():
                target = context / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8", newline="\n")
            # No --network flag: the build uses the daemon default build network only.
            cmd = [
                self._docker,
                "build",
                "--tag",
                tag,
                "--label",
                f"{BUILD_HASH_LABEL}={build_hash}",
                "--label",
                f"{LABEL_MANAGED}={MANAGED_TRUE}",
                "--label",
                f"{LABEL_TARGET_ROLE}={plan.role_key}",
                str(context),
            ]
            on_log(LogLine(PREPARE_STEP, "comando", " ".join(cmd[:4]) + " ..."))
            try:
                completed = self._run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=self._settings.preparation_build_timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                on_log(LogLine(PREPARE_STEP, "stderr", "docker build timed out"))
                return 124, "docker build timed out"
            except (OSError, subprocess.SubprocessError) as exc:
                on_log(LogLine(PREPARE_STEP, "stderr", f"docker build could not start: {exc}"))
                return 125, str(exc)
        output = f"{completed.stdout or ''}\n{completed.stderr or ''}"
        for line in _tail(output):
            on_log(LogLine(PREPARE_STEP, "stdout" if completed.returncode == 0 else "stderr", line))
        return completed.returncode, output

    # -- runtime --------------------------------------------------------------------

    def run_runtime_steps(
        self,
        prepared: PreparedTarget,
        container: str,
        phase: PreparationPhase,
        executor: _ExecInExecutor,
        *,
        on_log: Callable[[LogLine], None],
        on_record: Callable[[PreparationStepRecord], None] | None = None,
    ) -> list[PreparationStepRecord]:
        """Run the attached steps of ``phase`` in order inside ``container``.

        The caller guarantees the window: ``runtime_online`` inside the Egress_Window and
        ``runtime_offline`` only after the loss of egress is positively verified (Req. 7.7).
        Stops at the first failure with :class:`TargetPreparationError`.
        """
        if phase is PreparationPhase.BAKE:
            raise ValueError("bake steps are executed by prepare(), not at runtime")
        record_sink = on_record or (lambda _record: None)
        subphase = _SUBPHASE[phase]

        def tagged(line: LogLine) -> None:
            on_log(LogLine(PREPARE_STEP, line.stream, line.text, subphase))

        records: list[PreparationStepRecord] = []
        for runtime_step in prepared.steps_for(phase):
            step = runtime_step.step
            started = self._clock()
            tagged(LogLine(PREPARE_STEP, "info", f"{step.kind} ({phase.value})"))
            outcome = executor.exec_in(container, runtime_step.argv, on_log=tagged)
            code = outcome.code
            detail: str | None = None if code == 0 else f"exit code {code}"
            output_lines = [line.text for line in outcome.lines]
            if code == 0 and runtime_step.wait_for_port is not None:
                code, detail, probe_lines = self._wait_for_port(
                    executor, container, runtime_step.wait_for_port, tagged
                )
                output_lines.extend(probe_lines)
            record = PreparationStepRecord(
                role_key=prepared.role_key,
                step=step.kind,
                phase=phase,
                origin=step.origin,
                exit_code=code,
                duration_ms=int((self._clock() - started) * 1000),
                detail=detail,
            )
            records.append(record)
            prepared.records.append(record)
            record_sink(record)
            if code != 0:
                raise TargetPreparationError(record, _tail("\n".join(output_lines)))
        return records

    def _wait_for_port(
        self,
        executor: _ExecInExecutor,
        container: str,
        port: int,
        on_log: Callable[[LogLine], None],
    ) -> tuple[int, str | None, list[str]]:
        """Poll ``port`` inside the target. Returns ``(exit_code, detail, output lines)``."""
        timeout = self._settings.preparation_port_wait_timeout_seconds
        deadline = self._clock() + timeout
        argv = ["sh", "-c", _PORT_PROBE_SCRIPT, "sh", str(port)]
        probe_lines: list[LogLine] = []
        while True:
            probe = executor.exec_in(container, argv, on_log=probe_lines.append)
            if probe.code == 0:
                on_log(LogLine(PREPARE_STEP, "info", f"port {port} accepts connections"))
                return 0, None, []
            if probe.code == _NO_PROBE_TOOL:
                message = f"target has no tool to probe port {port}"
                on_log(LogLine(PREPARE_STEP, "stderr", message))
                return 1, message, [message]
            if self._clock() >= deadline:
                message = f"port {port} did not accept connections within {timeout}s"
                on_log(LogLine(PREPARE_STEP, "stderr", message))
                return 1, message, [message]
            self._sleep(_PORT_POLL_SECONDS)

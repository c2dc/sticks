"""Streaming Docker-lab execution seam (the environment phase).

This module defines the **injection point** that the environment phase (Environment
provisioning) uses to **up** and **down** the contained lab of the curated
``docker/docker-compose.yml``, emitting each ``stdout``/``stderr`` line to a
callback — so the service forwards the lines to the screen's live log terminal
(Req. 2) and composes the result as a completion precondition (Req. 5) and the
failure messages (Req. 7).

As in the rest of the service packages (``provisioner``/``operationalizer``), the
seam is a ``@runtime_checkable Protocol`` and the external dependencies are
**injectable**: a *fake* in the tests (no subprocess, no Docker daemon) and the
real production implementation (:class:`DockerComposeExecutor`, task 1.2) when
``None``.

Typed DTOs emitted by the seam:

``LogLine``
    One provisioning log line (*frozen* ``dataclass``), for the screen terminal
    (Req. 2.2, 2.3): the step that emitted it, the stream (``comando`` |
    ``stdout`` | ``stderr`` | ``info``) and the text. The ``timestamp`` is added
    by the service when buffering/transmitting (``seq``/``at`` in the
    ``LogLineView``), keeping the executor seam decoupled from the transport.

``CommandResult``
    The result of a ``compose`` command (*frozen* ``dataclass``): the exit code
    (``code``) and the emitted lines (``lines``). ``code != 0`` indicates a
    failure (Req. 3.5, 8.4).

``ComposeExecutor``
    The ``@runtime_checkable Protocol`` that defines the minimal surface —
    ``up(compose_file, *, on_log)`` and ``down(compose_file, *, on_log)`` —
    satisfied structurally (duck typing) by any object that exposes these
    operations, without explicit inheritance.

The production implementation :class:`DockerComposeExecutor` (``docker compose``
subprocess, argument-list form, no shell) is defined in task 1.2.

_Requirements: 3.1, 3.2, 8.2_
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from app.services.environment.build_cache import (
    BuildCachePolicy,
    DockerImageLabelReader,
    ReuseDecision,
)

# ---------------------------------------------------------------------------
# Typed DTOs emitted by the seam (task 1.1)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LogLine:
    """One provisioning log line, for the screen terminal (Req. 2).

    A textual entry emitted by a provisioning step — a command executed, a
    ``stdout``/``stderr`` line of its output, or a step marker (``info``) —
    transmitted to the screen terminal in the order it was emitted (Req. 2.2,
    2.3). It is **immutable** (*frozen*): the executor pushes each line through
    ``on_log`` and the service buffers/transmits it without mutating it.

    The ``timestamp`` does **not** live here: it is added by the service when
    buffering and transmitting (monotonic ``seq`` + naive-UTC ``at`` in the
    ``LogLineView``), keeping the executor seam decoupled from
    the transport and the clock.

    Attributes:
        step: The provisioning step that emitted the line — for example
            ``"subir_conteineres"``, ``"aguardar_saude"``, ``"carregar_abilities"``
            or ``"verificar_isolamento"`` (Req. 2.4).
        stream: The nature of the line — ``"comando"`` (the executed command),
            ``"stdout"`` or ``"stderr"`` (the command output), or ``"info"`` (a
            step marker). The screen distinguishes visually by this field
            (Req. 2.4).
        text: The textual content of the line (the command or the output line).
        subphase: The environment-phase subphase that emitted the line — ``"build_online"`` (Build
            online) or ``"runtime_isolated"`` (Runtime isolated) —, or ``None`` for the
            **inherited** steps (``subir_conteineres``/``aguardar_saude``/
            ``carregar_abilities``/``verificar_isolamento``) that predate the
            subphase split (Req. 6.3). It is **optional** with a ``None`` default,
            so every existing ``LogLine(step=..., stream=..., text=...)`` call site
            stays valid unchanged (backward compatibility) and the inherited lines
            carry no subphase marker. The ``LogLineView`` of the WS channel
            propagates it to the frontend, preserving the existing order and
            monotonic ``seq``.
    """

    step: str
    stream: str
    text: str
    subphase: str | None = None


@dataclass(frozen=True)
class CommandResult:
    """Result of a ``compose`` command: exit code + emitted lines.

    Returned by :meth:`ComposeExecutor.up`/:meth:`ComposeExecutor.down`.
    It is **immutable** (*frozen*); ``lines`` carries the :class:`LogLine` emitted
    during the command, in the order they came out (the same ones already pushed
    through ``on_log`` in streaming), so the caller composes the step result.

    Attributes:
        code: The command's exit code. ``0`` indicates success; ``code != 0``
            indicates a failure on up (Req. 3.5) or on down (Req. 8.4).
        lines: The :class:`LogLine` emitted by the command, in order.
    """

    code: int
    lines: list[LogLine] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Injectable seam (task 1.1)
# ---------------------------------------------------------------------------


@runtime_checkable
class ComposeExecutor(Protocol):
    """Run the Docker lab in streaming (injection point — Req. 3).

    A ``@runtime_checkable Protocol`` that defines the minimal surface the environment phase
    uses to **up** and **down** the contained lab, following the precedent of the
    package's other injectable seams (``CalderaLoader``, ``ContainerInspector``):
    any object that exposes ``up`` and ``down`` with these signatures satisfies
    the protocol (structural duck typing), without explicit inheritance. The tests
    inject a *fake* (no subprocess, no Docker daemon); production injects the real
    :class:`DockerComposeExecutor` (task 1.2).

    Both operations receive the ``compose`` file path and a **keyword-only**
    ``on_log`` callback, through which each :class:`LogLine` is pushed in
    near-real time (Req. 2.2); they return a :class:`CommandResult` with the exit
    code and the emitted lines.
    """

    def up(self, compose_file: str, *, on_log: Callable[[LogLine], None]) -> CommandResult:
        """``docker compose -f <compose_file> up -d --wait``, streaming the logs.

        Uses ``--wait`` so Compose waits on the ``healthcheck`` defined in the
        ``compose``; each ``stdout``/``stderr`` line becomes a
        ``LogLine(step="subir_conteineres", ...)`` pushed through ``on_log`` in
        near-real time (Req. 2.2). ``code != 0`` in the :class:`CommandResult`
        indicates a failure on up (Req. 3.5).

        Args:
            compose_file: Path of the curated ``docker/docker-compose.yml`` to up.
            on_log: Callback invoked for each :class:`LogLine` emitted, in the
                order it comes out of the command.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        ...

    def down(self, compose_file: str, *, on_log: Callable[[LogLine], None]) -> CommandResult:
        """``docker compose -f <compose_file> down``, for the deprovisioning (Req. 8).

        Removes/stops the lab containers that were brought up for the campaign,
        freeing the resources (Req. 8.2); each output line becomes a
        ``LogLine(step="desprovisionar", ...)`` pushed through ``on_log``.
        ``code != 0`` indicates a failure on down, with the remaining resources
        identifiable from the lines (Req. 8.4).

        Args:
            compose_file: Path of the curated ``docker/docker-compose.yml`` to down.
            on_log: Callback invoked for each :class:`LogLine` emitted, in the
                order it comes out of the command.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        ...

    def attach_network(
        self,
        container: str,
        network: str,
        *,
        on_log: Callable[[LogLine], None],
        ip: str | None = None,
    ) -> CommandResult:
        """``docker network connect [--ip <ip>] <network> <container>`` (mutates the network).

        A **provisioning action** used by environment-phase subphases build_online/runtime_isolated to attach a
        target container to a network — the egress bridge during the build window
        (build_online) or the ``internal: true`` attack networks when re-isolating (runtime_isolated).
        It is **not** a verification step: the isolation gate and the egress probe
        remain read-only (Req. 9.2). Each output line becomes a :class:`LogLine`
        pushed through ``on_log``; ``code != 0`` indicates a failure.

        Args:
            container: The lab container to attach. A backend-controlled value,
                never interpolated from end-user input.
            network: The network to connect the container to. A backend constant
                (egress bridge or attack network), never from end-user input.
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        ...

    def detach_network(
        self, container: str, network: str, *, on_log: Callable[[LogLine], None]
    ) -> CommandResult:
        """``docker network disconnect <network> <container>`` (mutates the network).

        A **provisioning action** used by environment-phase subphases build_online/runtime_isolated to detach a
        target container from a network — the attack networks before opening the
        egress window (build_online) or the egress bridge before re-isolating (runtime_isolated). The
        strict ``detach`` (attack) *before* ``attach`` (egress) order is what
        guarantees the containment invariant: a target is never simultaneously on
        the internet and on the attack networks (Req. 5.2, 5.3). Each output line
        becomes a :class:`LogLine` pushed through ``on_log``; ``code != 0``
        indicates a failure.

        Args:
            container: The lab container to detach. A backend-controlled value,
                never interpolated from end-user input.
            network: The network to disconnect the container from. A backend
                constant, never from end-user input.
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        ...

    def exec_in(
        self, container: str, argv: list[str], *, on_log: Callable[[LogLine], None]
    ) -> CommandResult:
        """``docker exec <container> <argv...>`` (``argv`` is a list; no shell).

        A **provisioning action** used by environment-phase subphases build_online/runtime_isolated to run the
        host setup inside a target container — online prerequisites during the
        build window (build_online) and the offline setup once egress loss is verified
        (runtime_isolated). The ``argv`` is passed as an **argument list** (never ``shell=True``
        at the subprocess layer); the curated setup commands derived from
        ``vulnerabilities`` are handed in as ``["bash", "-lc", <command>]``, so the
        injection surface stays contained to curated (human) content, never
        arbitrary end-user input (security steering). Each output line becomes a
        :class:`LogLine` pushed through ``on_log``; ``code != 0`` indicates a
        failure.

        Args:
            container: The lab container to exec into. A backend-controlled value,
                never interpolated from end-user input.
            argv: The command as an argument list (e.g. ``["bash", "-lc", cmd]``),
                run without a host shell.
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        ...

    def create_network(
        self,
        network: str,
        *,
        on_log: Callable[[LogLine], None],
        labels: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """``docker network create <network>`` — create the ephemeral egress network.

        A **provisioning action** used by subphase build_online to create the egress
        bridge before attaching a target to it. Idempotent (an already-existing
        network is treated as success). ``network`` is a backend constant.
        ``labels`` (optional) become ``--label key=value`` flags, so the per-Run
        Egress_Network is discoverable by label.
        """
        ...

    def remove_network(self, network: str, *, on_log: Callable[[LogLine], None]) -> CommandResult:
        """``docker network rm <network>`` — remove an ephemeral network (teardown).

        A **teardown action** used by the execution phase deprovision to sweep the
        ephemeral egress network (``sticks-egress-r<run_id>``) that subphase build_online may have
        created and that could have **survived an error** (Req. 10.2). It is a
        best-effort cleanup: a *not-found* network (already gone) is **not** a
        residue — the deprovision treats it as success. ``network`` is a backend
        constant (never interpolated from end-user input); together with the
        absence of a shell this closes command injection (security steering). Each
        output line becomes a :class:`LogLine` pushed through ``on_log``;
        ``code != 0`` indicates the removal did not succeed (and the network may
        still linger).

        Args:
            network: The network to remove. A backend constant, never from
                end-user input.
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        ...


# ---------------------------------------------------------------------------
# Production implementation (task 1.2)
# ---------------------------------------------------------------------------

# Lab-attack service names in the curated ``docker/docker-compose.yml`` — the
# compose **service keys** (not the ``container_name``). The executor's ``up``
# names EXPLICITLY only these two attacker services (targets are created per Run by the backend), so the Pipeline_UI application layer
# is never brought up alongside: the ``containers`` profile
# (``frontend``/``backend``) only comes up under ``--profile containers``, and
# ``postgres`` (the application database) is never named here (Req. 3.4).
#
# They are **backend constants**, fixed in code — never interpolated from user
# input —, closing command injection together with the argument-list form (no
# shell) used by the subprocess (security steering).
LAB_SERVICES: tuple[str, ...] = (
    "caldera-attacker",
    "kali-attacker",
)

# **Stable** image name per lab service (Req. 11.4). Mirrors the ``image:`` pinned
# in the ``docker/docker-compose.yml``, so the executor recognizes an
# already-built image regardless of the project/build-folder name. They are
# backend constants (never interpolated from user input).
LAB_IMAGES: dict[str, str] = {
    "caldera-attacker": "sticks-caldera-attacker:latest",
    "kali-attacker": "sticks-kali-attacker:latest",
}

# **Caldera is the fixed, audited execution engine (C2)** — not an agent decision
# and not an optional target (design §E, Req. 12.2). The whole safety chain
# (``OperationRunner``, containment, isolation, the 1:1 audit) runs **through**
# Caldera. This constant **records the fixed-engine contract** in the
# provisioning path so the "compiled once from source, reused" idempotency is
# explicit and not folded into the generic lab-image map:
#
# - **Service / image.** Caldera is the ``caldera-attacker`` lab service, pinned
#   to the stable image :data:`CALDERA_ENGINE_IMAGE`
#   (``sticks-caldera-attacker:latest``). It is the same entry already present in
#   :data:`LAB_IMAGES`; this alias names it so the engine contract is traceable.
# - **Compiled once from source.** The image is built **from source** at
#   ``ops/docker/.docker/caldera`` (the magma UI is compiled into the image at
#   build time — Docker Hub is outdated and is **not** used). The build happens
#   **only** when the image is missing: :meth:`DockerComposeExecutor.up` inspects
#   the local engine (read-only, :meth:`DockerComposeExecutor._image_exists_docker`)
#   and ``build``s solely the services whose image is absent, then ``up``s with
#   ``--no-build`` — so a present Caldera image is **reused**, never rebuilt
#   (Req. 11.1-11.3).
# - **Reused across runs (idempotent, cached image).** The deprovision runs
#   ``docker compose down`` **without** ``--rmi``/``-v``, so the Caldera image
#   (and the lab images) **survive teardown** and the next Run reuses the cached
#   image with no new build (Req. 8.2, 11.6).
#
# The agent does **not** decide Caldera, and this task adds **no** new execution
# machinery: the behavior above is the already-implemented ``up``/``down`` path;
# this constant and docstring only **document and preserve** the contract so the
# audit trace and future readers can point at the fixed engine explicitly.
#: Build context and Dockerfile name of each lab service, relative to the compose
#: file's directory. Mirrors the ``build:`` entries of ``docker/docker-compose.yml``
#: (backend constants, never from user input).
BUILD_CONTEXTS: dict[str, tuple[str, str]] = {
    "caldera-attacker": (".docker/caldera", "Dockerfile"),
    "kali-attacker": (".docker/kali", "Dockerfile"),
}

#: Repository-root ``.env`` (``apps/backend/app/services/environment`` is five levels below
#: the root). Compose and the backend read the same file, so the Lab_Range_Settings
#: (``STICKS_ATTACKER_PLANE_SUBNET`` and friends) cannot diverge between them. A subnet
#: remap belongs here, not in a compose override file.
ROOT_ENV_FILE: Path = Path(__file__).resolve().parents[5] / ".env"

#: Step name of the build-cache decision lines (one per image, Req. 13.8).
CACHE_DECISION_STEP: str = "cache_decision"


def build_hash_env_name(service: str) -> str:
    """``STICKS_BUILD_HASH_<SERVICE>``: uppercase, ``-`` becomes ``_`` (valid in compose ``${...}``)."""
    return "STICKS_BUILD_HASH_" + service.upper().replace("-", "_")


#: Step name of the image build, separate from ``subir_conteineres`` (the ``up``).
BUILD_STEP: str = "construir_imagens"

#: Time limit of the build of ONE service (the Caldera image compiles its UI).
BUILD_TIMEOUT_SECONDS: float = 1800.0

CALDERA_SERVICE: str = "caldera-attacker"
#: Stable image of the fixed Caldera execution engine — built once from source
#: (``ops/docker/.docker/caldera``) and reused across Runs (cached, idempotent).
CALDERA_ENGINE_IMAGE: str = LAB_IMAGES[CALDERA_SERVICE]


class DockerComposeExecutor:
    """Production implementation of the :class:`ComposeExecutor` seam (task 1.2).

    Runs ``docker compose`` against the curated ``docker/docker-compose.yml`` via
    :mod:`subprocess` in the **argument-list form** (never ``shell=True``): the
    compose path and the service names are **backend constants**
    (:data:`LAB_SERVICES`), fixed in code and never interpolated from user input —
    which, together with the absence of a shell, closes command injection
    (security steering).

    It reads ``stdout``/``stderr`` **line by line** and pushes each line through
    ``on_log`` in near-real time (Req. 2.2), so the service forwards the lines to
    the screen's live log terminal (Req. 2). The ``code`` of the
    :class:`CommandResult` is the process exit code (``code != 0`` indicates a
    failure — Req. 3.5, 8.4).

    ``up`` runs ``docker compose -f <compose> up -d --wait`` naming EXPLICITLY
    only the lab-attack services — never the ``containers`` profile
    (``frontend``/``backend``) nor ``postgres`` (Req. 3.4). It uses ``--wait`` so
    Compose itself waits on the ``healthcheck`` defined in the file before
    returning. ``down`` runs ``docker compose -f <compose> down`` for the
    deprovisioning (Req. 8.2).

    It satisfies :class:`ComposeExecutor` structurally (it exposes ``up`` and
    ``down`` with the protocol's signatures), without explicit inheritance.

    _Requirements: 2.2, 3.1, 3.3, 3.4, 8.2_
    """

    def __init__(
        self,
        *,
        docker_bin: str = "docker",
        cache_policy: BuildCachePolicy | None = None,
        on_cache_decision: Callable[[str, ReuseDecision], None] | None = None,
        env_file: Path | None = None,
    ) -> None:
        """Assemble the executor with the ``docker`` binary and the build cache policy.

        Args:
            docker_bin: The Docker executable to invoke (default ``"docker"``). The
                compose path and the service names remain backend constants, never
                from user input.
            cache_policy: The build-context hash cache (Decision D) that decides,
                per image, between reuse and rebuild. Default: a
                :class:`BuildCachePolicy` reading labels through ``docker_bin``.
                The tests inject one with a fake label reader.
            on_cache_decision: Optional ``(image_ref, decision)`` callback invoked
                for every decision, so the caller can record it (Req. 13.8).
            env_file: The ``.env`` passed to compose as ``--env-file`` when it exists
                (default: the repository-root ``.env``).
        """
        self._docker_bin = docker_bin
        self._env_file = env_file if env_file is not None else ROOT_ENV_FILE
        self._cache_policy: BuildCachePolicy = (
            cache_policy
            if cache_policy is not None
            else BuildCachePolicy(read_image_label=DockerImageLabelReader(docker_bin))
        )
        self._on_cache_decision = on_cache_decision
        #: Decisions of the latest :meth:`up`, keyed by image reference.
        self.last_cache_decisions: dict[str, ReuseDecision] = {}

    def _compose_prefix(self, compose_file: str) -> list[str]:
        """``docker compose [--env-file <root .env>] -f <compose_file>`` (env file only if it exists)."""
        argv = [self._docker_bin, "compose"]
        if self._env_file.is_file():
            argv += ["--env-file", str(self._env_file)]
        return [*argv, "-f", compose_file]

    def up(self, compose_file: str, *, on_log: Callable[[LogLine], None]) -> CommandResult:
        """``docker compose -f <compose_file> up -d --wait <lab services>``.

        Names EXPLICITLY only the lab-attack services (:data:`LAB_SERVICES`) —
        never the ``containers`` profile nor ``postgres`` (Req. 3.4). ``--wait``
        lets Compose wait on the file's ``healthcheck``. Each output line becomes a
        ``LogLine(step="subir_conteineres", ...)`` pushed through ``on_log`` in
        near-real time (Req. 2.2); ``code != 0`` indicates a failure (Req. 3.5).

        Args:
            compose_file: Path of the curated ``docker/docker-compose.yml`` to up.
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        # Conditional build (Decision D, Req. 13): an image is reused only when its
        # ``sticks.build_hash`` label equals the Build_Hash of the current build
        # context; a missing image/label, a different hash or an uncomputable hash
        # rebuilds. The hash is computed BEFORE the build and handed to compose
        # through ``STICKS_BUILD_HASH_<SERVICE>``.
        lines: list[LogLine] = []
        self.last_cache_decisions = {}
        to_build: list[tuple[str, ReuseDecision]] = []
        compose_dir = Path(compose_file).resolve().parent
        for service in LAB_SERVICES:
            image = LAB_IMAGES[service]
            context_rel, dockerfile_name = BUILD_CONTEXTS[service]
            context_dir = compose_dir / context_rel
            decision = self._cache_policy.decide(
                image, context_dir, context_dir / dockerfile_name, {}
            )
            self.last_cache_decisions[image] = decision
            record = LogLine(
                step=CACHE_DECISION_STEP,
                stream="info",
                text=(f"image={image} action={decision.action} reason={decision.reason}"),
            )
            lines.append(record)
            on_log(record)
            if self._on_cache_decision is not None:
                self._on_cache_decision(image, decision)
            if decision.action == "rebuild":
                to_build.append((service, decision))
        # One ``build`` per service to rebuild, under its own step and with a time
        # limit, so a failure names the service that failed and is told apart from
        # a failure of the ``up``.
        for service, decision in to_build:
            build_argv = [*self._compose_prefix(compose_file), "build", service]
            build = self._run(
                build_argv,
                step=BUILD_STEP,
                on_log=on_log,
                timeout=BUILD_TIMEOUT_SECONDS,
                env={build_hash_env_name(service): decision.current_hash or ""},
            )
            lines.extend(build.lines)
            if build.code != 0:
                # Build failure (e.g. package/mirror unavailable, no internet or
                # timeout): does not up. The last line names the failed service.
                tail = [x.text for x in build.lines if x.stream != "comando" and x.text]
                detail = f": {tail[-1]}" if tail else ""
                marker = LogLine(
                    step=BUILD_STEP,
                    stream="stderr",
                    text=(
                        f"failed to build the image of service {service} "
                        f"(code {build.code}){detail}"
                    ),
                )
                lines.append(marker)
                on_log(marker)
                return CommandResult(code=build.code, lines=lines)

        up_argv = [
            *self._compose_prefix(compose_file),
            "up",
            "-d",
            "--wait",
            "--no-build",
            *LAB_SERVICES,
        ]
        up = self._run(up_argv, step="subir_conteineres", on_log=on_log)
        lines.extend(up.lines)
        return CommandResult(code=up.code, lines=lines)

    def down(self, compose_file: str, *, on_log: Callable[[LogLine], None]) -> CommandResult:
        """``docker compose -f <compose_file> down`` for the deprovisioning (Req. 8).

        Stops/removes the lab containers brought up for the campaign, freeing the
        resources (Req. 8.2); each output line becomes a
        ``LogLine(step="desprovisionar", ...)`` pushed through ``on_log``.
        ``code != 0`` indicates a failure on down, with the remaining resources
        identifiable from the lines (Req. 8.4).

        Args:
            compose_file: Path of the curated ``docker/docker-compose.yml`` to down.
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        # ``down`` WITHOUT ``--rmi`` and WITHOUT ``-v``: stops/removes the project
        # containers and network, but PRESERVES the built/reused images, so the
        # next campaign reuses them without a new build (Req. 8.2, 11.6).
        # ``down`` names the attackers but is a plain ``down``: backend-created
        # networks are not compose resources, so compose does not touch them.
        argv = [
            *self._compose_prefix(compose_file),
            "down",
            # Named explicitly, like ``up``: the compose project also holds
            # ``sticks-postgres``, which a bare ``down`` would remove too.
            *LAB_SERVICES,
        ]
        return self._run(argv, step="desprovisionar", on_log=on_log)

    def attach_network(
        self,
        container: str,
        network: str,
        *,
        on_log: Callable[[LogLine], None],
        ip: str | None = None,
    ) -> CommandResult:
        """``docker network connect [--ip <ip>] <network> <container>`` (argument-list form, no shell).

        Attaches ``container`` to ``network`` — the egress bridge during the build
        window (build_online) or an ``internal: true`` attack network when re-isolating
        (runtime_isolated). ``container``/``network`` are backend-controlled values (never
        interpolated from end-user input); together with the absence of a shell
        this closes command injection (security steering). Each output line becomes
        a ``LogLine(step="attach_network", ...)`` pushed through ``on_log``;
        ``code != 0`` indicates a failure.

        Args:
            container: The lab container to attach.
            network: The network to connect the container to.
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        argv = [
            self._docker_bin,
            "network",
            "connect",
        ]
        # Restore the host's FIXED compose IP on re-isolation (runtime_isolated) so the attack
        # plane topology is byte-for-byte the curated one (abilities target fixed
        # IPs like 192.168.20.30). Without ``--ip`` Docker assigns a dynamic
        # address and the attacker can no longer route to the target.
        if ip:
            argv += ["--ip", ip]
        argv += [network, container]
        return self._run(argv, step="attach_network", on_log=on_log)

    def detach_network(
        self, container: str, network: str, *, on_log: Callable[[LogLine], None]
    ) -> CommandResult:
        """``docker network disconnect <network> <container>`` (argument-list form, no shell).

        Detaches ``container`` from ``network`` — the attack networks before
        opening the egress window (build_online) or the egress bridge before re-isolating
        (runtime_isolated). The strict ``detach`` (attack) before ``attach`` (egress) order
        preserves the containment invariant (Req. 5.2, 5.3). ``container``/
        ``network`` are backend-controlled values (never from end-user input).
        Each output line becomes a ``LogLine(step="detach_network", ...)`` pushed
        through ``on_log``; ``code != 0`` indicates a failure.

        Args:
            container: The lab container to detach.
            network: The network to disconnect the container from.
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        argv = [
            self._docker_bin,
            "network",
            "disconnect",
            network,
            container,
        ]
        result = self._run(argv, step="detach_network", on_log=on_log)
        # Idempotent detach: disconnecting from a network the container is NOT
        # attached to is the desired end-state (not attached), not a failure.
        # ``docker network disconnect`` exits non-zero with an "is not connected
        # to network" / "not connected" message in that case; normalize it to
        # success so the egress window's strict ``detach`` (attack) BEFORE
        # ``attach`` (egress) ordering holds even when a given host is not on
        # every lab attack network (each target is attached only to a subset of
        # the three internal networks). This mirrors the deprovision's
        # already-gone handling and never weakens containment: the goal is that
        # the host is NOT on the network, which is exactly what a "not connected"
        # result guarantees.
        if result.code != 0 and self._network_not_connected(result):
            return CommandResult(code=0, lines=list(result.lines))
        return result

    @staticmethod
    def _network_not_connected(result: CommandResult) -> bool:
        """Whether a failed ``detach_network`` only means the container was not attached.

        Inspects the emitted lines for the daemon's "is not connected to network"
        / "not connected" marker. When present, the detach is a no-op success (the
        container already is off the network), so the caller treats it as code 0.
        """
        for line in result.lines:
            lowered = line.text.lower()
            if "is not connected to network" in lowered or "not connected" in lowered:
                return True
        return False

    def exec_in(
        self, container: str, argv: list[str], *, on_log: Callable[[LogLine], None]
    ) -> CommandResult:
        """``docker exec <container> <argv...>`` (``argv`` is a list; no shell).

        Runs ``argv`` inside ``container`` to apply the host setup — online
        prerequisites during the build window (build_online) and the offline setup once
        egress loss is verified (runtime_isolated). The curated setup commands derived from
        ``vulnerabilities`` are handed in as ``["bash", "-lc", <command>]``: the
        list is passed verbatim to ``docker exec`` in the **argument-list form**
        (``shell=False`` at the subprocess layer — see :meth:`_run`), so the
        injection surface stays contained to curated (human) content, never
        arbitrary end-user input (security steering). Each output line becomes a
        ``LogLine(step="exec_in", ...)`` pushed through ``on_log``; ``code != 0``
        indicates a failure.

        Args:
            container: The lab container to exec into.
            argv: The command as an argument list (e.g. ``["bash", "-lc", cmd]``).
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        full_argv = [
            self._docker_bin,
            "exec",
            container,
            *argv,
        ]
        return self._run(full_argv, step="exec_in", on_log=on_log)

    def create_network(
        self,
        network: str,
        *,
        on_log: Callable[[LogLine], None],
        labels: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """``docker network create --driver bridge [--label k=v ...] <network>`` (argument list, no shell).

        Creates the ephemeral egress network of subphase build_online — a **bridge**
        network (NOT ``internal: true``) that grants a single target controlled
        internet access while its build window is open. Idempotent: a network
        that already exists makes ``docker network create`` exit non-zero with an
        "already exists" message, which the caller treats as success (the desired
        end-state — the network exists — is already met). ``network`` is a backend
        constant (never from end-user input); the argument-list form (no shell)
        closes command injection (security steering). Each output line becomes a
        ``LogLine(step="create_network", ...)`` pushed through ``on_log``.

        Args:
            network: The network to create.
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        argv = [
            self._docker_bin,
            "network",
            "create",
            "--driver",
            "bridge",
        ]
        for key, value in (labels or {}).items():
            argv += ["--label", f"{key}={value}"]
        argv.append(network)
        result = self._run(argv, step="create_network", on_log=on_log)
        # Idempotent create: an already-existing network is the desired end-state
        # (it exists), not a failure. ``docker network create`` exits non-zero with
        # an "already exists" message in that case; normalize it to success.
        if result.code != 0 and self._network_already_exists(result):
            return CommandResult(code=0, lines=list(result.lines))
        return result

    @staticmethod
    def _network_already_exists(result: CommandResult) -> bool:
        """Whether a failed ``create_network`` only means the network already exists."""
        for line in result.lines:
            lowered = line.text.lower()
            if "already exists" in lowered:
                return True
        return False

    def remove_network(self, network: str, *, on_log: Callable[[LogLine], None]) -> CommandResult:
        """``docker network rm <network>`` (argument-list form, no shell).

        Removes the ephemeral egress network during the execution phase deprovision
        teardown — it sweeps :func:`~app.services.environment.egress.egress_network_for`
        if it survived an error (Req. 10.2). ``network`` is a backend constant
        (never interpolated from end-user input); together with the absence of a
        shell this closes command injection (security steering). Each output line
        becomes a ``LogLine(step="remove_network", ...)`` pushed through
        ``on_log``; ``code != 0`` indicates the removal did not succeed (e.g. the
        network is still in use), which the caller maps to a residue. A *not-found*
        network surfaces as ``code != 0`` too, so the caller treats "already gone"
        as success by inspecting the emitted lines.

        Args:
            network: The network to remove.
            on_log: Callback invoked for each :class:`LogLine` emitted, in order.

        Returns:
            The :class:`CommandResult` with the exit code and the emitted lines.
        """
        argv = [
            self._docker_bin,
            "network",
            "rm",
            network,
        ]
        return self._run(argv, step="remove_network", on_log=on_log)

    def _run(
        self,
        argv: list[str],
        *,
        step: str,
        on_log: Callable[[LogLine], None],
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """Run ``argv`` (argument list, no shell) streaming the output through ``on_log``.

        It first emits a ``LogLine(stream="comando")`` with the executed command
        line, then reads ``stdout``/``stderr`` **line by line** pushing each one
        through ``on_log`` in near-real time (Req. 2.2). ``stderr`` is redirected
        to the same ``stdout`` stream to preserve the relative order of the lines
        as they appear in the terminal; each line is tagged with the appropriate
        ``stream``. It returns the :class:`CommandResult` with the process exit
        code and all emitted lines, in order.

        It uses the argument-list form (``shell=False``, the :mod:`subprocess`
        default), so ``argv`` never passes through a shell — no metacharacter is
        interpreted and there is no command-injection path.
        """
        import subprocess
        import threading

        lines: list[LogLine] = []

        def _emit(stream: str, text: str) -> None:
            line = LogLine(step=step, stream=stream, text=text)
            lines.append(line)
            on_log(line)

        # "comando" line: the executed command, for the terminal (Req. 2.4). It is
        # not a shell command — just a readable representation of the arg list.
        _emit("comando", " ".join(argv))

        try:
            process = subprocess.Popen(  # noqa: S603 -- argv is a fixed list, no shell
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,  # line-buffered: delivers each line as soon as it comes
                env={**os.environ, **env} if env else None,
            )
        except FileNotFoundError as exc:
            # Docker missing/unavailable: fail-closed with code != 0 and the cause
            # as a stderr line, without bringing down the provisioning.
            _emit("stderr", str(exc))
            return CommandResult(code=127, lines=lines)

        # Read line by line while the process runs, pushing in near-real time.
        # stderr is already in stdout (STDOUT), preserving the terminal order.
        assert process.stdout is not None  # noqa: S101 -- type narrowing; stdout is a PIPE for this Popen
        # Optional time limit: a timer kills the process, which closes the pipe and
        # ends the read loop below.
        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            process.kill()

        timer = threading.Timer(timeout, _kill) if timeout is not None else None
        if timer is not None:
            timer.daemon = True
            timer.start()
        try:
            for raw in process.stdout:
                _emit("stdout", raw.rstrip("\n"))
            process.stdout.close()
            code = process.wait()
        finally:
            if timer is not None:
                timer.cancel()

        if timed_out.is_set():
            _emit("stderr", f"timeout of {int(timeout or 0)}s exceeded; command interrupted")
            return CommandResult(code=124, lines=lines)
        return CommandResult(code=code, lines=lines)


__all__ = [
    "CALDERA_ENGINE_IMAGE",
    "CALDERA_SERVICE",
    "LAB_IMAGES",
    "LAB_SERVICES",
    "CommandResult",
    "ComposeExecutor",
    "DockerComposeExecutor",
    "LogLine",
]

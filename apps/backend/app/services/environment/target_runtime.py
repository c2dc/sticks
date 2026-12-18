"""Docker CLI seams that create and remove the per-Run targets and target-side networks.

Two seams live here (Decisions C, E and I):

* :class:`TargetRuntime` creates, labels and removes target containers, volumes and images.
* :class:`LabNetworkManager` creates and removes the ``internal`` target-side networks of a Run.
  Its ``create`` accepts only a network that matches an ``ACTIVE`` :class:`NetworkLease` of an
  :class:`ApprovedNetworkPlan` whose seal verifies. ``--internal``, the subnet, the gateway and
  the labels come from code and the lease, never from proposal text.

The production implementations call the ``docker`` CLI in the argument-list form (never a
shell). Every name and reference is validated before it reaches an argument list, so a value
cannot become an option. Reads of live state go through the injected ``DockerEngineQuery``.

_Requirements: 1.3, 8.1, 8.5, 11.1, 11.7, 14.6, 22.1, 22.8, 22.10, 22.11, 22.12, 22.14_
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from app.core.config import get_settings
from app.services.containment.docker_engine_query import (
    DockerEngineQuery,
    DockerObjectNotFound,
    DockerUnavailable,
    LiveNetworkState,
)
from app.services.environment.build_cache import (
    DockerImageLabelReader,
    ImageLabelUnreadableError,
)
from app.services.environment.compose_executor import CommandResult, LogLine
from app.services.environment.lab_labels import (
    LABEL_MANAGED,
    LABEL_RUN_ID,
    MANAGED_TRUE,
    ROLE_TARGET_NETWORK,
    run_label_filters,
    target_network_label_set,
)
from app.services.environment.lab_topology import (
    ATTACKER_PLANE_NETWORK,
    CALDERA_MGMT_NETWORK,
    FIXED_ATTACKERS,
    PROTECTED_VOLUMES,
    RESERVED_SUBNETS,
    TARGET_NETWORK_POOL,
    TARGET_NETWORK_PREFIX,
    AttackerHost,
    LeaseState,
    NetworkLease,
    target_network_name,
)
from app.services.environment.network_allocator import SubnetPoolExhausted, UnapprovedPlan
from app.services.environment.network_plan_validator import ApprovedNetworkPlan
from app.services.environment.target_plan import NetworkSpec

__all__ = [
    "UNREADABLE",
    "BuildRequest",
    "BuildResult",
    "DockerCliLabNetworkManager",
    "DockerCliTargetRuntime",
    "LabNetworkManager",
    "NetworkCreateSpec",
    "PullResult",
    "RemovalReport",
    "TargetCreateSpec",
    "TargetNetworksResult",
    "TargetRuntime",
    "Unreadable",
    "build_network_create_spec",
    "create_target_networks",
    "is_subnet_conflict",
]

logger = logging.getLogger(__name__)

OnLog = Callable[[LogLine], None]

DEFAULT_TIMEOUT_SECONDS = 120.0
LONG_TIMEOUT_SECONDS = 1800.0  # pull and build

_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_IMAGE_ID_RE = re.compile(r"^(sha256:)?[a-f0-9]{12,64}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_MOUNT_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]{0,255}$")
_LABEL_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


# ---------------------------------------------------------------------------
# Value types
# ---------------------------------------------------------------------------


class Unreadable:
    """Sentinel type: the image label could not be read (daemon error)."""

    def __repr__(self) -> str:
        return "UNREADABLE"


UNREADABLE = Unreadable()


@dataclass(frozen=True)
class PullResult:
    code: int
    lines: list[LogLine] = field(default_factory=list)
    digest: str | None = None  # ``repo@sha256:...`` of the pulled image


@dataclass(frozen=True)
class BuildRequest:
    context_dir: Path
    dockerfile: Path
    tag: str
    build_args: Mapping[str, str] = field(default_factory=dict)
    labels: Mapping[str, str] = field(default_factory=dict)  # includes ``sticks.build_hash``


@dataclass(frozen=True)
class BuildResult:
    code: int
    lines: list[LogLine] = field(default_factory=list)
    image_id: str | None = None


@dataclass(frozen=True)
class TargetCreateSpec:
    name: str  # sticks-target-r<run_id>-<role_key>
    image: str  # prepared tag or digest reference
    labels: Mapping[str, str]
    first_network: str  # primary Target_Network (real name), internal from creation
    first_ip: str
    extra_networks: Sequence[tuple[str, str]]  # (real name, leased IP), one per other network
    hostname: str
    env: Mapping[str, str]
    named_volumes: Mapping[str, str]  # volume name -> mount path
    memory_limit: str
    pids_limit: int


@dataclass(frozen=True)
class NetworkCreateSpec:
    name: str  # sticks-net-r<run_id>-<network_key>
    subnet: ipaddress.IPv4Network  # leased /24
    gateway: str  # .1
    labels: Mapping[str, str]  # managed, role=target_network, run_id, campaign_id, network_key


@dataclass(frozen=True)
class RemovalReport:
    removed: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    refused: tuple[str, ...] = ()
    readable: bool = True  # False: the engine could not be read, nothing is confirmed

    @property
    def ok(self) -> bool:
        return self.readable and not self.failed and not self.refused


@dataclass(frozen=True)
class TargetNetworksResult:
    ok: bool
    leases: tuple[NetworkLease, ...] = ()  # final leases (after any relocation), in plan order
    failure: str | None = None


class TargetRuntime(Protocol):
    def pull_image(self, ref: str, *, on_log: OnLog) -> PullResult: ...

    def build_image(self, request: BuildRequest, *, on_log: OnLog) -> BuildResult: ...

    def create_target(self, spec: TargetCreateSpec, *, on_log: OnLog) -> CommandResult: ...

    def remove_target(self, container: str, *, on_log: OnLog) -> CommandResult: ...

    def list_volumes(self, label_filters: Mapping[str, str]) -> list[str]: ...

    def remove_volume(self, name: str, *, on_log: OnLog) -> CommandResult: ...

    def list_image_ids_in_use(self) -> set[str]: ...

    def remove_image(self, image_id: str, *, on_log: OnLog) -> CommandResult: ...

    def read_image_label(self, ref: str, label: str) -> str | Unreadable | None: ...

    def image_id(self, ref: str) -> str | None: ...


class LabNetworkManager(Protocol):
    def create(
        self,
        plan: ApprovedNetworkPlan,
        lease: NetworkLease,
        spec: NetworkCreateSpec,
        *,
        on_log: OnLog,
    ) -> CommandResult: ...

    def inspect(self, name: str) -> LiveNetworkState: ...

    def attach_attacker(
        self, attacker: AttackerHost, spec: NetworkCreateSpec, *, on_log: OnLog
    ) -> CommandResult: ...

    def detach_attacker(
        self, attacker: AttackerHost, name: str, *, on_log: OnLog
    ) -> CommandResult: ...

    def remove(self, name: str, *, run_id: int, on_log: OnLog) -> CommandResult: ...

    def remove_run_networks(self, run_id: int, *, on_log: OnLog) -> RemovalReport: ...


# ---------------------------------------------------------------------------
# Low-level docker CLI helper (argument list, no shell)
# ---------------------------------------------------------------------------


def _check(pattern: re.Pattern[str], value: str, what: str) -> str:
    if not isinstance(value, str) or not pattern.match(value):
        raise ValueError(f"invalid {what}: {value!r}")
    return value


class _DockerCli:
    """Runs ``docker`` with an argument list: streaming for mutations, capturing for reads."""

    def __init__(self, docker_bin: str = "docker") -> None:
        self.bin = docker_bin

    def stream(
        self,
        args: Sequence[str],
        *,
        step: str,
        on_log: OnLog,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> CommandResult:
        argv = [self.bin, *args]
        lines: list[LogLine] = []

        def emit(stream: str, text: str) -> None:
            line = LogLine(step=step, stream=stream, text=text)
            lines.append(line)
            on_log(line)

        emit("comando", " ".join(argv))
        try:
            process = subprocess.Popen(  # noqa: S603 -- argv is a list, no shell
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            emit("stderr", str(exc))
            return CommandResult(code=127, lines=lines)

        assert process.stdout is not None  # noqa: S101 -- PIPE
        timed_out = threading.Event()

        def kill() -> None:
            timed_out.set()
            process.kill()

        timer = threading.Timer(timeout, kill)
        timer.daemon = True
        timer.start()
        try:
            for raw in process.stdout:
                emit("stdout", raw.rstrip("\n"))
            process.stdout.close()
            code = process.wait()
        finally:
            timer.cancel()
        if timed_out.is_set():
            emit("stderr", f"timeout of {int(timeout)}s exceeded; command interrupted")
            return CommandResult(code=124, lines=lines)
        return CommandResult(code=code, lines=lines)

    def capture(
        self, args: Sequence[str], *, timeout: float = DEFAULT_TIMEOUT_SECONDS
    ) -> tuple[int, str, str]:
        """Return ``(code, stdout, stderr)``. Raises ``DockerUnavailable`` if it cannot run."""
        try:
            done = subprocess.run(  # noqa: S603 -- argv is a list, no shell
                [self.bin, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DockerUnavailable(str(exc)) from exc
        return done.returncode, done.stdout or "", done.stderr or ""


def _failure(step: str, on_log: OnLog, text: str, code: int = 1) -> CommandResult:
    line = LogLine(step=step, stream="stderr", text=text)
    on_log(line)
    return CommandResult(code=code, lines=[line])


def _text(result: CommandResult) -> str:
    return "\n".join(line.text for line in result.lines if line.stream != "comando").lower()


def _label_args(labels: Mapping[str, str]) -> list[str]:
    args: list[str] = []
    for key in sorted(labels):
        _check(_LABEL_KEY_RE, key, "label key")
        args += ["--label", f"{key}={labels[key]}"]
    return args


def is_subnet_conflict(result: CommandResult) -> bool:
    """True when ``docker network create`` failed because the subnet overlaps or is taken."""
    text = _text(result)
    return result.code != 0 and ("overlap" in text or "invalid pool request" in text)


def _already_exists(result: CommandResult) -> bool:
    return result.code != 0 and "already exists" in _text(result)


# ---------------------------------------------------------------------------
# TargetRuntime (Docker CLI)
# ---------------------------------------------------------------------------


class DockerCliTargetRuntime:
    """:class:`TargetRuntime` over the ``docker`` CLI."""

    def __init__(self, *, docker_bin: str = "docker") -> None:
        self._cli = _DockerCli(docker_bin)
        self._label_reader = DockerImageLabelReader(docker_bin)

    # -- images ------------------------------------------------------------

    def pull_image(self, ref: str, *, on_log: OnLog) -> PullResult:
        _check(_REF_RE, ref, "image reference")
        result = self._cli.stream(
            ["pull", ref], step="pull_image", on_log=on_log, timeout=LONG_TIMEOUT_SECONDS
        )
        if result.code != 0:
            return PullResult(code=result.code, lines=result.lines)
        digest = self._repo_digest(ref)
        return PullResult(code=0, lines=result.lines, digest=digest)

    def _repo_digest(self, ref: str) -> str | None:
        try:
            code, out, _ = self._cli.capture(
                ["image", "inspect", "--format", "{{json .RepoDigests}}", ref]
            )
            if code != 0:
                return None
            digests = json.loads(out.strip() or "[]")
        except (DockerUnavailable, ValueError):
            return None
        if not isinstance(digests, list) or not digests:
            return None
        first = digests[0]
        return first if isinstance(first, str) else None

    def build_image(self, request: BuildRequest, *, on_log: OnLog) -> BuildResult:
        _check(_REF_RE, request.tag, "image tag")
        # The daemon default build network is used on purpose: no lab network (Decision F).
        args = ["build", "--file", str(request.dockerfile), "--tag", request.tag]
        for key in sorted(request.build_args):
            _check(_ENV_KEY_RE, key, "build argument name")
            args += ["--build-arg", f"{key}={request.build_args[key]}"]
        args += _label_args(request.labels)
        args.append(str(request.context_dir))
        result = self._cli.stream(
            args, step="build_image", on_log=on_log, timeout=LONG_TIMEOUT_SECONDS
        )
        if result.code != 0:
            return BuildResult(code=result.code, lines=result.lines)
        image_id: str | None = None
        try:
            code, out, _ = self._cli.capture(
                ["image", "inspect", "--format", "{{.Id}}", request.tag]
            )
            if code == 0 and out.strip():
                image_id = out.strip()
        except DockerUnavailable:
            image_id = None
        return BuildResult(code=0, lines=result.lines, image_id=image_id)

    def list_image_ids_in_use(self) -> set[str]:
        """Image ids referenced by any container, running or stopped.

        Raises ``DockerUnavailable`` when it cannot be read: a prune must not guess.
        """
        code, out, err = self._cli.capture(["ps", "-a", "-q", "--no-trunc"])
        if code != 0:
            raise DockerUnavailable(err.strip() or "docker ps failed")
        container_ids = [line.strip() for line in out.splitlines() if line.strip()]
        if not container_ids:
            return set()
        code, out, err = self._cli.capture(["inspect", "--format", "{{.Image}}", *container_ids])
        if code != 0:
            raise DockerUnavailable(err.strip() or "docker inspect failed")
        return {line.strip() for line in out.splitlines() if line.strip()}

    def remove_image(self, image_id: str, *, on_log: OnLog) -> CommandResult:
        _check(_IMAGE_ID_RE, image_id, "image id")
        # Never ``-f``: Docker refuses an image that a container still references.
        return self._cli.stream(["rmi", image_id], step="remove_image", on_log=on_log)

    def read_image_label(self, ref: str, label: str) -> str | Unreadable | None:
        """The label value, ``None`` when absent, ``UNREADABLE`` on a daemon error.

        Raises ``ImageNotFoundError`` (from ``build_cache``) when the image does not exist.
        """
        _check(_REF_RE, ref, "image reference")
        try:
            return self._label_reader(ref, label)
        except ImageLabelUnreadableError:
            return UNREADABLE

    def image_id(self, ref: str) -> str | None:
        """The local image id of ``ref`` (``sha256:...``), ``None`` when it cannot be read."""
        _check(_REF_RE, ref, "image reference")
        try:
            code, out, _ = self._cli.capture(["image", "inspect", "--format", "{{.Id}}", ref])
        except DockerUnavailable:
            return None
        value = out.strip()
        return value if code == 0 and value else None

    # -- containers --------------------------------------------------------

    def create_target(self, spec: TargetCreateSpec, *, on_log: OnLog) -> CommandResult:
        """``docker create`` on the primary network, ``connect`` the others, then ``start``."""
        step = "create_target"
        try:
            create_args = self._create_args(spec)
        except ValueError as exc:
            return _failure(step, on_log, str(exc))

        lines: list[LogLine] = []
        for volume in spec.named_volumes:
            result = self._cli.stream(
                ["volume", "create", *_label_args(self._volume_labels(spec)), volume],
                step=step,
                on_log=on_log,
            )
            lines.extend(result.lines)
            if result.code != 0:
                return CommandResult(code=result.code, lines=lines)

        result = self._cli.stream(create_args, step=step, on_log=on_log)
        lines.extend(result.lines)
        if result.code != 0:
            return CommandResult(code=result.code, lines=lines)

        steps: list[list[str]] = [
            ["network", "connect", "--ip", ip, network, spec.name]
            for network, ip in spec.extra_networks
        ]
        steps.append(["start", spec.name])
        for args in steps:
            result = self._cli.stream(args, step=step, on_log=on_log)
            lines.extend(result.lines)
            if result.code != 0:
                # Not started yet, so a plain ``rm`` is enough to roll the container back.
                rollback = self._cli.stream(["rm", spec.name], step=step, on_log=on_log)
                lines.extend(rollback.lines)
                return CommandResult(code=result.code, lines=lines)
        return CommandResult(code=0, lines=lines)

    @staticmethod
    def _volume_labels(spec: TargetCreateSpec) -> dict[str, str]:
        keep = ("sticks.managed", "sticks.run_id", "sticks.campaign_id", "sticks.target_role")
        return {key: spec.labels[key] for key in keep if key in spec.labels}

    @staticmethod
    def _create_args(spec: TargetCreateSpec) -> list[str]:
        _check(_NAME_RE, spec.name, "container name")
        _check(_REF_RE, spec.image, "image reference")
        _check(_NAME_RE, spec.first_network, "network name")
        _check(_NAME_RE, spec.hostname, "hostname")
        if spec.labels.get(LABEL_MANAGED) != MANAGED_TRUE:
            raise ValueError("a target must carry the label sticks.managed=true")
        if not re.fullmatch(r"[1-9]\d*[bkmgBKMG]?", spec.memory_limit):
            raise ValueError(f"invalid memory limit: {spec.memory_limit!r}")
        if spec.pids_limit < 1:
            raise ValueError(f"invalid pids limit: {spec.pids_limit}")
        ipaddress.IPv4Address(spec.first_ip)
        for network, ip in spec.extra_networks:
            _check(_NAME_RE, network, "network name")
            ipaddress.IPv4Address(ip)
        args = [
            "create",
            "--name",
            spec.name,
            "--hostname",
            spec.hostname,
            "--network",
            spec.first_network,
            "--ip",
            spec.first_ip,
            "--memory",
            spec.memory_limit,
            "--pids-limit",
            str(spec.pids_limit),
            *_label_args(spec.labels),
        ]
        for key in sorted(spec.env):
            _check(_ENV_KEY_RE, key, "environment variable name")
            args += ["--env", f"{key}={spec.env[key]}"]
        for volume in sorted(spec.named_volumes):
            _check(_NAME_RE, volume, "volume name")
            path = spec.named_volumes[volume]
            _check(_MOUNT_PATH_RE, path, "mount path")
            if ".." in path.split("/"):
                raise ValueError(f"invalid mount path: {path!r}")
            args += ["--volume", f"{volume}:{path}"]
        args.append(spec.image)
        return args

    def remove_target(self, container: str, *, on_log: OnLog) -> CommandResult:
        """``docker stop`` then ``docker rm`` (never ``rm -f``). A missing container is success."""
        _check(_NAME_RE, container, "container name")
        stop = self._cli.stream(["stop", container], step="remove_target", on_log=on_log)
        if stop.code != 0:
            if "no such container" in _text(stop):
                return CommandResult(code=0, lines=stop.lines)
            return stop
        removed = self._cli.stream(["rm", container], step="remove_target", on_log=on_log)
        lines = [*stop.lines, *removed.lines]
        if removed.code != 0 and "no such container" in _text(removed):
            return CommandResult(code=0, lines=lines)
        return CommandResult(code=removed.code, lines=lines)

    # -- volumes -----------------------------------------------------------

    def list_volumes(self, label_filters: Mapping[str, str]) -> list[str]:
        """Names of the managed volumes that match ``label_filters``, protected ones excluded."""
        if label_filters.get(LABEL_MANAGED) != MANAGED_TRUE:
            raise ValueError("list_volumes needs the filter sticks.managed=true")
        args = ["volume", "ls", "--quiet"]
        for key in sorted(label_filters):
            _check(_LABEL_KEY_RE, key, "label key")
            args += ["--filter", f"label={key}={label_filters[key]}"]
        code, out, err = self._cli.capture(args)
        if code != 0:
            raise DockerUnavailable(err.strip() or "docker volume ls failed")
        names = [line.strip() for line in out.splitlines() if line.strip()]
        return [name for name in names if name not in PROTECTED_VOLUMES]

    def remove_volume(self, name: str, *, on_log: OnLog) -> CommandResult:
        """Remove a volume labeled ``sticks.managed=true`` and ``sticks.run_id``; nothing else."""
        step = "remove_volume"
        _check(_NAME_RE, name, "volume name")
        if name in PROTECTED_VOLUMES:
            return _failure(step, on_log, f"refused: volume {name} is protected")
        try:
            code, out, err = self._cli.capture(
                ["volume", "inspect", "--format", "{{json .Labels}}", name]
            )
        except DockerUnavailable as exc:
            return _failure(step, on_log, f"cannot read volume {name}: {exc}")
        if code != 0:
            if "no such volume" in err.lower():
                return CommandResult(code=0, lines=[])
            return _failure(step, on_log, err.strip() or f"cannot read volume {name}")
        try:
            labels = json.loads(out.strip() or "null") or {}
        except ValueError:
            return _failure(step, on_log, f"refused: unreadable labels of volume {name}")
        if labels.get(LABEL_MANAGED) != MANAGED_TRUE or not labels.get(LABEL_RUN_ID):
            return _failure(step, on_log, f"refused: volume {name} is not a labeled lab volume")
        return self._cli.stream(["volume", "rm", name], step=step, on_log=on_log)


# ---------------------------------------------------------------------------
# LabNetworkManager (Docker CLI)
# ---------------------------------------------------------------------------


def _expected_gateway(subnet: ipaddress.IPv4Network) -> str:
    return str(subnet.network_address + 1)


def build_network_create_spec(
    plan: ApprovedNetworkPlan, lease: NetworkLease, campaign_id: int | str
) -> NetworkCreateSpec:
    """Build the spec from an ``ACTIVE`` lease and the matching ``NetworkSpec`` of ``plan``.

    The only way to obtain a :class:`NetworkCreateSpec`. Raises ``UnapprovedPlan`` when the plan
    is not an approved, sealed plan or the lease matches none of its networks.
    """
    network = _matching_network(plan, lease)
    return NetworkCreateSpec(
        name=lease.network_name,
        subnet=lease.subnet,
        gateway=lease.gateway,
        labels=target_network_label_set(lease.run_id, campaign_id, network.network_key),
    )


def _matching_network(plan: ApprovedNetworkPlan, lease: NetworkLease) -> NetworkSpec:
    if not isinstance(plan, ApprovedNetworkPlan) or not plan.verify_seal():
        raise UnapprovedPlan("network plan is not approved or its seal does not verify")
    if lease.state is not LeaseState.ACTIVE:
        raise UnapprovedPlan(f"lease of network {lease.network_key} is not active")
    network = next((n for n in plan.networks if n.network_key == lease.network_key), None)
    if network is None:
        raise UnapprovedPlan(f"network {lease.network_key!r} is not in the approved plan")
    if lease.network_name != target_network_name(lease.run_id, lease.network_key):
        raise UnapprovedPlan(f"lease name {lease.network_name!r} does not match its Run and key")
    subnet = lease.subnet
    if (
        subnet.prefixlen != TARGET_NETWORK_PREFIX
        or not subnet.subnet_of(TARGET_NETWORK_POOL)
        or any(subnet.overlaps(reserved) for reserved in RESERVED_SUBNETS)
        or lease.gateway != _expected_gateway(subnet)
    ):
        raise UnapprovedPlan(f"lease subnet {subnet} is not an allowed target network subnet")
    return network


def _check_spec_matches(
    plan: ApprovedNetworkPlan, lease: NetworkLease, spec: NetworkCreateSpec
) -> None:
    """Refuse a spec that differs from what the lease and the plan dictate."""
    network = _matching_network(plan, lease)
    labels = spec.labels
    campaign = labels.get("sticks.campaign_id", "")
    # Campaign ids are slugs (``campaigns.id`` is a string), not integers.
    if not _NAME_RE.match(campaign):
        raise UnapprovedPlan("network spec has no valid campaign label")
    expected = target_network_label_set(lease.run_id, campaign, network.network_key)
    if (
        spec.name != lease.network_name
        or spec.subnet != lease.subnet
        or spec.gateway != lease.gateway
        or dict(labels) != expected
    ):
        raise UnapprovedPlan(
            f"network spec {spec.name!r} does not match the active lease of {lease.network_key!r}"
        )


class DockerCliLabNetworkManager:
    """:class:`LabNetworkManager` over the ``docker`` CLI plus a read-only engine query."""

    def __init__(self, engine_query: DockerEngineQuery, *, docker_bin: str = "docker") -> None:
        self._cli = _DockerCli(docker_bin)
        self._query = engine_query

    def create(
        self,
        plan: ApprovedNetworkPlan,
        lease: NetworkLease,
        spec: NetworkCreateSpec,
        *,
        on_log: OnLog,
    ) -> CommandResult:
        """``docker network create --internal --subnet --gateway --label ...``.

        Raises ``UnapprovedPlan`` before any Docker call when the plan seal, the lease or the
        spec do not agree. An existing network is accepted only when it is a labeled,
        internal network of the same Run with the leased subnet.
        """
        _check_spec_matches(plan, lease, spec)
        args = [
            "network",
            "create",
            "--internal",
            "--subnet",
            str(spec.subnet),
            "--gateway",
            spec.gateway,
            *_label_args(spec.labels),
            spec.name,
        ]
        result = self._cli.stream(args, step="create_network", on_log=on_log)
        if not _already_exists(result):
            return result
        return self._accept_existing(spec, result, on_log)

    def _accept_existing(
        self, spec: NetworkCreateSpec, result: CommandResult, on_log: OnLog
    ) -> CommandResult:
        step = "create_network"
        try:
            live = self._query.inspect_network(spec.name)
        except (DockerUnavailable, DockerObjectNotFound) as exc:
            return _failure(step, on_log, f"cannot verify existing network {spec.name}: {exc}")
        same_run = live.labels.get(LABEL_RUN_ID) == spec.labels[LABEL_RUN_ID]
        managed = live.labels.get(LABEL_MANAGED) == MANAGED_TRUE
        same_subnet = _subnets_equal(live.subnets, (spec.subnet,))
        if managed and same_run and live.internal is True and same_subnet:
            return CommandResult(code=0, lines=list(result.lines))
        return _failure(
            step, on_log, f"network {spec.name} exists but is not the leased network of this Run"
        )

    def inspect(self, name: str) -> LiveNetworkState:
        return self._query.inspect_network(name)

    def attach_attacker(
        self, attacker: AttackerHost, spec: NetworkCreateSpec, *, on_log: OnLog
    ) -> CommandResult:
        """Attach Kali at host ``.20`` of the leased subnet. Caldera is never attached."""
        step = "attach_attacker"
        if attacker.target_side_host is None:
            return _failure(step, on_log, f"refused: {attacker.name} is never attached to targets")
        if spec.labels.get(LABEL_MANAGED) != MANAGED_TRUE:
            return _failure(step, on_log, "refused: network spec is not a managed lab network")
        ip = spec.subnet.network_address + attacker.target_side_host
        if ip not in spec.subnet:
            return _failure(step, on_log, f"address {ip} is outside {spec.subnet}")
        result = self._cli.stream(
            ["network", "connect", "--ip", str(ip), spec.name, attacker.container],
            step=step,
            on_log=on_log,
        )
        if result.code != 0 and "already exists in network" in _text(result):
            return CommandResult(code=0, lines=list(result.lines))
        return result

    def detach_attacker(self, attacker: AttackerHost, name: str, *, on_log: OnLog) -> CommandResult:
        step = "detach_attacker"
        if attacker.target_side_host is None:
            return _failure(step, on_log, f"refused: {attacker.name} is never attached to targets")
        _check(_NAME_RE, name, "network name")
        if name in (ATTACKER_PLANE_NETWORK, CALDERA_MGMT_NETWORK):
            return _failure(step, on_log, f"refused: {name} is not a target network")
        result = self._cli.stream(
            ["network", "disconnect", name, attacker.container], step=step, on_log=on_log
        )
        if result.code != 0 and "not connected" in _text(result):
            return CommandResult(code=0, lines=list(result.lines))
        return result

    def remove(self, name: str, *, run_id: int, on_log: OnLog) -> CommandResult:
        """Detach Kali, then ``docker network rm``. A missing network is success.

        Refuses the attacker plane, an unlabeled network and a network of another Run.
        """
        step = "remove_network"
        _check(_NAME_RE, name, "network name")
        if name in (ATTACKER_PLANE_NETWORK, CALDERA_MGMT_NETWORK):
            return _failure(step, on_log, f"refused: {name} is not a target network")
        try:
            live = self._query.inspect_network(name)
        except DockerObjectNotFound:
            return CommandResult(code=0, lines=[])
        except DockerUnavailable as exc:
            return _failure(step, on_log, f"cannot read network {name}: {exc}")
        if (
            live.labels.get(LABEL_MANAGED) != MANAGED_TRUE
            or live.labels.get(LABEL_RUN_ID) != str(run_id)
            or live.labels.get("sticks.role") != ROLE_TARGET_NETWORK
        ):
            return _failure(step, on_log, f"refused: {name} is not a network of run {run_id}")

        lines: list[LogLine] = []
        for attacker in FIXED_ATTACKERS:
            if attacker.target_side_host is None:
                continue
            detached = self.detach_attacker(attacker, name, on_log=on_log)
            lines.extend(detached.lines)
            if detached.code != 0 and "no such container" not in _text(detached):
                return CommandResult(code=detached.code, lines=lines)
        removed = self._cli.stream(["network", "rm", name], step=step, on_log=on_log)
        lines.extend(removed.lines)
        if removed.code != 0 and "not found" in _text(removed):
            return CommandResult(code=0, lines=lines)
        return CommandResult(code=removed.code, lines=lines)

    def remove_run_networks(self, run_id: int, *, on_log: OnLog) -> RemovalReport:
        """Remove every network labeled for ``run_id`` with role ``target_network``."""
        try:
            networks = self._query.list_networks(run_label_filters(run_id, ROLE_TARGET_NETWORK))
        except DockerUnavailable:
            return RemovalReport(readable=False)
        removed: list[str] = []
        failed: list[str] = []
        refused: list[str] = []
        for live in networks:
            if live.name in (ATTACKER_PLANE_NETWORK, CALDERA_MGMT_NETWORK):
                refused.append(live.name)
                continue
            result = self.remove(live.name, run_id=run_id, on_log=on_log)
            if result.code == 0:
                removed.append(live.name)
            elif "refused" in _text(result):
                refused.append(live.name)
            else:
                failed.append(live.name)
        return RemovalReport(tuple(removed), tuple(failed), tuple(refused))


def _subnets_equal(live: Sequence[str], expected: Sequence[ipaddress.IPv4Network]) -> bool:
    try:
        parsed = {ipaddress.ip_network(text, strict=False) for text in live}
    except ValueError:
        return False
    return parsed == set(expected)


# ---------------------------------------------------------------------------
# createTargetNetworks
# ---------------------------------------------------------------------------


class _Relocator(Protocol):
    def relocate(self, lease: NetworkLease) -> NetworkLease: ...


def create_target_networks(
    manager: LabNetworkManager,
    allocator: _Relocator,
    *,
    run_id: int,
    campaign_id: int | str,
    plan: ApprovedNetworkPlan,
    leases: Sequence[NetworkLease],
    kali: AttackerHost | None = None,
    on_log: OnLog,
    max_attempts: int | None = None,
) -> TargetNetworksResult:
    """Create every network of ``plan`` in canonical order, with rollback and relocation.

    On an overlap or conflict the lease is relocated (at most ``max_attempts`` times per
    network). On any other failure every network created by this call is removed (Kali
    detached first) and the result is ``ok=False``. The failed lease is not released here.
    """
    if not isinstance(plan, ApprovedNetworkPlan) or not plan.verify_seal():
        return TargetNetworksResult(False, failure="network plan is not approved")
    limit = max_attempts if max_attempts is not None else get_settings().max_allocation_attempts
    attacker = kali or next(h for h in FIXED_ATTACKERS if h.target_side_host is not None)
    by_key = {lease.network_key: lease for lease in leases}
    if len(by_key) != len(leases) or set(by_key) != {n.network_key for n in plan.networks}:
        return TargetNetworksResult(False, failure="leases do not match the networks of the plan")

    created: list[str] = []
    final: list[NetworkLease] = []

    def rollback(extra: str | None = None) -> None:
        names = [*created, *([extra] if extra else [])]
        for name in reversed(names):
            result = manager.remove(name, run_id=run_id, on_log=on_log)
            if result.code != 0:
                logger.warning("rollback could not remove network %s of run %s", name, run_id)

    for network in plan.networks:
        lease = by_key[network.network_key]
        attempts = 0
        while True:
            try:
                spec = build_network_create_spec(plan, lease, campaign_id)
                result = manager.create(plan, lease, spec, on_log=on_log)
            except UnapprovedPlan as exc:
                rollback()
                return TargetNetworksResult(
                    False, failure=f"create network {lease.network_name}: {exc}"
                )
            if result.code == 0:
                break
            if is_subnet_conflict(result) and attempts < limit:
                try:
                    lease = allocator.relocate(lease)
                except SubnetPoolExhausted as exc:
                    rollback()
                    return TargetNetworksResult(
                        False, failure=f"create network {lease.network_name}: {exc}"
                    )
                attempts += 1
                continue
            rollback()
            return TargetNetworksResult(False, failure=f"create network {lease.network_name}")

        try:
            live = manager.inspect(lease.network_name)
        except (DockerUnavailable, DockerObjectNotFound) as exc:
            rollback(lease.network_name)
            return TargetNetworksResult(
                False, failure=f"inspect network {lease.network_name}: {exc}"
            )
        if live.internal is not True or not _subnets_equal(live.subnets, (lease.subnet,)):
            rollback(lease.network_name)
            return TargetNetworksResult(
                False, failure=f"network {lease.network_name} is not internal or has another subnet"
            )
        if network.attacker_reachable:
            attached = manager.attach_attacker(attacker, spec, on_log=on_log)
            if attached.code != 0:
                rollback(lease.network_name)
                return TargetNetworksResult(
                    False, failure=f"attach {attacker.name} to {lease.network_name}"
                )
        created.append(lease.network_name)
        final.append(lease)
    return TargetNetworksResult(True, leases=tuple(final))

"""Preparation models and the deterministic decider (Decision F, Requirements 6 and 7).

The :class:`PreparationDecider` compares each ``Requirement`` of a ``TargetSpec`` with the
``ImageFacts`` of one resolved image and returns a :class:`PreparationDecision`:
``ready_as_is``, ``needs_preparation`` (with a :class:`PreparationPlan`) or ``cannot_satisfy``.

It is a pure function of one ``(spec, facts)`` pair: no I/O, no clock, no random source. Iterating
over several image candidates (``PREPARATION_MAX_CANDIDATES``) belongs to the caller.

Every step validates itself when it is built (Requirement 7.3): package names, file paths, file
content size (``PREPARATION_MAX_FILE_BYTES``) and start commands as argument lists. The decider
turns a validation error into ``cannot_satisfy`` (Requirement 7.4).
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import Mapping, Sequence
from datetime import date
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from app.core.config import get_settings
from app.services.environment.image_inspector import ImageFacts
from app.services.environment.target_plan import Requirement, TargetSpec

__all__ = [
    "FORBIDDEN_PATH_PREFIXES",
    "PACKAGE_NAME_PATTERN",
    "AvailableRelease",
    "InstallPackage",
    "InstallationPlanError",
    "PreparationDecider",
    "PreparationDecision",
    "PreparationPhase",
    "PreparationPlan",
    "PreparationStep",
    "RequirementEvidence",
    "RunSetupCommand",
    "StartService",
    "WriteFile",
    "build_installation_plan",
    "compute_preparation_plan_hash",
    "find_software_finding",
    "select_release",
]

# "=" allows the apt/apk version pin ``name=version``; names are shell-quoted when used.
PACKAGE_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9+._:~=-]{0,127}$"
FORBIDDEN_PATH_PREFIXES: tuple[str, ...] = ("/proc", "/sys", "/dev")

_PACKAGE_NAME_RE = re.compile(PACKAGE_NAME_PATTERN)
_MODE_RE = re.compile(r"^0?[0-7]{3,4}$")
_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MAX_PORT = 65535


class PreparationPhase(StrEnum):
    BAKE = "bake"  # docker build in the daemon build network, before the lab
    RUNTIME_ONLINE = "runtime_online"  # exec inside the egress window
    RUNTIME_OFFLINE = "runtime_offline"  # exec after egress loss is verified


Origin = Literal["rule", "agent_generated"]


# --------------------------------------------------------------------------------------
# Primitives
# --------------------------------------------------------------------------------------


class RunSetupCommand(BaseModel):
    kind: Literal["run_command"] = "run_command"
    phase: PreparationPhase
    command: str
    origin: Origin = "rule"
    model: str | None = None  # LLM that wrote the step when origin is agent_generated

    @field_validator("command")
    @classmethod
    def _command_not_blank(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("command must be a non-empty string without NUL")
        return value


class InstallPackage(BaseModel):
    kind: Literal["install_package"] = "install_package"
    packages: list[str] = Field(min_length=1)
    manager: Literal["auto", "apt", "apk", "dnf", "yum"] = "auto"
    phase: PreparationPhase = PreparationPhase.BAKE  # BAKE or RUNTIME_ONLINE only
    origin: Origin = "rule"
    model: str | None = None

    @field_validator("packages")
    @classmethod
    def _package_names(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _PACKAGE_NAME_RE.fullmatch(name):
                raise ValueError(f"invalid package name {name!r}")
        return value

    @field_validator("phase")
    @classmethod
    def _online_phase(cls, value: PreparationPhase) -> PreparationPhase:
        if value is PreparationPhase.RUNTIME_OFFLINE:
            raise ValueError("install_package needs network: phase must be bake or runtime_online")
        return value


class WriteFile(BaseModel):
    kind: Literal["write_file"] = "write_file"
    path: str  # absolute, normalized, no ".."
    content: str  # inline, size-limited
    mode: str = "0644"
    phase: PreparationPhase = PreparationPhase.BAKE
    origin: Origin = "rule"
    model: str | None = None

    @field_validator("path")
    @classmethod
    def _safe_path(cls, value: str) -> str:
        if "\x00" in value or not value.startswith("/"):
            raise ValueError(f"path must be absolute: {value!r}")
        if ".." in value.split("/"):
            raise ValueError(f"path must not contain '..': {value!r}")
        if posixpath.normpath(value) != value:
            raise ValueError(f"path must be normalized: {value!r}")
        for prefix in FORBIDDEN_PATH_PREFIXES:
            if value == prefix or value.startswith(prefix + "/"):
                raise ValueError(f"path must be outside {prefix}: {value!r}")
        return value

    @field_validator("content")
    @classmethod
    def _content_size(cls, value: str) -> str:
        limit = get_settings().preparation_max_file_bytes
        size = len(value.encode("utf-8"))
        if size > limit:
            raise ValueError(f"file content is {size} bytes, limit is {limit}")
        return value

    @field_validator("mode")
    @classmethod
    def _mode_octal(cls, value: str) -> str:
        if not _MODE_RE.fullmatch(value):
            raise ValueError(f"invalid file mode {value!r}")
        return value


class StartService(BaseModel):
    kind: Literal["start_service"] = "start_service"
    name: str
    start_command: list[str]  # argument list, never a shell string
    ports: list[int] = Field(default_factory=list)
    wait_for_port: int | None = None
    phase: PreparationPhase = PreparationPhase.RUNTIME_OFFLINE
    origin: Origin = "rule"
    model: str | None = None

    @field_validator("name")
    @classmethod
    def _service_name(cls, value: str) -> str:
        if not _SERVICE_NAME_RE.fullmatch(value):
            raise ValueError(f"invalid service name {value!r}")
        return value

    @field_validator("start_command")
    @classmethod
    def _argument_list(cls, value: list[str]) -> list[str]:
        if not value or not value[0].strip() or any("\x00" in arg for arg in value):
            raise ValueError("start_command must be a non-empty argument list without NUL")
        return value

    @field_validator("ports")
    @classmethod
    def _ports_in_range(cls, value: list[int]) -> list[int]:
        if any(not 1 <= p <= _MAX_PORT for p in value):
            raise ValueError("ports must be between 1 and 65535")
        return value

    @field_validator("wait_for_port")
    @classmethod
    def _wait_port_in_range(cls, value: int | None) -> int | None:
        if value is not None and not 1 <= value <= _MAX_PORT:
            raise ValueError("wait_for_port must be between 1 and 65535")
        return value


PreparationStep = Annotated[
    RunSetupCommand | InstallPackage | WriteFile | StartService,
    Field(discriminator="kind"),
]


# --------------------------------------------------------------------------------------
# Plan and decision
# --------------------------------------------------------------------------------------


def compute_preparation_plan_hash(
    role_key: str, base_image_digest: str, steps: list[PreparationStep]
) -> str:
    """SHA-256 of the canonical JSON of the role, base digest and steps."""
    payload = {
        "role_key": role_key,
        "base_image_digest": base_image_digest,
        "steps": [step.model_dump(mode="json") for step in steps],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class PreparationPlan(BaseModel):
    role_key: str
    base_image_digest: str
    steps: list[PreparationStep]
    plan_hash: str  # canonical hash, part of the Prepared_Image Build_Hash

    @classmethod
    def build(
        cls, role_key: str, base_image_digest: str, steps: list[PreparationStep]
    ) -> PreparationPlan:
        return cls(
            role_key=role_key,
            base_image_digest=base_image_digest,
            steps=steps,
            plan_hash=compute_preparation_plan_hash(role_key, base_image_digest, steps),
        )


class RequirementEvidence(BaseModel):
    requirement: Requirement
    satisfied: bool
    evidence: str  # "package nginx found in installed_packages", "port 80 in exposed_ports", ...


class PreparationDecision(BaseModel):
    outcome: Literal["ready_as_is", "needs_preparation", "cannot_satisfy"]
    evidence: list[RequirementEvidence]
    plan: PreparationPlan | None = None
    reasons: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------------------
# Decider
# --------------------------------------------------------------------------------------


class _CannotSatisfy(Exception):
    """A requirement has no valid step for this image."""


def _strip_arch(name: str) -> str:
    """``libc6:amd64`` -> ``libc6`` (dpkg multiarch suffix)."""
    return name.split(":", 1)[0]


def _has_package(name: str, facts: ImageFacts) -> bool:
    return any(p == name or _strip_arch(p) == name for p in facts.installed_packages)


def _parse_port(name: str) -> int | None:
    head = name.split("/", 1)[0].strip()
    if not head.isdigit():
        return None
    port = int(head)
    return port if 1 <= port <= _MAX_PORT else None


def _launched_names(facts: ImageFacts) -> set[str]:
    """Basenames of the executables the image entrypoint and command start."""
    tokens = [*(facts.entrypoint or []), *(facts.cmd or [])]
    return {posixpath.basename(t) for t in tokens if t}


class PreparationDecider:
    """Deterministic ``decide(spec, facts)`` of Decision F."""

    def decide(self, spec: TargetSpec, facts: ImageFacts) -> PreparationDecision:
        evidence: list[RequirementEvidence] = []
        steps: list[PreparationStep] = []
        pending_ports: list[int] = []

        for req in spec.requirements:
            ok, why = self._satisfied_by(req, facts)
            evidence.append(RequirementEvidence(requirement=req, satisfied=ok, evidence=why))
            if ok:
                continue
            try:
                if req.kind == "port":
                    port = _parse_port(req.name)
                    if port is None:
                        raise _CannotSatisfy(f"port requirement {req.name!r} is not a valid port")
                    pending_ports.append(port)
                    continue
                steps.extend(self._steps_for(req, facts, steps))
            except _CannotSatisfy as exc:
                return self._cannot_satisfy(evidence, str(exc))
            except ValidationError as exc:
                return self._cannot_satisfy(
                    evidence, f"step for {req.kind}:{req.name} failed validation: {_brief(exc)}"
                )

        try:
            self._attach_ports(pending_ports, steps)
        except _CannotSatisfy as exc:
            return self._cannot_satisfy(evidence, str(exc))
        except ValidationError as exc:
            return self._cannot_satisfy(evidence, f"service step failed validation: {_brief(exc)}")

        if not steps:
            return PreparationDecision(outcome="ready_as_is", evidence=evidence)
        try:
            plan = PreparationPlan.build(spec.role_key, facts.digest, steps)
        except ValidationError as exc:  # pragma: no cover - steps are already validated
            return self._cannot_satisfy(evidence, f"plan failed validation: {_brief(exc)}")
        return PreparationDecision(outcome="needs_preparation", evidence=evidence, plan=plan)

    # -- satisfiedBy ----------------------------------------------------------------

    @staticmethod
    def _satisfied_by(req: Requirement, facts: ImageFacts) -> tuple[bool, str]:
        name = req.name
        if req.kind == "package":
            if _has_package(name, facts):
                return True, f"package {name} found in installed_packages"
            return False, f"package {name} not in installed_packages"
        if req.kind == "binary":
            if name in facts.executables:
                return True, f"binary {name} found in executables"
            if _has_package(name, facts):
                return True, f"binary {name} provided by installed package {name}"
            return False, f"binary {name} not in executables or installed_packages"
        if req.kind == "port":
            port = _parse_port(name)
            if port is None:
                return False, f"port {name!r} is not a valid port"
            if port in facts.exposed_ports:
                return True, f"port {port} in exposed_ports"
            return False, f"port {port} not in exposed_ports"
        if req.kind == "service":
            if not _SERVICE_NAME_RE.fullmatch(name):
                # Free-text description (e.g. "HTTP service on an exposed port"): there is
                # no package or process to install or start, so it is not provable from
                # the image facts. Port requirements carry the checkable part.
                return True, f"descriptive service {name!r} has no installable unit; skipped"
            if name in _launched_names(facts):
                return True, f"service {name} started by the image entrypoint or command"
            return False, f"service {name} not started by the image entrypoint or command"
        # file: Image_Facts hold no file list, so a file is never provable from the facts.
        return False, f"file {name} cannot be verified from image facts"

    # -- stepFor --------------------------------------------------------------------

    @staticmethod
    def _install(names: list[str], facts: ImageFacts, why: str) -> InstallPackage:
        manager = facts.package_manager
        if manager is None or manager == "none":
            raise _CannotSatisfy(f"{why}: image has no known package manager")
        return InstallPackage(packages=names, manager=manager)

    def _steps_for(
        self, req: Requirement, facts: ImageFacts, planned: list[PreparationStep]
    ) -> list[PreparationStep]:
        name = req.name
        if req.kind in ("package", "binary"):
            # A missing binary is installed through the package of the same name.
            return [self._install([name], facts, f"{req.kind} {name} is missing")]
        if req.kind == "file":
            return [WriteFile(path=name, content="")]
        if req.kind == "service":
            steps: list[PreparationStep] = []
            already_planned = any(
                isinstance(s, InstallPackage) and name in s.packages for s in planned
            )
            if (
                not already_planned
                and name not in facts.executables
                and not _has_package(name, facts)
            ):
                steps.append(self._install([name], facts, f"service {name} is not installed"))
            steps.append(StartService(name=name, start_command=[name]))
            return steps
        raise _CannotSatisfy(f"requirement kind {req.kind!r} has no preparation primitive")

    @staticmethod
    def _attach_ports(pending: list[int], steps: list[PreparationStep]) -> None:
        """A missing port is opened by a StartService step of the same plan, else it fails."""
        for port in pending:
            index = next(
                (i for i, s in enumerate(steps) if isinstance(s, StartService)),
                None,
            )
            if index is None:
                raise _CannotSatisfy(
                    f"port {port} is not exposed and no service step can listen on it"
                )
            service = steps[index]
            if not isinstance(
                service, StartService
            ):  # pragma: no cover - index came from isinstance
                continue
            ports = sorted({*service.ports, port})
            steps[index] = StartService(
                name=service.name,
                start_command=service.start_command,
                ports=ports,
                wait_for_port=service.wait_for_port if service.wait_for_port else ports[0],
                phase=service.phase,
                origin=service.origin,
                model=service.model,
            )

    @staticmethod
    def _cannot_satisfy(evidence: list[RequirementEvidence], reason: str) -> PreparationDecision:
        return PreparationDecision(outcome="cannot_satisfy", evidence=evidence, reasons=[reason])


def _brief(exc: ValidationError) -> str:
    return "; ".join(str(e.get("msg", "")) for e in exc.errors())


# --------------------------------------------------------------------------------------
# Installation plan from an intel finding (campaign-intel-and-service-identity, Req. 5)
# --------------------------------------------------------------------------------------


class AvailableRelease(BaseModel):
    """One release of a software the package manager (or a source reference) can supply."""

    version: str
    released_on: date | None = None


class InstallationPlanError(Exception):
    """No installable release exists for the software (Requirement 5.3).

    The message names the software and the attempted version or version range.
    """

    def __init__(self, software: str, attempted: str, detail: str = "") -> None:
        self.software = software
        self.attempted = attempted
        message = f"no installable release of {software} for {attempted}"
        super().__init__(f"{message}: {detail}" if detail else message)


_VERSION_TOKEN_RE = re.compile(r"\d+|[A-Za-z]+")
_PINNABLE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._:~-]{0,63}$")


def _version_key(version: str) -> tuple[tuple[int, int, str], ...]:
    """Loose ordering key: numeric parts compare as numbers and sort after text parts."""
    return tuple(
        (1, int(tok), "") if tok.isdigit() else (0, 0, tok.lower())
        for tok in _VERSION_TOKEN_RE.findall(version)
    )


def _parse_iso_date(value: str | None) -> date | None:
    """The date for a full ISO ``YYYY-MM-DD`` string, else ``None`` (a version string)."""
    if not value or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _range_text(lower: str | None, upper: str | None, disclosure: date | None) -> str:
    text = f"versions {lower or '*'} to {upper or '*'}"
    return f"{text} (disclosure date {disclosure.isoformat()})" if disclosure else text


def find_software_finding(intel: Mapping[str, Any] | None, identity: str) -> dict[str, Any] | None:
    """The ``software`` entry of ``artifacts["intel"]`` whose identity matches, case-insensitive."""
    wanted = identity.strip().lower()
    if not wanted or not isinstance(intel, Mapping):
        return None
    for entry in intel.get("software") or []:
        if isinstance(entry, Mapping) and str(entry.get("identity", "")).strip().lower() == wanted:
            return dict(entry)
    return None


def select_release(
    software: Mapping[str, Any], releases: Sequence[AvailableRelease] | None
) -> str:
    """Version to install for one intel software entry.

    An exact version is pinned as is. For a version range the release nearest the end of the
    range (the disclosure date) is chosen, never the oldest: among the in-range releases dated
    at or before the disclosure date the latest one wins, else the highest version. Raises
    :class:`InstallationPlanError` when nothing qualifies.
    """
    identity = str(software.get("identity") or "").strip() or "unknown software"
    exact = software.get("exact_version")
    if isinstance(exact, str) and exact.strip():
        exact = exact.strip()
        if releases is not None and not any(r.version == exact for r in releases):
            raise InstallationPlanError(
                identity, f"version {exact}", "it is not among the available releases"
            )
        return exact

    raw_range = software.get("version_range")
    if not isinstance(raw_range, Mapping):
        raise InstallationPlanError(
            identity, "an unknown version", "the intel finding has neither a version nor a range"
        )
    lower = raw_range.get("lower") or None
    upper = raw_range.get("upper") or None
    disclosure = raw_range.get("disclosure_date")
    if isinstance(disclosure, str):
        try:
            disclosure = date.fromisoformat(disclosure)
        except ValueError:
            disclosure = None
    if not isinstance(disclosure, date):
        disclosure = None
    attempted = _range_text(lower, upper, disclosure)

    if not releases:
        raise InstallationPlanError(identity, attempted, "no available releases are known")
    # A bound may be a release date (disclosure-anchored fallback range) instead of a version.
    low_date = _parse_iso_date(lower)
    up_date = _parse_iso_date(upper)
    low_key = _version_key(lower) if lower and low_date is None else None
    up_key = _version_key(upper) if upper and up_date is None else None

    def _in_bounds(r: AvailableRelease) -> bool:
        if low_key is not None and _version_key(r.version) < low_key:
            return False
        if up_key is not None and _version_key(r.version) > up_key:
            return False
        if low_date is not None or up_date is not None:
            # A date bound cannot be checked against a release with no known date.
            if r.released_on is None:
                return False
            if low_date is not None and r.released_on < low_date:
                return False
            if up_date is not None and r.released_on > up_date:
                return False
        return disclosure is None or r.released_on is None or r.released_on <= disclosure

    in_range = [r for r in releases if _in_bounds(r)]
    if not in_range:
        raise InstallationPlanError(identity, attempted, "no available release lies in the range")
    dated = [r for r in in_range if r.released_on is not None]
    pool = dated or in_range
    best = max(
        pool,
        key=lambda r: (r.released_on or date.min, _version_key(r.version)),
    )
    return best.version


def _package_name(identity: str) -> str:
    name = re.sub(r"[^a-z0-9+.]+", "-", identity.strip().lower()).strip("-")
    return name or "unknown"


def build_installation_plan(
    *,
    role_key: str,
    base_image_digest: str,
    package_manager: str | None,
    software: Mapping[str, Any],
    releases: Sequence[AvailableRelease] | None,
    package_name: str | None = None,
    extra_packages: Sequence[str] = (),
    extra_steps: Sequence[PreparationStep] = (),
) -> tuple[PreparationPlan, str]:
    """Build the version-pinned install plan of one intel software entry.

    Returns ``(plan, selected_version)``. Raises :class:`InstallationPlanError` when no release
    qualifies or the version cannot be pinned for the image package manager (Req. 5.1 to 5.3).

    ``extra_packages`` are installed in the same step as the pinned package (Req. 8.1), and
    ``extra_steps`` (configuration, customization, bring-up) follow it. A bring-up step must
    name the port to verify, so a service is never treated as prepared unchecked (Req. 8.2).
    With neither argument the plan, and so its hash, is the same as before.
    """
    identity = str(software.get("identity") or "").strip() or "unknown software"
    version = select_release(software, releases)
    if package_manager not in ("apt", "apk", "dnf", "yum"):
        raise InstallationPlanError(
            identity, f"version {version}", "the image has no known package manager"
        )
    if not _PINNABLE_VERSION_RE.fullmatch(version):
        raise InstallationPlanError(identity, f"version {version}", "the version cannot be pinned")
    name = package_name or _package_name(identity)
    separator = "-" if package_manager in ("dnf", "yum") else "="
    for extra in extra_steps:
        if isinstance(extra, StartService) and extra.wait_for_port is None:
            raise InstallationPlanError(
                identity,
                f"version {version}",
                f"bring-up step {extra.name!r} names no port to verify",
            )
    packages = [f"{name}{separator}{version}"]
    packages.extend(p for p in dict.fromkeys(extra_packages) if p != name and p not in packages)
    try:
        step = InstallPackage(
            packages=packages,
            manager=package_manager,  # type: ignore[arg-type]
        )
        plan = PreparationPlan.build(role_key, base_image_digest, [step, *extra_steps])
    except ValidationError as exc:
        raise InstallationPlanError(identity, f"version {version}", _brief(exc)) from exc
    return plan, version

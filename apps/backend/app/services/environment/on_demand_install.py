"""On-demand install fallback of the environment phase (campaign-intel-and-service-identity).

The environment agent always tries the image catalog first. Only when the ``ImageResolver``
returns no candidate for a target does it install the campaign's vulnerable service on a
minimal base image, using the ``IntelFinding`` of the campaign. This module holds the pieces
that do not need the pipeline state: the base image constant, the release source that asks
the package manager inside the base image which versions it can install, and the parsers of
that output.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from typing import Any, Protocol

from pydantic import BaseModel, Field, ValidationError

from app.services.containment.docker_engine_query import DockerUnavailable
from app.services.environment.preparation import (
    AvailableRelease,
    PreparationPhase,
    PreparationStep,
    RunSetupCommand,
    StartService,
    WriteFile,
)
from app.services.environment.target_runtime import DEFAULT_TIMEOUT_SECONDS, _DockerCli

__all__ = [
    "ON_DEMAND_BASE_IMAGE",
    "PACKAGE_NAME_ANSWER_KEY",
    "PACKAGE_NAME_KIND",
    "PACKAGE_NAME_NEEDED_CAUSE",
    "PATH_CATALOG_IMAGE",
    "PATH_ON_DEMAND_INSTALL",
    "PREPARATION_PROCEDURE_ANSWER_KEY",
    "PREPARATION_PROCEDURE_KIND",
    "PREPARATION_PROCEDURE_NEEDED_CAUSE",
    "ConfigFile",
    "DockerCliReleaseSource",
    "PreparationProcedure",
    "ReleaseSource",
    "distribution_of",
    "is_usable_procedure",
    "is_valid_package_name",
    "lookup_package_name",
    "lookup_preparation_procedure",
    "normalize_identity",
    "package_name_ask",
    "parse_preparation_procedure",
    "parse_releases",
    "preparation_procedure_ask",
    "store_package_name",
    "store_preparation_procedure",
]

# Minimal Debian image with apt. The codebase has no other base image concept for targets.
ON_DEMAND_BASE_IMAGE = "debian:stable-slim"

# Values of the ``path`` field recorded in the Phase_Log ``image_path`` entry.
PATH_CATALOG_IMAGE = "catalog_image"
PATH_ON_DEMAND_INSTALL = "on_demand_install"

_PACKAGE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,63}$")
_LONG_LISTING_TIMEOUT = 300.0  # the package index update needs the network


#: Information need kind and the state artifact key of its answer (set by the intel phase).
PACKAGE_NAME_KIND = "package_name"
PACKAGE_NAME_ANSWER_KEY = "package_name_answer"
#: ``StepFailure.cause`` of a step that stopped to ask intel for a package name.
PACKAGE_NAME_NEEDED_CAUSE = "package_name_needed"

#: Same pattern for the preparation procedure (install, configure, start, verify) of a service.
PREPARATION_PROCEDURE_KIND = "preparation_procedure"
PREPARATION_PROCEDURE_ANSWER_KEY = "preparation_procedure_answer"
#: ``StepFailure.cause`` of a step that stopped to ask intel for a preparation procedure.
PREPARATION_PROCEDURE_NEEDED_CAUSE = "preparation_procedure_needed"

_DISTRIBUTION_BY_MANAGER = {"apt": "debian", "apk": "alpine", "dnf": "rhel", "yum": "rhel"}


def distribution_of(package_manager: str | None) -> str | None:
    """Distribution family of a detected package manager, ``None`` when unknown."""
    return _DISTRIBUTION_BY_MANAGER.get(package_manager or "")


def normalize_identity(identity: str) -> str:
    """Cache key form of a software identity (lower-case, stripped)."""
    return identity.strip().lower()


def package_name_ask(identity: str, distribution: str) -> str:
    """The ``ask`` text of the package name need, also the router loop guard key."""
    return f"Find the {distribution} package name of {identity}"


def preparation_procedure_ask(identity: str, distribution: str) -> str:
    """The ``ask`` text of the preparation procedure need, also the router loop guard key."""
    return f"Find how to install, configure, start and verify {identity} on {distribution}"


def is_usable_procedure(procedure: PreparationProcedure | None) -> bool:
    """True when the procedure carries something the plan can apply."""
    return procedure is not None and bool(
        procedure.packages
        or procedure.config_files
        or procedure.setup_commands
        or procedure.start_command
    )


def is_valid_package_name(name: object) -> bool:
    return isinstance(name, str) and bool(_PACKAGE_NAME_RE.fullmatch(name))


def _mapping_query(identity: str, distribution: str, version: str | None):
    from sqlalchemy import select

    from app.models.domain import PackageNameMapping

    query = select(PackageNameMapping).where(
        PackageNameMapping.software_identity == normalize_identity(identity),
        PackageNameMapping.distribution == distribution,
    )
    # NULL is distinct in the UNIQUE constraint, so the null case is matched explicitly.
    if version is None:
        return query.where(PackageNameMapping.version.is_(None))
    return query.where(PackageNameMapping.version == version)


def lookup_package_name(
    session: Any, identity: str, distribution: str, version: str | None
) -> str | None:
    """The cached package name of ``(identity, distribution, version)``, or ``None``."""
    row = session.scalars(_mapping_query(identity, distribution, version).limit(1)).first()
    return row.package_name if row is not None else None


def store_package_name(
    session: Any,
    identity: str,
    distribution: str,
    version: str | None,
    package_name: str,
    source: str | None,
) -> bool:
    """Cache a researched name. Explicit existence check first (a NULL version never conflicts).

    Returns ``True`` when a row was inserted. Does not commit.
    """
    from app.models.domain import PackageNameMapping

    if lookup_package_name(session, identity, distribution, version) is not None:
        return False
    session.add(
        PackageNameMapping(
            software_identity=normalize_identity(identity),
            distribution=distribution,
            version=version,
            package_name=package_name,
            source=source,
        )
    )
    session.flush()
    return True


def _procedure_query(identity: str, distribution: str, version: str | None):
    from sqlalchemy import select

    from app.models.domain import PreparationProcedureMapping as Mapping

    query = select(Mapping).where(
        Mapping.software_identity == normalize_identity(identity),
        Mapping.distribution == distribution,
    )
    # NULL is distinct in the UNIQUE constraint, so the null case is matched explicitly.
    if version is None:
        return query.where(Mapping.version.is_(None))
    return query.where(Mapping.version == version)


def lookup_preparation_procedure(
    session: Any, identity: str, distribution: str, version: str | None
) -> PreparationProcedure | None:
    """The cached procedure of ``(identity, distribution, version)``, or ``None``.

    A stored row that no longer validates counts as a miss.
    """
    row = session.scalars(_procedure_query(identity, distribution, version).limit(1)).first()
    if row is None:
        return None
    try:
        return parse_preparation_procedure(row.procedure)
    except ValueError:
        return None


def store_preparation_procedure(
    session: Any,
    identity: str,
    distribution: str,
    version: str | None,
    procedure: PreparationProcedure,
    source: str | None,
) -> bool:
    """Cache a researched procedure. Explicit existence check first (NULL version never conflicts).

    Returns ``True`` when a row was inserted. Does not commit.
    """
    from app.models.domain import PreparationProcedureMapping

    existing = session.scalars(_procedure_query(identity, distribution, version).limit(1)).first()
    if existing is not None:
        return False
    session.add(
        PreparationProcedureMapping(
            software_identity=normalize_identity(identity),
            distribution=distribution,
            version=version,
            procedure=procedure.model_dump(mode="json"),
            source=source,
        )
    )
    session.flush()
    return True


class ConfigFile(BaseModel):
    """A file written into the image: configuration or customized code/content."""

    path: str
    content: str
    mode: str = "0644"


class PreparationProcedure(BaseModel):
    """What an on-demand service needs beyond its main package (Req. 8.1).

    ``packages`` are installed with the main package. ``config_files`` are baked into the
    image, ``setup_commands`` run at bake time after the files, and ``start_command`` brings
    the service up at runtime. ``expected_port`` is required with a start command: the
    service must answer on it before the target counts as prepared (Req. 8.2).
    """

    packages: list[str] = Field(default_factory=list)
    config_files: list[ConfigFile] = Field(default_factory=list)
    setup_commands: list[str] = Field(default_factory=list)
    start_command: list[str] = Field(default_factory=list)
    service_name: str | None = None
    expected_port: int | None = None

    def steps(self, default_service_name: str) -> list[PreparationStep]:
        """The ordered extra steps. Raises ``ValueError`` or ``ValidationError`` when invalid."""
        steps: list[PreparationStep] = [
            WriteFile(path=f.path, content=f.content, mode=f.mode, origin="agent_generated")
            for f in self.config_files
        ]
        steps.extend(
            RunSetupCommand(
                phase=PreparationPhase.BAKE, command=command, origin="agent_generated"
            )
            for command in self.setup_commands
        )
        if self.start_command:
            if self.expected_port is None:
                raise ValueError("a start command needs the expected port to verify")
            steps.append(
                StartService(
                    name=self.service_name or default_service_name,
                    start_command=self.start_command,
                    ports=[self.expected_port],
                    wait_for_port=self.expected_port,
                    origin="agent_generated",
                )
            )
        return steps


def parse_preparation_procedure(raw: object) -> PreparationProcedure | None:
    """The procedure carried by an intel software entry, ``None`` when it has none.

    Raises ``ValueError`` when the entry carries a procedure that is malformed.
    """
    if not raw:
        return None
    try:
        return PreparationProcedure.model_validate(raw)
    except ValidationError as exc:
        raise ValueError("; ".join(str(e.get("msg", "")) for e in exc.errors())) from exc


class ReleaseSource(Protocol):
    """Lists the releases of one package that a package manager can install."""

    def list_releases(
        self, image: str, package_manager: str, package: str
    ) -> list[AvailableRelease]:
        """Empty when the versions cannot be listed (the caller fails the target closed)."""
        ...


def parse_releases(package_manager: str, package: str, output: str) -> list[AvailableRelease]:
    """Releases in the listing output of ``package_manager``. Dates are not known here."""
    versions: list[str] = []
    for raw in output.splitlines():
        line = raw.strip()
        version: str | None = None
        if package_manager == "apt":  # apt-cache madison: "pkg | 1.2-3 | http://... Packages"
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 3 and parts[0] == package:
                version = parts[1]
        elif package_manager == "apk":  # apk list -a: "pkg-1.2.3-r0 x86_64 {origin} (lic)"
            first = line.split(" ", 1)[0]
            if first.startswith(f"{package}-"):
                version = first[len(package) + 1 :]
        elif package_manager in ("dnf", "yum"):  # "pkg.x86_64   1.2.3-1.el9   repo"
            parts = line.split()
            if len(parts) >= 3 and parts[0].rsplit(".", 1)[0] == package:
                version = parts[1]
        if version and version not in versions:
            versions.append(version)
    return [AvailableRelease(version=v) for v in versions]


def _listing_script(package_manager: str, package: str) -> str | None:
    name = shlex.quote(package)
    if package_manager == "apt":
        return f"apt-get update -qq >/dev/null 2>&1; apt-cache madison {name}"
    if package_manager == "apk":
        return f"apk update -q >/dev/null 2>&1; apk list -a {name}"
    if package_manager in ("dnf", "yum"):
        return f"{package_manager} --showduplicates list {name}"
    return None


class DockerCliReleaseSource:
    """Runs the package manager listing in a throwaway container of the base image."""

    def __init__(self, *, docker_bin: str = "docker") -> None:
        self._cli = _DockerCli(docker_bin)

    def list_releases(
        self, image: str, package_manager: str, package: str
    ) -> list[AvailableRelease]:
        script = _listing_script(package_manager, package)
        if script is None or not _PACKAGE_NAME_RE.fullmatch(package):
            return []
        args: Sequence[str] = ["run", "--rm", "--entrypoint", "sh", image, "-c", script]
        try:
            code, out, _ = self._cli.capture(
                args, timeout=max(DEFAULT_TIMEOUT_SECONDS, _LONG_LISTING_TIMEOUT)
            )
        except DockerUnavailable:
            return []
        if code != 0:
            return []
        return parse_releases(package_manager, package, out)

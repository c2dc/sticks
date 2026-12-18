"""ImageInspector: Image_Facts of a resolved image (Decision F, Requirement 6).

The inspector builds :class:`ImageFacts` for one image digest in two steps:

1. ``docker image inspect`` reads the image configuration (exposed ports,
   entrypoint, command, user, environment variable *names*, labels). Environment
   variable values are dropped at parse time and never stored or logged.
2. One throw-away introspection container runs the fixed :data:`PROBE_SCRIPT`
   to detect the OS family, the package manager, the installed package names and
   which executables of :data:`PROBE_EXECUTABLES` exist. The container runs with
   no network, no capabilities, a read-only root file system, memory and process
   limits, a wall-clock timeout and automatic removal.

Facts are cached in the ``image_facts`` table by digest and
:data:`INTROSPECTION_VERSION`. A cached row with the same digest and version is
reused without starting any container. If the introspection container fails or
times out, the config-only facts are returned and **not** cached, so the decider
sees unknown (empty) package data and treats those requirements as unsatisfied.

Docker is driven through the CLI with argument lists (no shell). The runner is
injectable so importing this module needs no daemon.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import subprocess
import uuid
from collections.abc import Callable
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.models.domain import ImageFacts as ImageFactsRow
from app.services.environment.compose_executor import LogLine

logger = logging.getLogger(__name__)

#: Bump when the probe script or the facts shape changes, to invalidate the cache.
INTROSPECTION_VERSION = 1

#: Step name used on the Phase_Log lines emitted by the inspector.
INSPECT_STEP = "inspect_image"

#: Fixed list of executables the probe looks for on the image PATH.
PROBE_EXECUTABLES: tuple[str, ...] = (
    "sh",
    "bash",
    "curl",
    "wget",
    "python3",
    "python",
    "perl",
    "php",
    "ruby",
    "node",
    "java",
    "nc",
    "ncat",
    "ssh",
    "sshd",
    "nginx",
    "apache2",
    "httpd",
    "mysql",
    "mysqld",
    "mariadb",
    "mariadbd",
    "psql",
    "postgres",
    "redis-server",
    "smbd",
    "vsftpd",
    "proftpd",
    "sudo",
    "gcc",
    "make",
    "tar",
    "unzip",
    "base64",
    "find",
    "apt-get",
    "apk",
    "dnf",
    "yum",
)

# The probe prints one tagged record per line: ``OSID=``, ``OSLIKE=``, ``PM=``,
# ``PKG=`` and ``EXE=``. It only reads the file system and writes nothing, so it
# works with a read-only root. It sticks to POSIX sh (busybox and dash friendly)
# and parses /etc/os-release with sed instead of sourcing it.
PROBE_SCRIPT = """\
osr=/etc/os-release
[ -r "$osr" ] || osr=/usr/lib/os-release
if [ -r "$osr" ]; then
  echo "OSID=$(sed -n 's/^ID=//p' "$osr" | head -n 1 | tr -d '"')"
  echo "OSLIKE=$(sed -n 's/^ID_LIKE=//p' "$osr" | head -n 1 | tr -d '"')"
fi
if command -v dpkg-query >/dev/null 2>&1; then
  echo "PM=apt"
  dpkg-query -W -f='PKG=${binary:Package}\\n' 2>/dev/null
elif command -v apk >/dev/null 2>&1; then
  echo "PM=apk"
  apk info 2>/dev/null | sed 's/^/PKG=/'
elif command -v rpm >/dev/null 2>&1; then
  if command -v dnf >/dev/null 2>&1; then echo "PM=dnf"; else echo "PM=yum"; fi
  rpm -qa --qf 'PKG=%{NAME}\\n' 2>/dev/null
else
  echo "PM=none"
fi
for exe in __EXECUTABLES__; do
  if command -v "$exe" >/dev/null 2>&1; then echo "EXE=$exe"; fi
done
""".replace("__EXECUTABLES__", " ".join(PROBE_EXECUTABLES))

#: Hard limits of the introspection container.
INTROSPECTION_MEMORY_LIMIT = "256m"
INTROSPECTION_PIDS_LIMIT = 128

#: Cap on the probe output kept in memory (characters).
_MAX_PROBE_OUTPUT_CHARS = 2_000_000

PackageManager = Literal["apt", "apk", "dnf", "yum", "none"]

_RHEL_IDS = frozenset(
    {"rhel", "centos", "fedora", "rocky", "almalinux", "amzn", "ol", "oraclelinux"}
)
_DEBIAN_IDS = frozenset({"debian", "ubuntu", "kali", "linuxmint", "raspbian"})


class ImageInspectionError(RuntimeError):
    """The image configuration could not be read (nothing usable to return)."""


class ImageFacts(BaseModel):
    """What an image contains, by digest. Names only, never environment values."""

    digest: str
    os_family: str | None = None
    package_manager: PackageManager | None = None
    installed_packages: list[str] = Field(default_factory=list)
    executables: list[str] = Field(default_factory=list)
    exposed_ports: list[int] = Field(default_factory=list)
    entrypoint: list[str] | None = None
    cmd: list[str] | None = None
    user: str | None = None
    env_names: list[str] = Field(default_factory=list)
    labels: dict[str, str] = Field(default_factory=dict)
    introspection_version: int = INTROSPECTION_VERSION
    introspected_at: dt.datetime


@runtime_checkable
class ImageInspector(Protocol):
    """Produce :class:`ImageFacts` for one image digest."""

    def inspect(self, image_digest: str, *, on_log: Callable[[LogLine], None]) -> ImageFacts: ...


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def _utcnow() -> dt.datetime:
    """Naive UTC now, matching the model column convention."""
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _as_str_list(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return [str(item) for item in value]


def parse_image_config(digest: str, inspect_json: str) -> ImageFacts:
    """Build config-only facts from ``docker image inspect`` output.

    Environment variable values are discarded here: only the names survive.
    """
    try:
        payload = json.loads(inspect_json)
        config = payload[0].get("Config") or {}
    except (ValueError, IndexError, AttributeError, TypeError) as exc:
        raise ImageInspectionError(f"unreadable image inspect output for {digest}") from exc

    ports: set[int] = set()
    for key in config.get("ExposedPorts") or {}:
        head = str(key).split("/", 1)[0]
        if head.isdigit():
            ports.add(int(head))

    env_names: list[str] = []
    for entry in config.get("Env") or []:
        name = str(entry).split("=", 1)[0]
        if name and name not in env_names:
            env_names.append(name)

    labels = {str(k): str(v) for k, v in (config.get("Labels") or {}).items()}
    return ImageFacts(
        digest=digest,
        exposed_ports=sorted(ports),
        entrypoint=_as_str_list(config.get("Entrypoint")),
        cmd=_as_str_list(config.get("Cmd")),
        user=(config.get("User") or None),
        env_names=env_names,
        labels=labels,
        introspected_at=_utcnow(),
    )


def _os_family(os_id: str, os_like: str, package_manager: str | None) -> str | None:
    tokens = [t for t in (os_id.lower(), *os_like.lower().split()) if t]
    for candidate in tokens:
        if candidate in _DEBIAN_IDS:
            return "debian"
        if candidate == "alpine":
            return "alpine"
        if candidate in _RHEL_IDS:
            return "rhel"
    if tokens:
        return tokens[0]
    return {"apt": "debian", "apk": "alpine", "dnf": "rhel", "yum": "rhel"}.get(
        package_manager or ""
    )


def parse_probe_output(output: str) -> dict[str, Any]:
    """Parse the tagged probe output into facts fields."""
    os_id = ""
    os_like = ""
    package_manager: str | None = None
    packages: list[str] = []
    executables: list[str] = []
    known = set(PROBE_EXECUTABLES)
    for raw in output.splitlines():
        line = raw.strip()
        tag, sep, value = line.partition("=")
        if not sep or (not value and tag not in {"OSID", "OSLIKE"}):
            continue
        if tag == "OSID":
            os_id = value
        elif tag == "OSLIKE":
            os_like = value
        elif tag == "PM" and value in {"apt", "apk", "dnf", "yum", "none"}:
            package_manager = value
        elif tag == "PKG" and value not in packages:
            packages.append(value)
        elif tag == "EXE" and value in known and value not in executables:
            executables.append(value)
    return {
        "os_family": _os_family(os_id, os_like, package_manager),
        "package_manager": package_manager,
        "installed_packages": sorted(packages),
        "executables": executables,
    }


class DockerImageInspector:
    """Production :class:`ImageInspector` driving the ``docker`` CLI.

    Args:
        session: Session used for the ``image_facts`` cache. The inspector does
            not open, commit or close it; it only flushes.
        settings: Backend settings (introspection timeout). Defaults to the cached
            application settings.
        runner: ``subprocess.run`` compatible callable, injectable for tests.
        docker_binary: Docker CLI executable.
    """

    def __init__(
        self,
        session: Session,
        settings: Settings | None = None,
        *,
        runner: Runner | None = None,
        docker_binary: str = "docker",
    ) -> None:
        self._session = session
        self._settings = settings or get_settings()
        self._run: Runner = runner or subprocess.run
        self._docker = docker_binary

    def inspect(self, image_digest: str, *, on_log: Callable[[LogLine], None]) -> ImageFacts:
        """Return the facts of ``image_digest``, from cache when possible."""
        cached = self._load_cached(image_digest)
        if cached is not None:
            on_log(LogLine(INSPECT_STEP, "info", f"image facts reused from cache: {image_digest}"))
            return cached

        facts = self._read_config(image_digest, on_log)
        probe = self._introspect(image_digest, on_log)
        if probe is None:
            on_log(
                LogLine(
                    INSPECT_STEP,
                    "info",
                    "introspection unavailable; facts hold the image config only and are not cached",
                )
            )
            return facts

        facts = facts.model_copy(update={**probe, "introspected_at": _utcnow()})
        self._store(facts)
        on_log(
            LogLine(
                INSPECT_STEP,
                "info",
                f"image introspected: os={facts.os_family} pm={facts.package_manager} "
                f"packages={len(facts.installed_packages)} executables={len(facts.executables)}",
            )
        )
        return facts

    # -- cache ----------------------------------------------------------------

    def _load_cached(self, digest: str) -> ImageFacts | None:
        row = self._session.get(ImageFactsRow, digest)
        if row is None or row.introspection_version != INTROSPECTION_VERSION:
            return None
        try:
            return ImageFacts.model_validate(row.facts)
        except ValueError:
            return None

    def _store(self, facts: ImageFacts) -> None:
        data = facts.model_dump(mode="json")
        row = self._session.get(ImageFactsRow, facts.digest)
        if row is None:
            row = ImageFactsRow(
                digest=facts.digest,
                facts=data,
                introspection_version=facts.introspection_version,
                introspected_at=facts.introspected_at,
            )
            self._session.add(row)
        else:
            row.facts = data
            row.introspection_version = facts.introspection_version
            row.introspected_at = facts.introspected_at
        self._session.flush()

    # -- docker ---------------------------------------------------------------

    def _read_config(self, digest: str, on_log: Callable[[LogLine], None]) -> ImageFacts:
        cmd = [self._docker, "image", "inspect", digest]
        on_log(LogLine(INSPECT_STEP, "comando", " ".join(cmd)))
        try:
            result = self._run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self._settings.image_introspection_timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ImageInspectionError(f"docker image inspect failed for {digest}: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stderr or "").strip().splitlines()[-1:] or [""]
            raise ImageInspectionError(f"docker image inspect failed for {digest}: {detail[0]}")
        return parse_image_config(digest, result.stdout)

    def _introspect(self, digest: str, on_log: Callable[[LogLine], None]) -> dict[str, Any] | None:
        name = f"sticks-introspect-{uuid.uuid4().hex[:12]}"
        cmd = [
            self._docker,
            "run",
            "--rm",
            "--name",
            name,
            "--pull",
            "never",
            "--network",
            "none",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--read-only",
            "--memory",
            INTROSPECTION_MEMORY_LIMIT,
            "--pids-limit",
            str(INTROSPECTION_PIDS_LIMIT),
            "--entrypoint",
            "sh",
            digest,
            "-c",
            PROBE_SCRIPT,
        ]
        on_log(LogLine(INSPECT_STEP, "comando", f"docker run --rm --network none ... {digest}"))
        try:
            result = self._run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self._settings.image_introspection_timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            on_log(LogLine(INSPECT_STEP, "stderr", "introspection timed out"))
            self._force_remove(name)
            return None
        except (OSError, subprocess.SubprocessError) as exc:
            on_log(LogLine(INSPECT_STEP, "stderr", f"introspection failed to start: {exc}"))
            self._force_remove(name)
            return None

        if result.returncode != 0:
            tail = (result.stderr or "").strip().splitlines()[-1:] or [""]
            on_log(
                LogLine(
                    INSPECT_STEP, "stderr", f"introspection exited {result.returncode}: {tail[0]}"
                )
            )
            return None
        parsed = parse_probe_output((result.stdout or "")[:_MAX_PROBE_OUTPUT_CHARS])
        if parsed["package_manager"] is None:
            on_log(LogLine(INSPECT_STEP, "stderr", "introspection produced no package manager"))
            return None
        return parsed

    def _force_remove(self, name: str) -> None:
        """Best-effort removal of a container left behind by a timeout."""
        try:
            self._run(
                [self._docker, "rm", "-f", name],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            logger.warning("could not remove introspection container %s", name)


__all__ = [
    "INTROSPECTION_VERSION",
    "PROBE_EXECUTABLES",
    "PROBE_SCRIPT",
    "DockerImageInspector",
    "ImageFacts",
    "ImageInspectionError",
    "ImageInspector",
    "parse_image_config",
    "parse_probe_output",
]

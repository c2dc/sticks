"""Read-only Docker Engine query used by the safety layer (dynamic target provisioning).

The Safety_Gate, the isolation inspector and the allocators read the *live* Docker
state through the :class:`DockerEngineQuery` protocol. It sits next to
``isolation.py`` because both are the same concern (reading the Engine to decide
containment) and ``isolation.py`` needs :class:`DockerUnavailable`.

Fail-closed contract
--------------------
Every method raises :class:`DockerObjectNotFound` (the object does not exist) or
:class:`DockerUnavailable` (daemon unreachable, timeout, API error, unreadable
payload). No method returns partial data silently: a read that cannot be
completed raises instead of omitting items or guessing a value.

Read-only guarantee
-------------------
The SDK implementation only calls ``containers.list/get`` and
``networks.list/get``. It never starts, stops, creates or modifies anything. The
``docker`` package is imported lazily so this module imports without Docker.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol


class DockerUnavailable(RuntimeError):
    """The Docker Engine could not be read: unreachable, timeout or API error."""


class DockerObjectNotFound(LookupError):
    """The requested container or network does not exist in the Docker Engine."""


# ---------------------------------------------------------------------------
# Plain data carriers (live state)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NetworkAttachment:
    """One network a container is attached to, as read live from the Engine."""

    network_name: str
    network_id: str
    ip: str | None
    internal: bool | None  # None: could not be read
    subnets: tuple[str, ...]


@dataclass(frozen=True)
class LiveTargetState:
    """Live state of one container."""

    container_id: str
    name: str
    labels: Mapping[str, str]
    running: bool
    networks: tuple[NetworkAttachment, ...]
    dns: tuple[str, ...]


@dataclass(frozen=True)
class NetworkMember:
    """One container attached to a network."""

    container_id: str
    name: str
    labels: Mapping[str, str] = field(default_factory=dict)
    ip: str | None = None


@dataclass(frozen=True)
class LiveNetworkState:
    """Live state of one Docker network."""

    name: str
    network_id: str
    labels: Mapping[str, str]
    internal: bool | None  # None: could not be read
    subnets: tuple[str, ...]


class DockerEngineQuery(Protocol):
    """Read-only view of the Docker Engine.

    Every method raises :class:`DockerUnavailable` or :class:`DockerObjectNotFound`
    and never returns partial data silently.
    """

    def list_containers(self, label_filters: Mapping[str, str]) -> list[LiveTargetState]: ...

    def inspect_container(self, ref: str) -> LiveTargetState: ...

    def list_network_members(self, network: str) -> tuple[list[NetworkMember], bool | None]: ...

    def inspect_network_internal(self, network: str) -> bool: ...

    def inspect_network(self, network: str) -> LiveNetworkState: ...

    def list_networks(self, label_filters: Mapping[str, str]) -> list[LiveNetworkState]: ...

    def list_subnets_in_use(self) -> set[str]: ...


# ---------------------------------------------------------------------------
# Error translation + payload parsing
# ---------------------------------------------------------------------------


@contextmanager
def translate_docker_errors(what: str) -> Iterator[None]:
    """Map SDK errors: ``docker.errors.NotFound`` -> not found, anything else -> unavailable."""
    try:
        yield
    except (DockerUnavailable, DockerObjectNotFound):
        raise
    except Exception as exc:
        try:
            from docker.errors import NotFound
        except ImportError:  # pragma: no cover - dependency is declared
            NotFound = ()  # type: ignore[assignment,misc]
        if NotFound and isinstance(exc, NotFound):
            raise DockerObjectNotFound(what) from exc
        raise DockerUnavailable(f"docker engine could not be read ({what}): {exc}") from exc


def _label_filter_list(label_filters: Mapping[str, str]) -> list[str]:
    return [f"{key}={value}" if value != "" else key for key, value in label_filters.items()]


def _subnets_of(attrs: Mapping[str, Any]) -> tuple[str, ...]:
    config = (attrs.get("IPAM") or {}).get("Config") or []
    return tuple(
        str(cfg["Subnet"]) for cfg in config if isinstance(cfg, dict) and cfg.get("Subnet")
    )


def _bare_ip(value: object) -> str | None:
    """``"10.0.0.2/24"`` -> ``"10.0.0.2"``; empty -> ``None``."""
    text = str(value or "").split("/", 1)[0]
    return text or None


class DockerSdkEngineQuery:
    """Production :class:`DockerEngineQuery` backed by the ``docker`` SDK (read-only)."""

    def __init__(self, client: Any) -> None:
        self._client = client

    @classmethod
    def from_env(cls, timeout: float | None = None) -> DockerSdkEngineQuery:
        """Build from the ambient Docker environment; raises :class:`DockerUnavailable`."""
        with translate_docker_errors("docker client"):
            import docker  # lazy: keep the module importable without docker

            client = docker.from_env(timeout=timeout) if timeout else docker.from_env()
        return cls(client)

    # -- networks ---------------------------------------------------------

    def _network_attrs(self, network: str) -> dict[str, Any]:
        with translate_docker_errors(f"network {network}"):
            return dict(self._client.networks.get(network).attrs or {})

    @staticmethod
    def _to_network_state(attrs: Mapping[str, Any]) -> LiveNetworkState:
        internal = attrs.get("Internal")
        return LiveNetworkState(
            name=str(attrs.get("Name", "")),
            network_id=str(attrs.get("Id", "")),
            labels=dict(attrs.get("Labels") or {}),
            internal=bool(internal) if internal is not None else None,
            subnets=_subnets_of(attrs),
        )

    def inspect_network(self, network: str) -> LiveNetworkState:
        return self._to_network_state(self._network_attrs(network))

    def inspect_network_internal(self, network: str) -> bool:
        internal = self._network_attrs(network).get("Internal")
        if internal is None:
            raise DockerUnavailable(f"network {network}: Internal flag not reported")
        return bool(internal)

    def list_networks(self, label_filters: Mapping[str, str]) -> list[LiveNetworkState]:
        with translate_docker_errors("network list"):
            filters = {"label": _label_filter_list(label_filters)} if label_filters else None
            networks = self._client.networks.list(filters=filters, greedy=True)
            return [self._to_network_state(dict(n.attrs or {})) for n in networks]

    def list_subnets_in_use(self) -> set[str]:
        with translate_docker_errors("network list"):
            networks = self._client.networks.list(greedy=True)
            subnets: set[str] = set()
            for net in networks:
                subnets.update(_subnets_of(dict(net.attrs or {})))
            return subnets

    def list_network_members(self, network: str) -> tuple[list[NetworkMember], bool | None]:
        attrs = self._network_attrs(network)
        internal = attrs.get("Internal")
        members: list[NetworkMember] = []
        for container_id, entry in (attrs.get("Containers") or {}).items():
            entry = entry or {}
            with translate_docker_errors(f"container {container_id}"):
                labels = dict(self._client.containers.get(container_id).labels or {})
            members.append(
                NetworkMember(
                    container_id=str(container_id),
                    name=str(entry.get("Name", "")),
                    labels=labels,
                    ip=_bare_ip(entry.get("IPv4Address")),
                )
            )
        return members, (bool(internal) if internal is not None else None)

    # -- containers -------------------------------------------------------

    def _to_target_state(self, attrs: Mapping[str, Any]) -> LiveTargetState:
        networks_raw = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
        attachments: list[NetworkAttachment] = []
        for name, entry in networks_raw.items():
            entry = entry or {}
            net_attrs = self._network_attrs(str(entry.get("NetworkID") or name))
            attachments.append(
                NetworkAttachment(
                    network_name=str(name),
                    network_id=str(entry.get("NetworkID", "")),
                    ip=_bare_ip(entry.get("IPAddress")),
                    internal=(
                        bool(net_attrs["Internal"])
                        if net_attrs.get("Internal") is not None
                        else None
                    ),
                    subnets=_subnets_of(net_attrs),
                )
            )
        config = attrs.get("Config") or {}
        host_config = attrs.get("HostConfig") or {}
        return LiveTargetState(
            container_id=str(attrs.get("Id", "")),
            name=str(attrs.get("Name", "")).lstrip("/"),
            labels=dict(config.get("Labels") or {}),
            running=bool((attrs.get("State") or {}).get("Running", False)),
            networks=tuple(attachments),
            dns=tuple(host_config.get("Dns") or []),
        )

    def inspect_container(self, ref: str) -> LiveTargetState:
        with translate_docker_errors(f"container {ref}"):
            attrs = dict(self._client.containers.get(ref).attrs or {})
        return self._to_target_state(attrs)

    def list_containers(self, label_filters: Mapping[str, str]) -> list[LiveTargetState]:
        with translate_docker_errors("container list"):
            filters = {"label": _label_filter_list(label_filters)} if label_filters else None
            containers = self._client.containers.list(all=True, filters=filters)
            attrs_list = [dict(c.attrs or {}) for c in containers]
        return [self._to_target_state(attrs) for attrs in attrs_list]

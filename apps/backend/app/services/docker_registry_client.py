"""Read-only Docker Hub registry client that resolves the ports an image exposes.

Flow: pull token, manifest (or index), linux/amd64 manifest, config blob,
``config.ExposedPorts``. Only the config blob is read, never image layers.

Security rules:
- every response body is capped at 1 MiB;
- a redirect to another host drops the ``Authorization`` header, so the pull
  token never reaches the CDN that serves blobs;
- the token and credentials are never formatted into a message or log line.
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import SecretStr

from app.services.image_port_data import parse_exposed_ports

AUTH_URL = "https://auth.docker.io/token"
AUTH_SERVICE = "registry.docker.io"
REGISTRY_URL = "https://registry-1.docker.io"
MAX_BODY_BYTES = 1024 * 1024

INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
ACCEPT_HEADER = ", ".join((*INDEX_TYPES, *MANIFEST_TYPES))


@dataclass(frozen=True)
class RegistryPorts:
    ports: tuple[int, ...]


class RegistryRateLimited(RuntimeError):
    """The registry answered 429."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class RegistryTransientError(RuntimeError):
    """Timeout, connection error or 5xx. A later attempt may succeed."""


class RegistryImageUnavailable(RuntimeError):
    """The image has no usable linux/amd64 manifest or config."""


class RegistryPortSource(Protocol):
    def exposed_ports(self, image: str) -> RegistryPorts: ...


class _StripAuthOnCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """Drop ``Authorization`` when a redirect leaves the original host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            old_host = urllib.parse.urlsplit(req.full_url).hostname
            new_host = urllib.parse.urlsplit(newurl).hostname
            if old_host != new_host:
                new_req.remove_header("Authorization")
        return new_req


def _build_default_opener() -> Callable[..., Any]:
    return urllib.request.build_opener(_StripAuthOnCrossHostRedirect()).open


def _split_reference(image: str) -> tuple[str, str]:
    """Return ``(repository, reference)`` for an image name with an optional tag."""
    name = image.strip()
    reference = "latest"
    last_segment = name.rsplit("/", 1)[-1]
    if ":" in last_segment:
        name, reference = name.rsplit(":", 1)
    if "/" not in name:
        name = f"library/{name}"
    return name, reference or "latest"


def _parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


class DockerRegistryClient:
    def __init__(
        self,
        *,
        username: str | None,
        token: SecretStr | None,
        timeout: float,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self._username = username
        self._token = token
        self._timeout = timeout
        self._open = opener if opener is not None else _build_default_opener()
        self._pull_tokens: dict[str, str] = {}

    def exposed_ports(self, image: str) -> RegistryPorts:
        repo, reference = _split_reference(image)
        pull_token = self._pull_token(repo)
        headers = {"Authorization": f"Bearer {pull_token}", "Accept": ACCEPT_HEADER}

        manifest_path = f"/v2/{repo}/manifests/{reference}"
        manifest = self._get_json(REGISTRY_URL + manifest_path, headers, manifest_path)
        media_type = manifest.get("mediaType")
        if "manifests" in manifest and (media_type is None or media_type in INDEX_TYPES):
            digest = self._select_amd64_digest(manifest, manifest_path)
            manifest_path = f"/v2/{repo}/manifests/{digest}"
            manifest = self._get_json(REGISTRY_URL + manifest_path, headers, manifest_path)
        elif manifest.get("schemaVersion") != 2 or "config" not in manifest:
            raise RegistryImageUnavailable(f"unsupported manifest at {manifest_path}")

        config = manifest.get("config")
        config_digest = config.get("digest") if isinstance(config, dict) else None
        if not isinstance(config_digest, str) or not config_digest:
            raise RegistryImageUnavailable(f"manifest without config at {manifest_path}")

        blob_path = f"/v2/{repo}/blobs/{config_digest}"
        blob = self._get_json(REGISTRY_URL + blob_path, headers, blob_path)
        inner = blob.get("config")
        exposed = inner.get("ExposedPorts") if isinstance(inner, dict) else None
        return RegistryPorts(ports=parse_exposed_ports(exposed))

    def _select_amd64_digest(self, index: dict[str, Any], path: str) -> str:
        for descriptor in index.get("manifests") or []:
            if not isinstance(descriptor, dict):
                continue
            platform = descriptor.get("platform")
            if (
                isinstance(platform, dict)
                and platform.get("os") == "linux"
                and platform.get("architecture") == "amd64"
                and isinstance(descriptor.get("digest"), str)
            ):
                return descriptor["digest"]
        raise RegistryImageUnavailable(f"no linux/amd64 manifest at {path}")

    def _pull_token(self, repo: str) -> str:
        cached = self._pull_tokens.get(repo)
        if cached is not None:
            return cached
        query = urllib.parse.urlencode(
            {"service": AUTH_SERVICE, "scope": f"repository:{repo}:pull"}, safe=":/"
        )
        headers: dict[str, str] = {}
        if self._username and self._token is not None:
            raw = f"{self._username}:{self._token.get_secret_value()}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
        body = self._get_json(f"{AUTH_URL}?{query}", headers, "/token")
        value = body.get("token") or body.get("access_token")
        if not isinstance(value, str) or not value:
            raise RegistryImageUnavailable("token response without token at /token")
        self._pull_tokens[repo] = value
        return value

    def _get_json(self, url: str, headers: dict[str, str], path: str) -> dict[str, Any]:
        request = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310 - https URLs only
        try:
            response = self._open(request, timeout=self._timeout)
        except urllib.error.HTTPError as exc:
            self._raise_for_status(exc.code, exc.headers, path)
            raise RegistryTransientError(f"unexpected status {exc.code} at {path}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            raise RegistryTransientError(f"connection failed at {path}") from None

        try:
            status = getattr(response, "status", 200)
            if status >= 400:
                self._raise_for_status(status, getattr(response, "headers", None), path)
            data = response.read(MAX_BODY_BYTES + 1)
        except (TimeoutError, ConnectionError, OSError):
            raise RegistryTransientError(f"read failed at {path}") from None
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()

        if len(data) > MAX_BODY_BYTES:
            raise RegistryImageUnavailable(f"response too large at {path}")
        try:
            parsed = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            raise RegistryImageUnavailable(f"invalid JSON at {path}") from None
        if not isinstance(parsed, dict):
            raise RegistryImageUnavailable(f"unexpected JSON at {path}")
        return parsed

    @staticmethod
    def _raise_for_status(status: int, headers: Any, path: str) -> None:
        if status == 429:
            retry = headers.get("Retry-After") if headers is not None else None
            raise RegistryRateLimited(
                f"rate limited (status 429) at {path}", _parse_retry_after(retry)
            )
        if status >= 500:
            raise RegistryTransientError(f"status {status} at {path}")
        if status >= 400:
            raise RegistryImageUnavailable(f"status {status} at {path}")

"""Language-model profiles: the work endpoint and local Ollama models.

A profile identifies where the agents send their chat requests. The default is
the work profile built from the ``LLM_SERVER_*`` settings. A local profile points at
a model served by Ollama through its OpenAI-compatible ``/v1`` endpoint.

Secrets note: a profile never stores a key value, only the name of the
environment variable that holds it. :func:`read_api_key` is the single place
that resolves the value, and it never logs or returns it through an API.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import httpx
from dotenv import dotenv_values

from app.services.ai.config import get_llm_server_settings
from app.services.ai.embedder import OllamaEmbedderSettings
from app.services.ai.hardware import (
    MemoryFit,
    classify_memory_fit,
    read_gpu_memory,
    read_ram_available_bytes,
)
from app.services.ai.ollama_client import list_loaded_models, list_ollama_models

__all__ = [
    "OLLAMA_PROFILE_PREFIX",
    "WORK_PROFILE_ID",
    "WORK_REMOTE_DISCOVERY_OK",
    "WORK_REMOTE_DISCOVERY_UNAVAILABLE",
    "LlmProfile",
    "ProfileEntry",
    "ProfileKind",
    "ProfileListing",
    "build_ollama_profile",
    "build_work_profile",
    "find_profile",
    "list_profiles",
    "list_work_server_model_ids",
    "read_api_key",
]

WORK_PROFILE_ID = "work"
WORK_PROFILE_PREFIX = "work:"
OLLAMA_PROFILE_PREFIX = "ollama:"

WORK_REMOTE_DISCOVERY_OK = "ok"
WORK_REMOTE_DISCOVERY_UNAVAILABLE = "work_server_unreachable"

# Listing the work server's models is a GET with no side effect; a short cache
# avoids one extra round trip to the gateway on every profile-list render.
_REMOTE_MODELS_CACHE_TTL_SECONDS = 30.0
_remote_models_cache: tuple[float, list[str]] | None = None

# Ollama ignores the key, but the OpenAI client requires a non-empty one.
_OLLAMA_PLACEHOLDER_KEY = "ollama"


class ProfileKind(StrEnum):
    """Kind of endpoint a profile points at."""

    OPENAI_COMPATIBLE = "openai_compatible"
    OLLAMA_LOCAL = "ollama_local"


@dataclass(frozen=True)
class LlmProfile:
    """A selectable model profile (never holds a key value)."""

    id: str
    kind: ProfileKind
    base_url: str
    model_id: str
    api_key_env: str | None

    def __repr__(self) -> str:
        """Represent the profile without any key value."""
        return (
            f"LlmProfile(id={self.id!r}, kind={self.kind.value!r}, "
            f"base_url={self.base_url!r}, model_id={self.model_id!r}, "
            f"api_key_env={self.api_key_env!r})"
        )

    __str__ = __repr__


def build_work_profile(model_id: str | None = None) -> LlmProfile:
    """Build a work profile from the ``LLM_SERVER_*`` settings.

    ``model_id`` overrides the configured ``LLM_SERVER_MODEL_ID`` to select one of
    the other models the same gateway serves (:func:`list_work_server_model_ids`),
    without touching the ``.env`` default. The profile id stays ``"work"`` for the
    configured model (keeps existing persisted selections valid) and becomes
    ``"work:<model_id>"`` for any other model on the same server.
    """
    settings = get_llm_server_settings()
    effective_model_id = model_id or settings.model_id
    return LlmProfile(
        id=WORK_PROFILE_ID
        if effective_model_id == settings.model_id
        else f"{WORK_PROFILE_PREFIX}{effective_model_id}",
        kind=ProfileKind.OPENAI_COMPATIBLE,
        base_url=settings.base_url,
        model_id=effective_model_id,
        api_key_env="LLM_SERVER_API_KEY",
    )


def list_work_server_model_ids() -> tuple[list[str], str]:
    """List the model ids the work server's gateway serves, besides the default.

    Calls the OpenAI-compatible ``GET /v1/models`` of the configured
    ``LLM_SERVER_BASE_URL`` — a read with no side effect, safe to call when
    building the profile list. Returns the configured ``LLM_SERVER_MODEL_ID``
    first, then the gateway's other ids in the order it returned them, with no
    duplicates. On any network error, timeout or malformed response, returns
    only the configured model id and :data:`WORK_REMOTE_DISCOVERY_UNAVAILABLE`,
    so a gateway outage never breaks the profile list (same fail-soft style as
    :func:`list_profiles` falling back when Ollama is down).

    Cached for :data:`_REMOTE_MODELS_CACHE_TTL_SECONDS` to avoid one gateway
    round trip per profile-list render.
    """
    global _remote_models_cache
    settings = get_llm_server_settings()
    now = time.monotonic()
    if _remote_models_cache is not None:
        cached_at, cached_ids = _remote_models_cache
        if now - cached_at < _REMOTE_MODELS_CACHE_TTL_SECONDS:
            return list(cached_ids), WORK_REMOTE_DISCOVERY_OK
    if not (settings.base_url and settings.model_id):
        return ([settings.model_id] if settings.model_id else []), WORK_REMOTE_DISCOVERY_UNAVAILABLE
    key = read_api_key(build_work_profile())
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        response = httpx.get(
            f"{settings.base_url.rstrip('/')}/models",
            headers=headers,
            timeout=5.0,
        )
        response.raise_for_status()
        payload = response.json()
        remote_ids = [
            entry["id"]
            for entry in payload.get("data", [])
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        ]
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return [settings.model_id], WORK_REMOTE_DISCOVERY_UNAVAILABLE
    ordered_ids = [settings.model_id] + [mid for mid in remote_ids if mid != settings.model_id]
    _remote_models_cache = (now, ordered_ids)
    return list(ordered_ids), WORK_REMOTE_DISCOVERY_OK


def build_ollama_profile(name: str) -> LlmProfile:
    """Build the local profile for the Ollama model ``name``."""
    base_url = OllamaEmbedderSettings().base_url.rstrip("/")
    return LlmProfile(
        id=f"{OLLAMA_PROFILE_PREFIX}{name}",
        kind=ProfileKind.OLLAMA_LOCAL,
        base_url=f"{base_url}/v1",
        model_id=name,
        api_key_env=None,
    )


def find_profile(profile_id: str | None) -> LlmProfile | None:
    """Return the profile for ``profile_id`` or ``None`` when it is not valid.

    ``None`` and ``"work"`` resolve to the work profile (the configured
    ``LLM_SERVER_MODEL_ID``); ``work:<model_id>`` resolves to another model on
    the same gateway; ``ollama:<name>`` resolves to a local profile. Whether the
    model is actually reachable is checked by the preflight, not here.
    """
    if profile_id is None or profile_id == WORK_PROFILE_ID:
        return build_work_profile()
    if profile_id.startswith(WORK_PROFILE_PREFIX):
        model_id = profile_id[len(WORK_PROFILE_PREFIX) :]
        if model_id:
            return build_work_profile(model_id)
    if profile_id.startswith(OLLAMA_PROFILE_PREFIX):
        name = profile_id[len(OLLAMA_PROFILE_PREFIX) :]
        if name:
            return build_ollama_profile(name)
    return None


def _root_env_path() -> Path:
    """Return the repository-root ``.env`` path."""
    # parents: [ai] [services] [app] [backend] [apps] [repo-root]
    return Path(__file__).resolve().parents[5] / ".env"


def read_api_key(profile: LlmProfile) -> str:
    """Resolve the key for ``profile`` from the environment, then the root ``.env``.

    Returns an empty string when the variable is not set anywhere. The value must
    never be logged or returned by an API.
    """
    if profile.api_key_env is None:
        return _OLLAMA_PLACEHOLDER_KEY
    value = os.environ.get(profile.api_key_env)
    if value:
        return value
    return dotenv_values(_root_env_path()).get(profile.api_key_env) or ""


LOCAL_DISCOVERY_OK = "ok"
LOCAL_DISCOVERY_OLLAMA_DOWN = "ollama_down"


@dataclass(frozen=True)
class ProfileEntry:
    """A listed profile with its size and memory fit (local profiles only)."""

    profile: LlmProfile
    size_bytes: int | None = None
    memory_fit: MemoryFit | None = None


@dataclass(frozen=True)
class ProfileListing:
    """Result of :func:`list_profiles`."""

    profiles: list[ProfileEntry]
    local_discovery: str


def list_profiles() -> ProfileListing:
    """List the work profiles (one per model the gateway serves) and local models.

    The configured ``LLM_SERVER_MODEL_ID`` is always listed first, as the
    ``"work"`` profile. Any other model id the same gateway's ``/v1/models``
    reports is listed next, as ``"work:<model_id>"``, so a Researcher can switch
    to a sibling model (e.g. when the configured one is temporarily
    unavailable) without editing ``.env``. When the gateway cannot be reached,
    only the configured model is listed — the same fail-soft behavior
    :func:`list_work_server_model_ids` documents.

    Cloud Ollama models (with ``remote_host``) and models whose capabilities
    lack ``completion`` are skipped. A model without a capabilities list is
    kept. When the Ollama daemon does not answer, only the work profiles are
    listed and ``local_discovery`` is ``ollama_down``.
    """
    remote_model_ids, _remote_discovery = list_work_server_model_ids()
    entries = [ProfileEntry(profile=build_work_profile(model_id)) for model_id in remote_model_ids]
    if not entries:
        entries = [ProfileEntry(profile=build_work_profile())]
    installed = list_ollama_models()
    if installed is None:
        return ProfileListing(profiles=entries, local_discovery=LOCAL_DISCOVERY_OLLAMA_DOWN)

    chat_models = [
        model
        for model in installed
        if model.remote_host is None
        and (model.capabilities is None or "completion" in model.capabilities)
    ]
    if chat_models:
        gpu = read_gpu_memory()
        gpu_free = gpu.free_bytes if gpu is not None else None
        ram_free = read_ram_available_bytes()
        loaded = list_loaded_models() or []
        in_vram = {m.name for m in loaded if m.size_bytes > 0 and m.size_vram_bytes >= m.size_bytes}
        for model in chat_models:
            fit = classify_memory_fit(
                model.size_bytes, gpu_free, ram_free, loaded_in_vram=model.name in in_vram
            )
            entries.append(
                ProfileEntry(
                    profile=build_ollama_profile(model.name),
                    size_bytes=model.size_bytes or None,
                    memory_fit=fit,
                )
            )
    return ProfileListing(profiles=entries, local_discovery=LOCAL_DISCOVERY_OK)

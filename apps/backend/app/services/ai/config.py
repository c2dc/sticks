"""LLM server settings and configuration access (lazy).

Hosts :class:`LlmServerSettings` (pydantic-settings) reading ``LLM_SERVER_BASE_URL``,
``LLM_SERVER_MODEL_ID``, ``LLM_SERVER_API_KEY``, ``AI_MAX_ITERATIONS``,
``AI_EMBEDDING_DIM`` and ``AI_RETRIEVAL_K`` from the **root** ``.env`` (the
repository-level file, not the backend-local one), plus a cached
:func:`get_llm_server_settings` accessor (task 1.2).

No settings are instantiated at import time; configuration is resolved lazily on
first access so importing this module performs no I/O and opens no network
connection (Requirements 1.7, 7.4).

Secrets note: ``LLM_SERVER_API_KEY`` is read from the environment only and is never
hardcoded (Requirement 7.2) and never logged or echoed (Requirement 7.3).
"""

from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_LLM_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_LLM_READ_TIMEOUT_SECONDS = 180.0
DEFAULT_LLM_PREFLIGHT_RESPONSE_TIMEOUT_SECONDS = 120.0


def _root_env_file() -> str:
    """Resolve the repository-root ``.env`` path.

    The LLM server variables live in the repository-root ``.env`` (without the
    ``STICKS_`` prefix the backend ``Settings`` uses). This module may be
    imported with any current working directory, so the path is resolved
    relative to this file rather than the CWD:

        apps/backend/app/services/ai/config.py  ->  <repo-root>/.env

    Pydantic-settings silently ignores a missing ``env_file``, so real
    environment variables still take precedence and configuration stays lazy.
    """
    # parents: [ai] [services] [app] [backend] [apps] [repo-root]
    return str(Path(__file__).resolve().parents[5] / ".env")


class LlmServerSettings(BaseSettings):
    """LLM server endpoint settings (OpenAI-compatible). Read from the root ``.env``.

    The three endpoint values are intentionally defaulted to empty strings so
    that an absent variable is indistinguishable from an empty one; the
    :func:`app.services.ai.llm.make_chat_model` factory performs the fail-fast,
    name-only validation at resolution time (Requirements 7.5, 7.6). ``api_key``
    is never logged (Requirement 7.3) and never hardcoded (Requirement 7.2).
    """

    model_config = SettingsConfigDict(
        env_file=_root_env_file(),
        extra="ignore",
    )

    base_url: str = Field(default="", alias="LLM_SERVER_BASE_URL")
    model_id: str = Field(default="", alias="LLM_SERVER_MODEL_ID")
    api_key: str = Field(default="", alias="LLM_SERVER_API_KEY")  # never logged

    # Loop + memory knobs (overridable via env). ``max_iterations`` defaults to 3
    # per Requirement 3.6.
    max_iterations: int = Field(default=3, alias="AI_MAX_ITERATIONS")
    embedding_dim: int = Field(default=768, alias="AI_EMBEDDING_DIM")
    retrieval_k: int = Field(default=5, alias="AI_RETRIEVAL_K")

    # Model client limits (seconds). A missing, unreadable or non-positive value
    # falls back to the default instead of raising.
    llm_connect_timeout_seconds: float = Field(
        default=DEFAULT_LLM_CONNECT_TIMEOUT_SECONDS, alias="LLM_CONNECT_TIMEOUT_SECONDS"
    )
    llm_read_timeout_seconds: float = Field(
        default=DEFAULT_LLM_READ_TIMEOUT_SECONDS, alias="LLM_READ_TIMEOUT_SECONDS"
    )
    llm_preflight_response_timeout_seconds: float = Field(
        default=DEFAULT_LLM_PREFLIGHT_RESPONSE_TIMEOUT_SECONDS,
        alias="LLM_PREFLIGHT_RESPONSE_TIMEOUT_SECONDS",
    )

    @field_validator(
        "llm_connect_timeout_seconds",
        "llm_read_timeout_seconds",
        "llm_preflight_response_timeout_seconds",
        mode="before",
    )
    @classmethod
    def _positive_seconds_or_default(cls, value: Any, info: Any) -> float:
        """Return ``value`` as a positive finite float, else the field default."""
        default = cls.model_fields[info.field_name].default
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return float(default)
        if not math.isfinite(seconds) or seconds <= 0:
            return float(default)
        return seconds

    def __repr__(self) -> str:  # pragma: no cover - defensive, avoids key leak
        """Represent settings without ever exposing the API key value.

        Guards against the key appearing in logs or stack traces that render the
        settings object (Requirement 7.3).
        """
        return (
            f"LlmServerSettings(base_url={self.base_url!r}, model_id={self.model_id!r}, "
            f"api_key='***', max_iterations={self.max_iterations}, "
            f"embedding_dim={self.embedding_dim}, retrieval_k={self.retrieval_k}, "
            f"llm_connect_timeout_seconds={self.llm_connect_timeout_seconds}, "
            f"llm_read_timeout_seconds={self.llm_read_timeout_seconds}, "
            "llm_preflight_response_timeout_seconds="
            f"{self.llm_preflight_response_timeout_seconds})"
        )

    __str__ = __repr__


@lru_cache(maxsize=1)
def get_llm_server_settings() -> LlmServerSettings:
    """Return a cached :class:`LlmServerSettings` instance.

    Resolved lazily on first call; importing this module instantiates nothing.
    """
    return LlmServerSettings()

"""Run_Manifest: everything that identifies a Run, and a field-by-field comparison.

:func:`build_run_manifest` assembles the manifest from the LLM profile, the sampling
settings, the prompt versions, the STIX_Provenance and the selection result. Its
selection keys (``campaign_platform``, ``platform_counts``, ``technique_set``,
``exclusions``, ``selection_policy_version``) are the same keys the selection step
already stores on ``agent_runs.manifest``, so :meth:`RunManifest.to_dict` can be merged
with that partial manifest (``{**partial, **manifest.to_dict()}``) without renaming.

:func:`compare_manifests` returns one row per field with an ``equal`` flag.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from app.services.ai.llm_profiles import LlmProfile
from app.services.ai.technique_selection import SELECTION_POLICY_VERSION

if TYPE_CHECKING:
    from app.models.domain import RunTarget, TargetNetworkLease
    from app.services.ai.run_state import RunStateStore

__all__ = [
    "FLOW_PROMPT_VERSION",
    "NETWORK_PLAN_PROMPT_VERSION",
    "OPERATIONALIZATION_PROMPT_VERSION",
    "ManifestComparisonRow",
    "RunManifest",
    "StixProvenance",
    "build_run_manifest",
    "compare_manifests",
    "patch_manifest_targets",
]

# Bump a constant when the matching prompt text changes in a way that can alter output.
FLOW_PROMPT_VERSION = "1"
OPERATIONALIZATION_PROMPT_VERSION = "1"
NETWORK_PLAN_PROMPT_VERSION = "1"


class StixProvenance(BaseModel):
    """Where the STIX_Input came from (Req. 3.3)."""

    version: str | None = None
    source_url: str | None = None
    downloaded_at: str | None = None
    sha256: str | None = None


class RunManifest(BaseModel):
    """The Run_Manifest document (Req. 11.1)."""

    llm_profile: str
    llm_model: str
    sampling: dict[str, Any] = Field(default_factory=dict)
    seed: int | None = None
    prompt_versions: dict[str, str] = Field(default_factory=dict)
    stix_provenance: StixProvenance = Field(default_factory=StixProvenance)
    campaign_platform: str | None = None
    platform_counts: dict[str, int] = Field(default_factory=dict)
    technique_set: list[str] = Field(default_factory=list)
    exclusions: list[dict[str, Any]] = Field(default_factory=list)
    selection_policy_version: str = SELECTION_POLICY_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON-ready dict, mergeable with ``agent_runs.manifest``."""
        return self.model_dump(mode="json")


class ManifestComparisonRow(BaseModel):
    """One compared field of two manifests."""

    field: str
    a: Any = None
    b: Any = None
    equal: bool


def build_run_manifest(
    *,
    profile: LlmProfile,
    sampling: Mapping[str, Any] | None = None,
    stix_provenance: StixProvenance | Mapping[str, Any] | None = None,
    campaign_platform: str | None = None,
    platform_counts: Mapping[str, int] | None = None,
    technique_set: Sequence[str] = (),
    exclusions: Sequence[Mapping[str, Any]] = (),
    selection_policy_version: str = SELECTION_POLICY_VERSION,
    flow_prompt_version: str = FLOW_PROMPT_VERSION,
    operationalization_prompt_version: str = OPERATIONALIZATION_PROMPT_VERSION,
    network_plan_prompt_version: str = NETWORK_PLAN_PROMPT_VERSION,
) -> RunManifest:
    """Build the Run_Manifest for a Run.

    ``sampling`` holds the LLM sampling settings (for example ``temperature``). When it
    contains a ``seed``, the seed is also recorded in the top-level ``seed`` field
    (Req. 11.3); otherwise ``seed`` stays ``None``. The technique order is kept as given.
    """
    sampling_dict = dict(sampling or {})
    seed = sampling_dict.get("seed")
    if isinstance(stix_provenance, StixProvenance):
        provenance = stix_provenance
    else:
        provenance = StixProvenance(**dict(stix_provenance or {}))
    return RunManifest(
        llm_profile=profile.id,
        llm_model=profile.model_id,
        sampling=sampling_dict,
        seed=seed if isinstance(seed, int) and not isinstance(seed, bool) else None,
        prompt_versions={
            "flow": flow_prompt_version,
            "operationalization": operationalization_prompt_version,
            "network_plan": network_plan_prompt_version,
        },
        stix_provenance=provenance,
        campaign_platform=campaign_platform,
        platform_counts=dict(platform_counts or {}),
        technique_set=list(technique_set),
        exclusions=[dict(e) for e in exclusions],
        selection_policy_version=selection_policy_version,
    )


def patch_manifest_targets(
    run_id: int,
    plan_hash: str,
    targets: Sequence[RunTarget],
    networks: Sequence[TargetNetworkLease] = (),
    *,
    members: Mapping[str, Sequence[str]] | None = None,
    store: RunStateStore | None = None,
) -> bool:
    """Write ``agent_runs.manifest.targets`` for a Run (Req. 16.2).

    The section holds the plan hash, ``specs`` (per target: ``role_key``, ``image_ref``,
    ``image_digest``, ``image_source``, ``build_hash``) and ``networks`` (per network:
    ``network_key``, ``network_name``, ``subnet``, ``attacker_reachable``, ``depth``,
    ``members``). ``members`` maps a network key to its role keys (from
    ``TargetPlan.networks[].member_roles``); a network without an entry gets an empty
    list. Only the ``plan_hash``, ``specs`` and ``networks`` sub-keys are written, so a
    ``network_plan`` sub-key stored earlier survives. The rest of the manifest is frozen
    (see :func:`app.services.ai.run_state.merge_manifest`).

    Returns ``False`` when the Run does not exist (the store's own rule).
    """
    from app.services.ai.run_state import RunStateStore

    member_map = members or {}
    section: dict[str, Any] = {
        "plan_hash": plan_hash,
        "specs": [
            {
                "role_key": target.role_key,
                "image_ref": target.image_ref,
                "image_digest": target.image_digest,
                "image_source": target.image_source,
                "build_hash": target.build_hash,
            }
            for target in sorted(targets, key=lambda t: t.role_key)
        ],
        "networks": [
            {
                "network_key": network.network_key,
                "network_name": network.network_name,
                "subnet": network.subnet,
                "attacker_reachable": network.attacker_reachable,
                "depth": network.depth,
                "members": sorted(member_map.get(network.network_key, ())),
            }
            for network in sorted(networks, key=lambda n: (n.depth, n.network_key))
        ],
    }
    return (store or RunStateStore()).patch_targets(run_id, section)


def compare_manifests(
    a: RunManifest | Mapping[str, Any], b: RunManifest | Mapping[str, Any]
) -> list[ManifestComparisonRow]:
    """Return one row per manifest field (union of both) with an ``equal`` flag.

    Fields are compared by value; a field missing on one side is ``None`` there. Rows
    follow the :class:`RunManifest` field order, then any extra keys sorted by name.
    """
    left = a.to_dict() if isinstance(a, RunManifest) else dict(a)
    right = b.to_dict() if isinstance(b, RunManifest) else dict(b)
    known = list(RunManifest.model_fields)
    extra = sorted((set(left) | set(right)) - set(known))
    return [
        ManifestComparisonRow(
            field=name,
            a=left.get(name),
            b=right.get(name),
            equal=left.get(name) == right.get(name),
        )
        for name in [*known, *extra]
    ]

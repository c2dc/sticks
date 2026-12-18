"""Docker label keys and values for every lab object the backend creates.

Pure constants and pure helpers: nothing here reads Docker or the database.
"""

from __future__ import annotations

LABEL_MANAGED = "sticks.managed"  # "true" on every lab container, network and volume we create
LABEL_ROLE = "sticks.role"  # "target" | "attacker" | "target_network"
LABEL_RUN_ID = "sticks.run_id"
LABEL_CAMPAIGN_ID = "sticks.campaign_id"
LABEL_TARGET_ROLE = "sticks.target_role"  # role_key, for example "web"
LABEL_IMAGE_REF = "sticks.image_ref"
LABEL_BUILD_HASH = "sticks.build_hash"
LABEL_NETWORK_KEY = "sticks.network_key"  # planner-chosen key of a Target_Network

MANAGED_TRUE = "true"

# Values of LABEL_ROLE.
ROLE_TARGET = "target"
ROLE_ATTACKER = "attacker"
ROLE_TARGET_NETWORK = "target_network"


def target_label_set(
    run_id: int,
    campaign_id: int | str,
    role_key: str,
    *,
    image_ref: str | None = None,
    build_hash: str | None = None,
) -> dict[str, str]:
    """Build the Target_Label_Set of one Target_Container.

    ``image_ref`` and ``build_hash`` are added only when given (the build hash
    only exists for a Prepared_Image).
    """
    labels = {
        LABEL_MANAGED: MANAGED_TRUE,
        LABEL_ROLE: ROLE_TARGET,
        LABEL_RUN_ID: str(run_id),
        LABEL_CAMPAIGN_ID: str(campaign_id),
        LABEL_TARGET_ROLE: role_key,
    }
    if image_ref is not None:
        labels[LABEL_IMAGE_REF] = image_ref
    if build_hash is not None:
        labels[LABEL_BUILD_HASH] = build_hash
    return labels


def target_network_label_set(
    run_id: int, campaign_id: int | str, network_key: str
) -> dict[str, str]:
    """Build the labels of one per-Run Target_Network."""
    return {
        LABEL_MANAGED: MANAGED_TRUE,
        LABEL_ROLE: ROLE_TARGET_NETWORK,
        LABEL_RUN_ID: str(run_id),
        LABEL_CAMPAIGN_ID: str(campaign_id),
        LABEL_NETWORK_KEY: network_key,
    }


def run_label_filters(run_id: int, role: str | None = None) -> dict[str, str]:
    """Label filters that select the managed objects of one Run (optionally one role)."""
    filters = {LABEL_MANAGED: MANAGED_TRUE, LABEL_RUN_ID: str(run_id)}
    if role is not None:
        filters[LABEL_ROLE] = role
    return filters

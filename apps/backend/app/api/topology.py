"""Read-only lab network topology for the environment phase "environment provisioning" view.

The researcher wants to SEE the lab of a campaign: the fixed attackers, the targets of
the latest Run and the networks that connect them (the attacker plane plus the planner's
per-Run Target_Networks). The hosts and networks come from
:class:`~app.services.environment.topology_service.TopologyService`, which reads the stored
Run (``run_targets``, network and address leases) and a fresh live Docker snapshot. It only
reads: it never creates or changes anything. ``isolated`` is true only when the
verification is ``verified``.

It also renders a Mermaid ``flowchart`` string so the frontend can draw the topology
diagram without hand-maintaining it.

The pure builders and the typed models live in
:mod:`app.services.environment.topology_builder`.

Database-only campaign resolution (Req. 1.1, 3.5, 4.1)
------------------------------------------------------
The campaign's attack flow and Abilities — the content that confirms a campaign exists
and names it — are resolved **from the database** (the ``attack_flows`` table via
the DB reader and the ``Ability``/``campaigns`` rows keyed by
``campaign_id``). The runtime never reads data files from disk (Req. 4.1, 4.2),
and a campaign with no persisted attack flow/Abilities is a 404.

_Security note:_ this is presentation only. It never starts or changes anything.

_Requirements: 3.5, 12.1, 12.2, 12.3, 12.4, 12.5, 12.6_
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Path, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.models.domain import (
    Ability as AbilityModel,
)
from app.models.domain import (
    Case as CaseModel,
)
from app.services.curated_case_reader import resolve_flow_data_from_db
from app.services.environment.topology_builder import (
    HostView,
    NetworkView,
    TopologyResponse,
)
from app.services.environment.topology_service import TopologyService

router = APIRouter(prefix="/api", tags=["topology"])


def get_topology_service() -> TopologyService:
    """Dependency: the topology service (it opens its own sessions and Docker reader lazily)."""
    return TopologyService()


# Re-export the typed models so callers can import them from this module.
__all__ = ["HostView", "NetworkView", "TopologyResponse", "router"]


def _resolve_campaign_name_from_db(campaign: str, db: Session) -> str | None:
    """Resolve a campaign's display name from the DB when it has attack flow + Abilities.

    Database-only resolution for the topology (Req. 1.1, 3.5, 4.1): a campaign is
    considered resolvable when its content is persisted — it has at least one
    ``Ability`` row and a ``attack_flows`` row (attack flow) keyed by ``campaign_id`` (persisted
    by the curated ingest of sub-step 2.1). The display name comes from the
    ``campaigns`` row when present, otherwise falls back to the slug.

    Returns ``None`` when the campaign's attack flow/Abilities are not persisted; the
    caller maps that to a 404 (the runtime no longer reads
    the legacy CLI data directory — Req. 4.1, 4.2). Pure read: no disk, no network.
    """
    has_ability = (
        db.execute(
            select(AbilityModel.ability_id).where(AbilityModel.campaign_id == campaign).limit(1)
        )
        .scalars()
        .first()
    )
    if has_ability is None:
        return None

    # The attack flow is resolved from the ``attack_flows`` table via the DB reader;
    # a missing persisted attack flow means the campaign is not fully DB-resolvable yet.
    flow = resolve_flow_data_from_db(db, campaign)
    if flow is None or not flow.structural_nodes:
        return None

    row = db.execute(select(CaseModel).where(CaseModel.id == campaign)).scalars().first()
    if row is not None and row.name:
        return row.name
    return campaign


@router.get(
    "/campaigns/{campaign}/topology",
    response_model=TopologyResponse,
    summary="Target-network (contained) topology of the campaign + Mermaid diagram",
)
def get_topology(
    campaign: str = Path(..., description="Curated campaign slug"),
    db: Session = Depends(get_db),
    service: TopologyService = Depends(get_topology_service),
) -> TopologyResponse:
    """Return the lab topology of the campaign's latest Run + a Mermaid diagram.

    Read-only: the hosts and networks come from the latest Run (``run_targets`` and the
    network leases) and, when the Docker Engine can be read, from a fresh live snapshot.
    When it cannot be read the planned hosts are shown with ``verification="unverifiable"``
    and ``isolated=false``. A campaign with no Run shows only the attackers
    (``not_applicable``). The campaign's attack flow +
    Abilities are resolved **from the database** (Req. 1.1, 3.5, 4.1); the
    runtime never reads data files from disk,
    so a campaign with no persisted attack flow/Abilities is a 404 (Req. 4.1, 4.2).
    """
    name = _resolve_campaign_name_from_db(campaign, db)
    if name is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown campaign: {campaign!r}.",
        )

    return service.resolve(campaign, name).topology

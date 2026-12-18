"""Administrative lab endpoints.

* ``POST /api/admin/lab/images/prune?dry_run=true|false``: run the image prune policy
  (requirement 15.6) and return the report (requirement 15.9).
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter

from app.core.config import get_settings
from app.services.environment.image_pruner import ImagePruner, PrunePolicy

router = APIRouter(prefix="/api/admin/lab", tags=["admin"])


@router.post("/images/prune", summary="Prune old tracked target images")
def prune_images(dry_run: bool = True) -> dict[str, Any]:
    """Run the prune with ``dry_run`` (default true, so nothing is removed by accident)."""
    policy = PrunePolicy.from_settings(get_settings())
    return asdict(ImagePruner().run(policy, dry_run=dry_run))

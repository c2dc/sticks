"""The on-demand install runs only when the image resolver returns no image.

Stub resolver, runtime, inspector and release source; no database, containers or network.

**Validates: Requirements 5.1, 5.2**
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.environment.image_inspector import ImageFacts
from app.services.environment.image_resolver import ImageResolution
from app.services.environment.on_demand_install import (
    ON_DEMAND_BASE_IMAGE,
    PATH_CATALOG_IMAGE,
    PATH_ON_DEMAND_INSTALL,
)
from app.services.environment.preparation import AvailableRelease
from app.services.environment.target_pipeline import TargetPipeline, _TargetWork
from app.services.environment.target_runtime import PullResult

_INTEL = {"software": [{"identity": "nginx", "exact_version": "1.2.3"}]}


class _Session:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def commit(self):
        return None

    def scalars(self, _query):
        # A stored package_name_mapping row, so the on-demand path needs no research.
        row = SimpleNamespace(package_name="nginx")
        return SimpleNamespace(first=lambda: row)


def _pipeline(candidates, source_calls, intel=_INTEL):
    resolver = SimpleNamespace(resolve_candidates=lambda _need, _limit: candidates)
    runtime = SimpleNamespace(
        pull_image=lambda ref, on_log: PullResult(code=0, digest=f"{ref}@sha256:abc")
    )
    inspector = SimpleNamespace(
        inspect=lambda digest, on_log: ImageFacts(
            digest=digest, package_manager="apt", introspected_at=dt.datetime(2026, 1, 1)
        )
    )
    source = SimpleNamespace(
        list_releases=lambda image, manager, package: (
            source_calls.append(package) or [AvailableRelease(version="1.2.3")]
        )
    )
    deps = SimpleNamespace(
        session_factory=_Session,
        image_resolver_factory=lambda _session: resolver,
        image_inspector_factory=lambda _session: inspector,
        runtime=runtime,
        release_source=source,
        targets_writer=SimpleNamespace(advance=lambda *_a, **_k: None),
    )
    context = SimpleNamespace(
        run_id=1,
        plan_seed=None,
        recorder=None,
        intel=intel,
        package_name_answer=None,
        may_ask_package_name=False,
        asked_package_names=frozenset(),
        information_needs=[],
    )
    pipeline = TargetPipeline(deps, context, "campaign", on_log=lambda _line: None)
    spec = SimpleNamespace(
        role_key="web",
        target_os="linux",
        services=[],
        ports=[],
        requirements=[],
        kind=SimpleNamespace(value="web"),
        software_identity=["nginx"],
        software_version=None,
    )
    pipeline._work["web"] = _TargetWork(spec=spec)
    return pipeline


@settings(max_examples=10, deadline=None)
@given(resolver_has_image=st.booleans())
def test_on_demand_install_runs_only_without_a_catalog_image(resolver_has_image):
    candidates = (
        [ImageResolution(image="nginx:1.2.3", source="image_catalog", target_os="linux")]
        if resolver_has_image
        else []
    )
    source_calls: list[str] = []
    pipeline = _pipeline(candidates, source_calls)

    assert pipeline.resolve_image() is None

    work = pipeline._work["web"]
    if resolver_has_image:
        assert source_calls == []
        assert work.image_path == PATH_CATALOG_IMAGE
        assert work.resolution.image == "nginx:1.2.3"
    else:
        assert source_calls == ["nginx"]
        assert work.image_path == PATH_ON_DEMAND_INSTALL
        assert work.resolution.image == ON_DEMAND_BASE_IMAGE
        assert work.decision.plan.steps[0].packages == ["nginx=1.2.3"]


@settings(max_examples=10, deadline=None)
@given(resolver_has_image=st.booleans())
def test_no_plan_and_no_version_listing_without_intel_or_with_an_image(resolver_has_image):
    # With an image: the plan is never built from intel. Without an image and without an
    # IntelFinding: no plan is invented, no version is listed, and the step fails.
    candidates = (
        [ImageResolution(image="nginx:1.2.3", source="image_catalog", target_os="linux")]
        if resolver_has_image
        else []
    )
    source_calls: list[str] = []
    pipeline = _pipeline(candidates, source_calls, intel=None if not resolver_has_image else _INTEL)

    failure = pipeline.resolve_image()

    work = pipeline._work["web"]
    assert source_calls == []
    assert work.decision is None
    assert work.image_path != PATH_ON_DEMAND_INSTALL
    assert (failure is None) == resolver_has_image

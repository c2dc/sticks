"""On-demand preparation fails closed when the service cannot be verified.

Stubbed session, release list and port executor; no database, containers or network.

**Validates: Requirements 5.3, 7.5, 8.2**
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.environment.compose_executor import CommandResult
from app.services.environment.preparation import (
    AvailableRelease,
    InstallationPlanError,
    PreparationPhase,
    StartService,
    build_installation_plan,
)
from app.services.environment.target_pipeline import TargetPipeline
from app.services.environment.target_preparer import (
    PreparedTarget,
    RuntimeStep,
    TargetPreparationError,
    TargetPreparer,
)

_NAME = st.from_regex(r"[a-z][a-z0-9]{2,11}", fullmatch=True)
_DISTRIBUTION = st.sampled_from(["debian", "alpine", "rhel"])


class _Session:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def scalars(self, _query):
        return SimpleNamespace(first=lambda: None)  # no stored package name


@settings(max_examples=10, deadline=None)
@given(identity=_NAME, distribution=_DISTRIBUTION, port=st.integers(1, 65535))
def test_unverifiable_service_fails_closed_with_a_named_reason(identity, distribution, port):
    # (1) No package name resolves for the distribution.
    answer = {
        "software_identity": identity,
        "distribution": distribution,
        "version": None,
        "package_name": None,
    }
    pipeline = TargetPipeline(
        SimpleNamespace(session_factory=_Session),
        SimpleNamespace(
            run_id=1,
            plan_seed=None,
            recorder=None,
            package_name_answer=answer,
            may_ask_package_name=False,
            asked_package_names=frozenset(),
            information_needs=[],
        ),
        "campaign",
        on_log=lambda _line: None,
    )
    name, failure = pipeline._resolve_package_name({"identity": identity}, identity, distribution)
    assert name is None
    assert failure is not None
    assert identity in failure.message and distribution in failure.message

    # (2) No release lies in the attempted range.
    software = {"identity": identity, "version_range": {"lower": "5.0", "upper": "6.0"}}
    with pytest.raises(InstallationPlanError) as plan_error:
        build_installation_plan(
            role_key="web",
            base_image_digest="debian@sha256:abc",
            package_manager="apt",
            software=software,
            releases=[AvailableRelease(version="1.0")],
            package_name=identity,
        )
    assert identity in str(plan_error.value) and "5.0 to 6.0" in str(plan_error.value)

    # (3) A start step with no port to verify is refused, never treated as prepared.
    unchecked = StartService(name=identity, start_command=[identity])
    with pytest.raises(InstallationPlanError) as unchecked_error:
        build_installation_plan(
            role_key="web",
            base_image_digest="debian@sha256:abc",
            package_manager="apt",
            software={"identity": identity, "exact_version": "1.0"},
            releases=[AvailableRelease(version="1.0")],
            package_name=identity,
            extra_steps=[unchecked],
        )
    assert identity in str(unchecked_error.value)

    # (4) The brought-up service never answers on its port: the step fails with the port.
    now = [0.0]
    step = StartService(
        name=identity,
        start_command=[identity],
        ports=[port],
        wait_for_port=port,
        phase=PreparationPhase.RUNTIME_OFFLINE,
    )

    class _Executor:
        def __init__(self):
            self.calls = 0

        def exec_in(self, _container, _argv, *, on_log):
            self.calls += 1
            return CommandResult(code=0 if self.calls == 1 else 1)

    def _sleep(seconds):
        now[0] += seconds

    preparer = TargetPreparer(
        settings=SimpleNamespace(preparation_port_wait_timeout_seconds=3),
        read_image_label=lambda *_a: None,
        sleep=_sleep,
        clock=lambda: now[0],
    )
    prepared = PreparedTarget(
        role_key=identity,
        image_ref="debian@sha256:abc",
        runtime_steps=[RuntimeStep(step=step, argv=[identity], wait_for_port=port)],
    )
    with pytest.raises(TargetPreparationError) as port_error:
        preparer.run_runtime_steps(
            prepared,
            "container",
            PreparationPhase.RUNTIME_OFFLINE,
            _Executor(),
            on_log=lambda _line: None,
        )
    assert str(port) in str(port_error.value) and identity in str(port_error.value)

"""Each phase's egress: its own mode and hosts, or the environment's when it names no mode."""

from __future__ import annotations

from pathlib import Path

import pytest

from flotilla.flow.harness import HarnessCapabilities
from flotilla.flow.run import Refused, RunConfig, _phase_policy, plan
from flotilla.models.harbor import AgentConfig, EnvironmentConfig, NetworkMode, VerifierConfig
from flotilla.testing.config import config, config_data
from flotilla.testing.harness import ScriptedHarness
from flotilla.testing.planning import APP, FakeConfigs
from flotilla.testing.platform import FakePlatform
from flotilla.testing.task import write_task


def test_a_phase_without_a_mode_keeps_the_environment_allowlist() -> None:
    environment = _phase_policy(EnvironmentConfig(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=["proxy.example"]))
    assert environment.mode == "allowlist" and environment.hosts == ("proxy.example",)
    assert _phase_policy(AgentConfig(), environment) == environment
    assert _phase_policy(VerifierConfig(network_mode=NetworkMode.NO_NETWORK), environment).mode == "none"
    assert _phase_policy(AgentConfig(network_mode=NetworkMode.PUBLIC), environment).mode == "any"


def test_a_phase_egress_the_deployment_cannot_express_is_refused_before_create(tmp_path: Path) -> None:

    task = write_task(tmp_path / "t", image=APP, verifier=False, shared_verifier=True) / "ds" / "task-a"
    with (task / "task.toml").open("a") as toml:
        toml.write('\n[agent]\nnetwork_mode = "public"\n')
    platform = config(opensandbox={**config_data()["opensandbox"], "network": {"link": "sandbox"}})
    harness = ScriptedHarness({}, FakePlatform(platform.platform_capabilities()), capabilities=HarnessCapabilities())
    run = RunConfig(run_id="r", output_dir=tmp_path / "out", harnesses={"main": harness})
    with pytest.raises(Refused, match=r"\[agent\] network_mode") as refused:
        plan(platform, FakeConfigs(), task, run)
    assert refused.value.origin == "platform"


@pytest.mark.parametrize("limit", [[], ["Mirror.Example."]])
def test_sandbox_caps_public_egress_before_adding_run_hosts(tmp_path: Path, limit: list[str]) -> None:
    task = write_task(tmp_path / "t", image=APP, verifier=True) / "ds" / "task-a"
    network = {"link": "sandbox", "egress_allowlist": limit}
    platform = config(opensandbox={**config_data()["opensandbox"], "network": network})
    run = RunConfig(
        run_id="r",
        output_dir=tmp_path / "out",
        default_network_mode="allowlist",
        added_hosts=("proxy.example",),
        config={
            "environment": {"allow_internet": True},
            "agent": {"network_mode": "no-network"},
            "verifier": {"network_mode": "public"},
        },
    )
    planned = plan(platform, FakeConfigs(), task, run)
    expected = ("mirror.example", "proxy.example") if limit else ("proxy.example",)
    assert planned.verifier is not None
    for group in planned.groups:
        assert group.trial.external.mode == "allowlist"
        assert group.trial.external.hosts == expected
    assert _phase_policy(planned.definition.config.agent).hosts == ("proxy.example",)
    assert _phase_policy(planned.definition.config.verifier).hosts == expected

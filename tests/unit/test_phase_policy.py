"""Each phase's egress: its own mode and hosts, or the environment's when it names no mode."""

from __future__ import annotations

from pathlib import Path

import pytest

from flotilla.deployment import Deployment
from flotilla.flow.harness import HarnessCapabilities
from flotilla.flow.run import Refused, RunConfig, _phase_policy, _plan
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
    deployment = Deployment(config(opensandbox={**config_data()["opensandbox"], "network": {"link": "sandbox"}}))
    deployment._image_configs = FakeConfigs()
    harness = ScriptedHarness(
        {}, FakePlatform(deployment.config.platform_capabilities()), capabilities=HarnessCapabilities()
    )
    run = RunConfig(task=task, run_id="r", output_dir=tmp_path / "out", harnesses={"main": harness})
    with pytest.raises(Refused, match=r"\[agent\] network_mode") as refused:
        _plan(deployment, run)
    assert refused.value.origin == "platform"

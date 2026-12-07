"""Each phase's egress: its own mode and hosts, or the environment's when it names no mode."""

from __future__ import annotations

from flotilla.flow.run import _phase_policy
from flotilla.models.harbor import AgentConfig, EnvironmentConfig, NetworkMode, VerifierConfig


def test_a_phase_without_a_mode_keeps_the_environment_allowlist() -> None:
    environment = _phase_policy(EnvironmentConfig(network_mode=NetworkMode.ALLOWLIST, allowed_hosts=["proxy.example"]))
    assert environment.mode == "allowlist" and environment.hosts == ("proxy.example",)
    assert _phase_policy(AgentConfig(), environment) == environment
    assert _phase_policy(VerifierConfig(network_mode=NetworkMode.NO_NETWORK), environment).mode == "none"
    assert _phase_policy(AgentConfig(network_mode=NetworkMode.PUBLIC), environment).mode == "any"

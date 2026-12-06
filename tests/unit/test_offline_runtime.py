"""Offline policy survives planning, caller overrides, and service wiring at open; phases switch egress both ways."""

from pathlib import Path

import pytest

from flotilla import Flotilla, OpenOptions
from flotilla.config import PlatformConfig
from flotilla.testing.planning import APP, DIGEST2, planned_environment
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as deployment


@pytest.mark.asyncio
# The `legacy` case declares Harbor's deprecated allow_internet on purpose: it must keep working.
@pytest.mark.filterwarnings("ignore:The 'allow_internet' field is deprecated")
@pytest.mark.parametrize("mode", ["task", "legacy", "option"])
async def test_no_network_keeps_peers_and_none_keeps_no_peers(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    mode: str,
) -> None:
    cfg, platform, _ = deployment
    cfg = cfg.model_copy(update={"network": cfg.network.model_copy(update={"external": "any"})})
    source = tmp_path / "offline"
    (source / "environment").mkdir(parents=True)
    policy = {"task": 'network_mode = "no-network"', "legacy": "allow_internet = false", "option": ""}[mode]
    (source / "task.toml").write_text(f"[environment]\n{policy}\n")
    (source / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    image: {APP}\n  db:\n    image: r.io/ns/db@{DIGEST2}\n"
        f"  isolated:\n    image: r.io/ns/init@{DIGEST2}\n    network_mode: none\n"
    )
    async with (
        Flotilla(config=cfg) as fleet,
        fleet.environment(planned_environment(source, cfg), OpenOptions(disable_internet=mode == "option")) as env,
    ):
        services = {s.name: s.instance_id for s in (await env.info()).services}
        assert all(platform.spec_of(iid).external.mode == "none" for iid in services.values())
        topology = platform.topology_of(services["main"])
        assert topology is not None
        assert {name: net.members for name, net in topology.networks.items()} == {"default": frozenset({"main", "db"})}
        assert "isolated" not in topology.members()
        assert platform.spec_of(services["isolated"]).group is None
        assert (await env.agent.exec(["true"])).exit_code == 0
        # A phase that is public opens the environment to the deployment's policy; `network_mode: none` stays shut.
        await env.set_internet(True)
        assert {name: platform.egress_of(iid).mode for name, iid in services.items()} == {
            "main": "any",
            "db": "any",
            "isolated": "none",
        }
    assert fleet.cleanup_report is not None and fleet.cleanup_report.clean


@pytest.mark.asyncio
async def test_switch_egress_leaves_links_alone(
    tmp_path: Path, deployment: tuple[PlatformConfig, FakePlatform, SharedTree]
) -> None:
    cfg, platform, _ = deployment
    (tmp_path / "environment").mkdir()
    (tmp_path / "task.toml").write_text("[environment]\n")
    (tmp_path / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    image: {APP}\n  db:\n    image: r.io/ns/db@{DIGEST2}\n"
    )
    async with Flotilla(config=cfg) as fleet, fleet.environment(planned_environment(tmp_path, cfg)) as env:
        services = {s.name: s.instance_id for s in (await env.info()).services}
        await env.set_internet(False)
        assert {platform.egress_of(iid).mode for iid in services.values()} == {"none"}
        await env.set_internet(True)
        assert all(platform.egress_of(iid) == platform.spec_of(iid).external for iid in services.values())
        # Egress changes leave the links alone: the group was connected once, at open.
        [(members, _)] = platform.connect_calls
        assert set(members) == {"main", "db"}

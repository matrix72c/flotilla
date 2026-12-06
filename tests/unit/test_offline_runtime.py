"""Offline policy survives planning, caller overrides, and service wiring at open."""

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
        assert topology is not None and topology.networks == {"default": frozenset({"main", "db"})}
        assert platform.topology_of(services["isolated"]) is None
        assert platform.spec_of(services["isolated"]).group is None
        assert (await env.agent.exec(["true"])).exit_code == 0
    assert fleet.cleanup_report is not None and fleet.cleanup_report.clean


@pytest.mark.asyncio
async def test_switch_external_egress_preserves_open_links(
    tmp_path: Path, deployment: tuple[PlatformConfig, FakePlatform, SharedTree]
) -> None:
    cfg, platform, _ = deployment
    (tmp_path / "environment").mkdir()
    (tmp_path / "task.toml").write_text("[environment]\n")
    (tmp_path / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    image: {APP}\n  db:\n    image: r.io/ns/db@{DIGEST2}\n"
    )
    async with Flotilla(config=cfg) as fleet, fleet.environment(planned_environment(tmp_path, cfg)) as env:
        await env.set_internet(False)
        await env.set_internet(True)
        members, topology, _ = platform.link_calls[0]
        assert set(members) == {"main", "db"}
        assert platform.link_calls == [(members, topology, isolated) for isolated in (False, True, False)]

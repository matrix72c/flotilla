"""A task's network policy survives planning and service wiring at open; phases switch egress both ways."""

from pathlib import Path

import pytest

from flotilla.config import PlatformConfig
from flotilla.platform.base import ExternalPolicy
from flotilla.runtime.client import Fleet
from flotilla.testing.planning import APP, DIGEST2, planned_environment
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as deployment


@pytest.mark.asyncio
# The legacy case declares Harbor's deprecated allow_internet on purpose: it must keep working.
@pytest.mark.filterwarnings("ignore:The 'allow_internet' field is deprecated")
@pytest.mark.parametrize("policy", ['network_mode = "no-network"', "allow_internet = false"])
async def test_no_network_keeps_peers_and_none_keeps_no_peers(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    policy: str,
) -> None:
    cfg, platform, _ = deployment
    source = tmp_path / "offline"
    (source / "environment").mkdir(parents=True)
    (source / "task.toml").write_text(f"[environment]\n{policy}\n")
    (source / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    image: {APP}\n  db:\n    image: r.io/ns/db@{DIGEST2}\n"
        f"  isolated:\n    image: r.io/ns/init@{DIGEST2}\n    network_mode: none\n"
    )
    async with Fleet(config=cfg) as fleet, fleet.environment(planned_environment(source)) as env:
        services = {s.name: s.instance_id for s in (await env.info()).services}
        assert all(platform.spec_of(iid).external.mode == "none" for iid in services.values())
        topology = platform.topology_of(services["main"])
        assert topology is not None
        assert {name: net.members for name, net in topology.networks.items()} == {"default": frozenset({"main", "db"})}
        assert "isolated" not in topology.members()
        assert platform.spec_of(services["isolated"]).group is None
        assert (await env.agent.exec(["true"])).exit_code == 0
        # A phase that is public opens the environment to its own policy; `network_mode: none` stays shut.
        await env.set_egress(ExternalPolicy(mode="any"))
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
    async with Fleet(config=cfg) as fleet, fleet.environment(planned_environment(tmp_path)) as env:
        services = {s.name: s.instance_id for s in (await env.info()).services}
        await env.set_egress(ExternalPolicy(mode="none"))
        assert {platform.egress_of(iid).mode for iid in services.values()} == {"none"}
        await env.set_egress(ExternalPolicy(mode="any"))
        assert all(platform.egress_of(iid) == platform.spec_of(iid).external for iid in services.values())
        # Egress changes leave the links alone: the group was connected once, at open.
        [(members, _)] = platform.connect_calls
        assert set(members) == {"main", "db"}

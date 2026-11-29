"""The owning task environment, driven the way Harbor's trial drives it.

Each test builds the world Harbor would see: a deployment, a task directory named by the run,
and the environment instances a trial creates. The calls follow Harbor's own order -- agent
phase, artifact collection, grading, stop -- so each instance's task resolution, transfers,
and cleanup are exercised on the paths the real caller takes.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

from flotilla import Flotilla
from flotilla.config import PlatformConfig
from flotilla.core import labels
from flotilla.integrations import harbor as harbor_integration
from flotilla.integrations.harbor import FlotillaTaskEnvironment, shutdown
from flotilla.models.plan import TrialPlan
from flotilla.testing.config import toml_file
from flotilla.testing.planning import FakeConfigs
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as runtime_deployment
from flotilla.testing.task import TaskHarness, prepared_source

deployment = runtime_deployment

IMAGE = "example.invalid/unit@sha256:" + "c" * 64
World = tuple[Path, Path, TaskHarness]


@pytest.fixture(autouse=True)
def offline_image_configs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task resolution reads each image's config; these tests are about the Harbor lifecycle."""
    original = Flotilla.__init__

    def patched(self: Flotilla, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        self.image_configs = FakeConfigs()

    monkeypatch.setattr(Flotilla, "__init__", patched)


@pytest.fixture(autouse=True)
def fresh_fleets() -> Iterator[None]:
    harbor_integration._fleets.clear()
    yield
    harbor_integration._fleets.clear()


def world(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    *,
    verifier: bool = False,
    shared_verifier: bool = False,
) -> World:
    """Write one task and the platform file a run's `--ek config` names."""
    cfg, platform, _tree = deployment
    harness = TaskHarness(platform, monkeypatch)
    source = prepared_source(tmp_path, name=name, image=IMAGE, verifier=verifier, shared_verifier=shared_verifier)
    return toml_file(cfg, tmp_path / "platform.toml"), source, harness


def environment(
    target: Path,
    task_dir: Path,
    trial: Path,
    session_id: str,
    *,
    environment_dir: str = "environment",
    **kwargs: Any,
) -> FlotillaTaskEnvironment:
    """Build one environment instance the way Harbor's factory would."""
    return FlotillaTaskEnvironment(
        environment_dir=task_dir / environment_dir,
        environment_name="task",
        session_id=session_id,
        trial_paths=TrialPaths(trial),
        task_env_config=EnvironmentConfig(docker_image=IMAGE),
        config=target,
        **kwargs,
    )


def units(platform: FakePlatform) -> list[str]:
    return [iid for iid in platform.iids() if platform.spec_of(iid).labels.get(labels.ROLE) == labels.ROLE_UNIT]


@pytest.mark.asyncio
async def test_shared_grading_runs_on_the_uploaded_tests(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, source, harness = world(tmp_path, deployment, monkeypatch, "tb1", shared_verifier=True)
    trial = tmp_path / "trial"
    agent = environment(target, source, trial, "tb1__env")
    await agent.start()
    (agent_iid,) = units(harness.platform)
    answer = harness.leave_answer(agent_iid)
    await agent.exec("true")

    # Harbor's shared verifier, in the order _run_shared_verifier issues it: clean the reward
    # paths, upload the tests, run them, read the reward back.
    await agent.exec("rm -f -- /logs/verifier/reward.txt /logs/verifier/reward.json", user="root")
    tests_copy = tmp_path / "tests-copy"
    tests_copy.mkdir()
    (tests_copy / "test.sh").write_text("#!/bin/sh\nexit 0\n")
    await agent.upload_dir(tests_copy, "/tests")  # the real transfer channel, not a mount
    await agent.exec("chmod +x /tests/test.sh", user="root")
    with agent.with_default_user("root"):
        await agent.exec("/tests/test.sh > /logs/verifier/test-stdout.txt 2>&1")
    downloaded = tmp_path / "verifier-logs"
    await agent.download_dir("/logs/verifier", downloaded)
    assert (downloaded / "reward.txt").read_bytes() == b"reward:" + answer

    # The upload landed in the sandbox, and grading read the artifact the agent left.
    assert harness.files[(agent_iid, "/tests/test.sh")] is not None
    (spec,) = harness.verification_specs
    assert spec.argv[2].startswith("/tests/test.sh")

    await agent.stop()
    await shutdown()
    assert harness.platform.instances() == []


@pytest.mark.asyncio
async def test_separate_verifier_instance_opens_its_own_environment(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Harbor's separate mode: both instances own an environment, and each releases its own."""
    target, source, harness = world(tmp_path, deployment, monkeypatch, "tb2", verifier=True)
    trial = tmp_path / "trial"
    agent = environment(target, source, trial, "tb2__env")
    await agent.start()
    (agent_iid,) = units(harness.platform)
    answer = harness.leave_answer(agent_iid)
    await agent.exec("true")

    # Harbor collects the artifacts while the agent environment is still open, then opens the
    # verifier environment beside it.
    artifacts = tmp_path / "collected"
    await agent.download_dir("/logs/artifacts", artifacts)
    verifier = environment(target, source, trial, "tb2__verifier__trial", environment_dir="tests")
    await verifier.start()
    verifier_iid = next(iid for iid in units(harness.platform) if iid != agent_iid)

    # The re-materialized artifacts are uploaded to their original source path.
    await verifier.exec("rm -f -- /logs/verifier/reward.txt /logs/verifier/reward.json", user="root")
    await verifier.upload_dir(artifacts, "/logs/artifacts")
    with verifier.with_default_user("root"):
        await verifier.exec("/tests/test.sh > /logs/verifier/test-stdout.txt 2>&1")
    downloaded = tmp_path / "verifier-logs"
    await verifier.download_dir("/logs/verifier", downloaded)
    assert (downloaded / "reward.txt").read_bytes() == b"reward:" + answer
    assert harness.files[(verifier_iid, "/logs/artifacts/answer.txt")] == answer

    # Harbor stops the verifier environment first, the agent's only afterwards.
    await verifier.stop()
    assert agent_iid in units(harness.platform) and verifier_iid not in units(harness.platform)
    await agent.stop()
    await shutdown()
    assert harness.platform.instances() == []


@pytest.mark.asyncio
async def test_verifier_instance_resolves_its_own_task(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A regrade or cross-process verifier needs no agent instance this process ever opened."""
    target, source, harness = world(tmp_path, deployment, monkeypatch, "tb3", verifier=True)
    verifier = environment(target, source, tmp_path / "trial", "tb3__verifier__trial", environment_dir="tests")
    await verifier.start()
    (verifier_iid,) = units(harness.platform)
    harness.leave_answer(verifier_iid)
    with verifier.with_default_user("root"):
        await verifier.exec("/tests/test.sh > /logs/verifier/test-stdout.txt 2>&1")
    downloaded = tmp_path / "verifier-logs"
    await verifier.download_dir("/logs/verifier", downloaded)
    assert (downloaded / "reward.txt").read_bytes() == b"reward:agent-owned-answer"
    await verifier.stop()
    await shutdown()
    assert harness.platform.instances() == []


@pytest.mark.asyncio
async def test_stop_releases_an_ungraded_environment(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifier disabled or agent failure: no grading, and stop still releases the environment."""
    target, source, harness = world(tmp_path, deployment, monkeypatch, "tb4", shared_verifier=True)
    trial = tmp_path / "trial"
    agent = environment(target, source, trial, "tb4__env")
    await agent.start()
    (agent_iid,) = units(harness.platform)
    harness.leave_answer(agent_iid)
    await agent.exec("true")
    await agent.stop()
    assert units(harness.platform) == []
    await shutdown()
    assert harness.platform.instances() == []


@pytest.mark.asyncio
async def test_task_without_verification_stops_clean(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, source, harness = world(tmp_path, deployment, monkeypatch, "tb5")
    trial = tmp_path / "trial"
    agent = environment(target, source, trial, "tb5__env")
    await agent.start()
    await agent.exec("true")
    await agent.stop()
    await shutdown()
    assert harness.platform.instances() == []


@pytest.mark.asyncio
async def test_verifier_instance_for_a_shared_task_is_rejected(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grading in the agent environment has no separate verifier instance to hand it to."""
    target, source, _ = world(tmp_path, deployment, monkeypatch, "tb6", shared_verifier=True)
    trial = tmp_path / "trial"
    agent = environment(target, source, trial, "tb6__env")
    await agent.start()
    verifier = environment(target, source, trial, "tb6__verifier__trial", environment_dir="tests")
    with pytest.raises(ValueError, match="grades in the agent environment"):
        await verifier.start()
    await agent.stop()
    await shutdown()


@pytest.mark.asyncio
async def test_agent_instance_plans_the_first_environment(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The session id picks the role: without the verifier infix an instance gets main."""
    target, source, harness = world(tmp_path, deployment, monkeypatch, "tb7", verifier=True)
    agent = environment(target, source, tmp_path / "trial", "tb7__env")
    await agent.start()
    (agent_iid,) = units(harness.platform)
    # Main runs the task's own Compose project: its read-only input is uploaded into the sandbox,
    # the single-file bind alongside the directory.
    assert harness.files[(agent_iid, "/input/data.txt")] == b"static input"
    assert harness.files[(agent_iid, "/entry.sh")] == b"#!/bin/sh\nexec /input/test.sh\n"
    await agent.stop()
    await shutdown()


@pytest.mark.asyncio
async def test_task_planning_runs_in_a_thread_off_the_event_loop(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Planning reads the registry with synchronous HTTP; the loop other trials run on must stay free."""
    target, source, harness = world(tmp_path, deployment, monkeypatch, "tb9")
    release = threading.Event()
    planner_threads: list[int] = []
    original = harbor_integration._role_environment

    def blocking(fleet: Flotilla, task_root: Path, *, verifier: bool) -> TrialPlan:
        planner_threads.append(threading.get_ident())
        assert release.wait(5), "the loop was blocked in planning"
        return original(fleet, task_root, verifier=verifier)

    monkeypatch.setattr(harbor_integration, "_role_environment", blocking)
    agent = environment(target, source, tmp_path / "trial", "tb9__env")
    starting = asyncio.ensure_future(agent.start())
    while not planner_threads:  # the planner is blocked in its thread while this loop keeps running
        await asyncio.sleep(0.001)
    release.set()
    await starting
    assert planner_threads[0] != threading.main_thread().ident
    assert len(units(harness.platform)) == 1
    await agent.stop()
    await shutdown()
    assert harness.platform.instances() == []


@pytest.mark.asyncio
async def test_cpu_and_memory_overrides_fold_into_the_trial(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, source, harness = world(tmp_path, deployment, monkeypatch, "tb8", shared_verifier=True)
    agent = environment(target, source, tmp_path / "trial", "tb8__env", override_cpus=2, override_memory_mb=2048)
    await agent.start()
    spec = harness.platform.spec_of(units(harness.platform)[0])
    assert spec.resources.cpu == "2"
    assert spec.resources.memory == "2048Mi"  # canonical form of 2048MiB
    with pytest.raises(ValueError, match="override_storage_mb is unsupported"):
        environment(target, source, tmp_path / "trial", "tb8__env2", override_storage_mb=1024)
    await agent.stop()
    await shutdown()


def test_missing_config_option_names_the_flag(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, source, _ = world(tmp_path, deployment, monkeypatch, "tb10")
    with pytest.raises(ValueError, match="config option is required"):
        FlotillaTaskEnvironment(
            environment_dir=source / "environment",
            environment_name="task",
            session_id="tb10__env",
            trial_paths=TrialPaths(tmp_path / "trial"),
            task_env_config=EnvironmentConfig(docker_image=IMAGE),
        )


def test_preflight_loads_the_platform_and_names_bad_options(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, _, _ = world(tmp_path, deployment, monkeypatch, "tb11")
    FlotillaTaskEnvironment.preflight({"config": str(target)})
    with pytest.raises(ValueError, match="Unknown option"):
        FlotillaTaskEnvironment.preflight({"config": str(target), "bogus": 1})
    with pytest.raises(ValueError, match="cannot read"):
        FlotillaTaskEnvironment.preflight({"config": str(tmp_path / "absent.toml")})

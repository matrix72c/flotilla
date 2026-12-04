"""The Harbor built-ins `harbor_collect` and `harbor_verify` on the fake platform."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from harbor.models.task.task import Task

from flotilla import Flotilla
from flotilla.compose.definition import load_definition
from flotilla.compose.harbor_source import task_environments
from flotilla.config import PlatformConfig
from flotilla.core import labels
from flotilla.models.task import ActorSpec, EnvironmentMode, TaskDefinition
from flotilla.platform.base import ExecResult, ProcessSpec
from flotilla.testing.harbor_local import attach_local_files
from flotilla.testing.planning import APP, planned_task
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as runtime_deployment
from flotilla.testing.task import TaskHarness, prepared_source
from flotilla.verifier import Infra
from flotilla.verifier.harbor import harbor_collect, harbor_verify

deployment = runtime_deployment

REWARDS = b'{"reward": 1.0, "extra": 0.5}'


class Grader(TaskHarness):
    """`test.sh` as the fake platform runs it: writes `reward` to reward.json, or nothing."""

    reward: bytes | None = REWARDS
    reward_file = "reward.json"

    def _grade(self, iid: str, proc: ProcessSpec) -> ExecResult:
        self.verification_specs.append(proc)
        if self.reward is not None:
            self.files[(iid, f"/logs/verifier/{self.reward_file}")] = self.reward
        return ExecResult(0, b"", b"")


def units(platform: FakePlatform) -> list[str]:
    return [iid for iid in platform.iids() if platform.spec_of(iid).labels.get(labels.ROLE) == labels.ROLE_UNIT]


def definition(path: Path, mode: EnvironmentMode) -> TaskDefinition:
    actor = ActorSpec(name="main", service="main", instruction="", timeout_sec=None, user=None)
    return TaskDefinition(
        path=path,
        config=Task(path, disable_verification=True).config,
        actors=(actor,),
        environment_mode=mode,
        setup=None,
        collect=None,
        verify=None,
        task_hash="hash",
    )


@pytest.mark.asyncio
async def test_shared_task_collects_and_verifies_in_main(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, platform, _ = deployment
    harness = Grader(platform, monkeypatch)
    path = prepared_source(tmp_path, name="shared", verifier=False, shared_verifier=True)
    out = tmp_path / "out"
    task = definition(path, "shared")
    async with Flotilla(config=cfg) as fleet:
        main = await fleet.open(planned_task(path, cfg, environments=task_environments)["main"])
        (agent_iid,) = units(platform)
        answer = harness.leave_answer(agent_iid)
        await harbor_collect(task, main, out, config=cfg)
        assert (out / "artifacts/logs/artifacts/answer.txt").read_bytes() == answer
        assert units(platform) == [agent_iid]
        result = await harbor_verify(task, main, out, config=cfg, timeout=30)
        assert result.rewards == {"reward": 1.0, "extra": 0.5}
        assert json.loads((out / "verifier/reward.json").read_text()) == {"reward": 1.0, "extra": 0.5}
        assert harness.files[(agent_iid, "/tests/test.sh")]
        await main.release()


@pytest.mark.asyncio
async def test_separate_task_stops_main_then_verifies_with_the_artifacts(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, platform, _ = deployment
    harness = Grader(platform, monkeypatch)
    path = prepared_source(tmp_path, name="separate", verifier=True)
    out = tmp_path / "out"
    task = definition(path, "separate")
    async with Flotilla(config=cfg) as fleet:
        plans = planned_task(path, cfg, environments=task_environments)
        main = await fleet.open(plans["main"])
        (agent_iid,) = units(platform)
        answer = harness.leave_answer(agent_iid)
        await harbor_collect(task, main, out, config=cfg)
        assert (out / "artifacts/logs/artifacts/answer.txt").read_bytes() == answer
        assert units(platform) == []  # the Actor service was terminated before grading
        verifier = await fleet.open(plans["verifier"])
        (verifier_iid,) = units(platform)
        result = await harbor_verify(task, verifier, out, config=cfg, timeout=30)
        assert result.rewards == {"reward": 1.0, "extra": 0.5}
        assert harness.files[(verifier_iid, "/logs/artifacts/answer.txt")] == answer
        await verifier.release()
        await main.release()


@pytest.mark.asyncio
async def test_tests_that_write_no_reward_are_infra(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, platform, _ = deployment
    harness = Grader(platform, monkeypatch)
    harness.reward = None
    path = prepared_source(tmp_path, name="silent", verifier=False, shared_verifier=True)
    task = definition(path, "shared")
    async with Flotilla(config=cfg) as fleet:
        main = await fleet.open(planned_task(path, cfg, environments=task_environments)["main"])
        with pytest.raises(Infra, match="No reward file"):
            await harbor_verify(task, main, tmp_path / "out", config=cfg, timeout=30)
        await main.release()


def entry(source: str, destination: str, status: str = "ok") -> dict[str, object]:
    return {
        "source": source,
        "destination": destination,
        "type": "file",
        "status": status,
        "service": None,
        "exclude": None,
    }


async def separate_verify(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
    entries: object,
    files: dict[str, bytes] | None = None,
) -> tuple[Grader, str]:
    """Collect, replace the manifest with `entries` (None: delete it) and the host files, then verify."""
    cfg, platform, _ = deployment
    harness = Grader(platform, monkeypatch)
    path = prepared_source(tmp_path, name="manifest", verifier=True)
    out = tmp_path / "out"
    task = definition(path, "separate")
    async with Flotilla(config=cfg) as fleet:
        plans = planned_task(path, cfg, environments=task_environments)
        main = await fleet.open(plans["main"])
        (agent_iid,) = units(platform)
        harness.leave_answer(agent_iid)
        await harbor_collect(task, main, out, config=cfg)
        manifest = out / "artifacts/manifest.json"
        if entries is None:
            manifest.unlink()
        else:
            manifest.write_text(json.dumps(entries))
        for name, data in (files or {}).items():
            (out / name).parent.mkdir(parents=True, exist_ok=True)
            (out / name).write_bytes(data)
        verifier = await fleet.open(plans["verifier"])
        (verifier_iid,) = units(platform)
        try:
            await harbor_verify(task, verifier, out, config=cfg, timeout=30)
        finally:
            await verifier.release()
            await main.release()
    return harness, verifier_iid


@pytest.mark.asyncio
async def test_separate_restores_only_the_manifests_ok_entries(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = [
        entry("/data/custom.txt", "artifacts/custom/answer.txt"),
        entry("/data/failed.txt", "artifacts/failed.txt", "failed"),
        entry("/data/empty.txt", "artifacts/empty.txt", "empty"),
        entry("/data/skipped.txt", "artifacts/skipped.txt", "skipped"),
    ]
    harness, iid = await separate_verify(
        tmp_path, deployment, monkeypatch, entries, {"artifacts/custom/answer.txt": b"custom"}
    )
    assert harness.files[(iid, "/data/custom.txt")] == b"custom"
    # The default convention directory is on the host but not in the manifest, so it is not put back.
    uploaded = {path for owner, path in harness.files if owner == iid}
    assert not uploaded & {"/logs/artifacts/answer.txt", "/data/failed.txt", "/data/empty.txt", "/data/skipped.txt"}


@pytest.mark.parametrize(
    "entries",
    [
        None,
        {},
        [entry("/data/gone.txt", "artifacts/gone.txt")],
        [entry("/data/x.txt", "artifacts/../secret.txt")],
        [{**entry("/data/x", "artifacts/x"), "type": "directory"}],
        [entry("/", "artifacts/x")],
    ],
    ids=["manifest-missing", "not-a-list", "ok-entry-missing", "destination-escapes", "wrong-type", "root-source"],
)
@pytest.mark.asyncio
async def test_separate_refuses_a_manifest_it_cannot_trust(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
    entries: object,
) -> None:
    with pytest.raises(Infra):
        await separate_verify(
            tmp_path, deployment, monkeypatch, entries, {"secret.txt": b"outside", "artifacts/x": b"x"}
        )


@pytest.mark.parametrize(
    ("name", "data", "expected"),
    [
        ("reward.json", b'{"reward": "1"}', None),
        ("reward.json", b'{"reward": NaN}', None),
        ("reward.json", b'{"reward": true}', {"reward": 1.0}),
        ("reward.txt", b"nan", None),
        ("reward.txt", b"inf", None),
        ("reward.txt", b"0.5", {"reward": 0.5}),
    ],
    ids=["json-string", "json-nan", "json-bool", "txt-nan", "txt-inf", "txt-finite"],
)
@pytest.mark.asyncio
async def test_reward_files_are_parsed_by_harbor(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    data: bytes,
    expected: dict[str, float] | None,
) -> None:
    cfg, platform, _ = deployment
    harness = Grader(platform, monkeypatch)
    harness.reward, harness.reward_file = data, name
    path = prepared_source(tmp_path, name="rewards", verifier=False, shared_verifier=True)
    task = definition(path, "shared")
    async with Flotilla(config=cfg) as fleet:
        main = await fleet.open(planned_task(path, cfg, environments=task_environments)["main"])
        if expected is None:
            with pytest.raises(Infra):
                await harbor_verify(task, main, tmp_path / "out", config=cfg, timeout=30)
        else:
            result = await harbor_verify(task, main, tmp_path / "out", config=cfg, timeout=30)
            assert result.rewards == expected
        await main.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shared", "separate"])
@pytest.mark.parametrize("quantity,score", [(b"2", 1), (b"1", 0), (None, None)])
async def test_ordinary_task_grades_real_evidence(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    mode: str,
    quantity: bytes | None,
    score: int | None,
) -> None:
    cfg, platform, _ = deployment
    attach_local_files(platform, tmp_path / "units")
    path = tmp_path / "packing"
    (path / "environment").mkdir(parents=True)
    (path / "tests").mkdir()
    (path / "instruction.md").write_text("Pack two cartons.\n")
    (path / "task.toml").write_text(
        'artifacts = ["/evidence/quantity.txt"]\n'
        f'[environment]\ndocker_image = "{APP}"\n'
        f'[verifier]\nenvironment_mode = "{mode}"\n'
    )
    (path / "tests/test.sh").write_text(
        '#!/bin/sh\nset -eu\ncd "${0%/*}/.."\nqty=$(cat evidence/quantity.txt)\n'
        'if [ "$qty" = 2 ]; then score=1; else score=0; fi\nprintf "%s\\n" "$score" > logs/verifier/reward.txt\n'
    )
    task = load_definition(path, params={})
    plans = planned_task(path, cfg, environments=task_environments)
    out = tmp_path / "trial"
    async with Flotilla(config=cfg) as fleet:
        group = await fleet.open(plans["main"])
        try:
            if quantity is not None:
                await group.service("main").write_file("/evidence/quantity.txt", quantity)
            await harbor_collect(task, group, out, config=cfg)
            if mode == "separate":
                await group.release()
                group = await fleet.open(plans["verifier"])
            if score is None:
                with pytest.raises(Infra, match="No reward file"):
                    await harbor_verify(task, group, out, config=cfg, timeout=30)
            else:
                result = await harbor_verify(task, group, out, config=cfg, timeout=30)
                assert result.rewards == {"reward": score}
                assert (out / "artifacts/evidence/quantity.txt").read_bytes() == quantity
        finally:
            await group.release()


@pytest.mark.asyncio
async def test_unbound_placeholders_are_refused_before_the_host_environment_is_read(
    tmp_path: Path,
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FLOTILLA_FAKE_HOST_VALUE", "leaked")
    cfg, platform, _ = deployment
    harness = Grader(platform, monkeypatch)
    path = prepared_source(tmp_path, name="unbound", verifier=False, shared_verifier=True)
    task = definition(path, "shared")
    async with Flotilla(config=cfg) as fleet:
        main = await fleet.open(planned_task(path, cfg, environments=task_environments)["main"])
        task.config.verifier.env = {"TOKEN": "${FLOTILLA_FAKE_HOST_VALUE}"}
        with pytest.raises(ValueError, match="unbound"):
            await harbor_verify(task, main, tmp_path / "out", config=cfg, timeout=30)
        task.config.environment.env = {"TOKEN": "${FLOTILLA_FAKE_HOST_VALUE}"}
        with pytest.raises(ValueError, match="unbound"):
            await harbor_collect(task, main, tmp_path / "out", config=cfg)
        assert harness.verification_specs == []
        await main.release()

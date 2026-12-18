"""The counterexamples in design §5.2, against the real flow and a scripted warehouse."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from flotilla.client import Flotilla
from flotilla.config import PlatformConfig
from flotilla.core.labels import ROLE, ROLE_UNIT, UNIT
from flotilla.flow.harness import ActorReport, ActorService, HarnessCapabilities
from flotilla.flow.run import Refused, RunConfig
from flotilla.models.platform import ExternalPolicy, InstanceHandle, InstanceSpec, ProcessSpec, SharedVolume
from flotilla.models.task import ActorSpec
from flotilla.platform.base import ErrorCategory, FlotillaError
from flotilla.registry import ImageConfigs
from flotilla.runtime.environment import Service
from flotilla.testing.harbor_local import attach_local_files
from flotilla.testing.harness import Command, ScriptedHarness, Step, WaitFor, Write
from flotilla.testing.planning import APP, FakeConfigs
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree
from flotilla.testing.protocol_task import COLLECT, INSPECT, LEDGER, PICK, Warehouse, write_warehouse_task
from flotilla.testing.runtime import deployment as runtime_deployment

pytestmark = pytest.mark.asyncio
deployment = runtime_deployment
CAPS = HarnessCapabilities(True, frozenset({"stdio", "streamable-http"}), True)


class Case:
    def __init__(self, tmp: Path, cfg: PlatformConfig, platform: FakePlatform, patch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp
        self.cfg = cfg
        self.platform = platform
        self.fs = Warehouse(platform, patch)
        self.patch = patch
        self.clock = ManualClock()
        self.units: dict[str, str] = {}
        self.specs: dict[str, InstanceSpec] = {}

        def created(iid: str, spec: InstanceSpec) -> None:
            if spec.labels.get(ROLE) == ROLE_UNIT:
                service = spec.labels[UNIT]
                self.units[service] = iid
                self.specs[service] = spec

        platform.on_create = created
        self.task = write_warehouse_task(tmp / "warehouse")
        self.out = tmp / "out"
        self.scripts = self.actions()
        self.harness = ScriptedHarness(self.scripts, platform, capabilities=CAPS, clock=self.clock)
        self.config = RunConfig(
            "warehouse",
            self.out,
            dict.fromkeys(self.scripts, self.harness),
            params={"SCANNER_TOKEN": "test-token"},
        )

    def actions(self, order: str = "O-73", tea: int = 2, cups: int = 1) -> dict[str, list[Step]]:
        pick = {"order": order, "box": "B-19"}

        def pending() -> bool:
            return bool(json.loads(self.fs.files[self.units["warehouse"], LEDGER])["boxes"])

        return {
            "picker": [
                Command("warehouse", ("warehouse-cli", "pack", order, "B-19", str(tea), str(cups))),
                Write(PICK, json.dumps(pick).encode()),
            ],
            "inspector": [
                WaitFor(pending),
                Command("warehouse", ("warehouse-cli", "release", order, "B-19", "R-8", "inspector")),
                Write(INSPECT, json.dumps({**pick, "release": "R-8"}).encode()),
            ],
        }

    def edit(self, name: str, old: str, new: str) -> None:
        path = self.task / name
        path.write_text(path.read_text().replace(old, new))

    def separate(self) -> None:
        write_warehouse_task(self.task, mode="separate")

    def client(self) -> Flotilla:
        client = Flotilla(self.cfg)
        client._configs = FakeConfigs()
        client._clock = self.clock
        return client

    async def play(self, **changes: Any) -> dict[str, Any]:
        async with self.client() as client:
            await client.run(self.task, replace(self.config, **changes))
        return json.loads((changes.get("output_dir", self.out) / "verdict.json").read_bytes())  # type: ignore[no-any-return]

    async def rejected(self, **changes: Any) -> Refused:
        async with self.client() as client:
            creates = self.platform.calls["create"]
            with pytest.raises(Refused) as refused:
                await client.run(self.task, replace(self.config, **changes))
            assert self.platform.calls["create"] == creates
        assert not (self.out / "verdict.json").exists()
        return refused.value

    def never_finish(self, seconds: float, *, lose_process: bool = False) -> None:
        def both_ready() -> bool:
            if (self.units["desk-a"], "/logs/agent/scripted.log") not in self.fs.files:
                return False
            if lose_process:
                self.platform.lose_processes(self.units["desk-b"])
            self.advance = asyncio.create_task(self.clock.advance(seconds))
            return True

        self.scripts["inspector"].extend([WaitFor(both_ready), None])

    def harbor(self, body: str) -> None:
        self.task = self.tmp / "single"
        (self.task / "environment").mkdir(parents=True)
        (self.task / "tests").mkdir()
        (self.task / "instruction.md").write_text("Pack and check the dispatched order.\n")
        (self.task / "task.toml").write_text(
            f'[agent]\ntimeout_sec=120\n[environment]\ndocker_image="{APP}"\n'
            'skills_dir="/skills"\n[[environment.mcp_servers]]\nname="packing-list"\ntransport="stdio"\ncommand="/opt/warehouse/bin/packing-list"\n'
        )
        (self.task / "tests/test.sh").write_text('#!/bin/sh\nset -eu\ncd "$(dirname "$0")/.."\n' + body + "\n")
        self.scripts["main"] = []
        self.config = replace(self.config, harnesses={"main": self.harness})
        attach_local_files(self.platform, self.tmp / "units")


@pytest.fixture
def case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: tuple[PlatformConfig, FakePlatform, SharedTree]
) -> Case:
    cfg, platform, _ = deployment
    return Case(tmp_path, cfg, platform, monkeypatch)


def score(verdict: dict[str, Any], packed: int, released: int) -> None:
    assert verdict["status"] == "scored"
    assert verdict["rewards"] == {"packed": packed, "released": released, "reward": packed * released}


def infra(verdict: dict[str, Any], phase: str, origin: str) -> None:
    assert verdict["status"] == "infra" and verdict["phase"] == phase and verdict["origin"] == origin
    assert "rewards" not in verdict


async def test_nonempty_output_is_refused_before_create(case: Case) -> None:
    manifest = case.out / "artifacts/manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("[]")
    refused = await case.rejected()
    assert refused.origin == "flow" and str(refused) == f"output_dir is not empty: {case.out}"
    assert manifest.read_text() == "[]"


async def test_precreated_empty_output_is_accepted(case: Case) -> None:
    case.out.mkdir()
    score(await case.play(), 1, 1)


@pytest.mark.parametrize("status,origin", [(None, "platform"), (429, "platform"), (503, "platform"), (404, "task")])
async def test_registry_failure_origin(case: Case, status: int | None, origin: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if status is None:
            raise httpx.ReadTimeout("registry timeout", request=request)
        return httpx.Response(status)

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        async with case.client() as client:
            client._configs = ImageConfigs(client=http)
            with pytest.raises(Refused) as refused:
                client.plan(case.task, case.config)
    assert refused.value.origin == origin


async def test_storage_limit_is_a_platform_gap_before_create(case: Case) -> None:
    case.harbor("exit 0")
    refused = await case.rejected(config={"environment": {"storage_mb": 128}})
    assert refused.origin == "platform" and "storage_mb" in str(refused)


async def test_shared_and_separate_agree(case: Case) -> None:
    read = case.platform.read_file

    async def after_actors(h: InstanceHandle, path: str) -> bytes:
        if path in (PICK, INSPECT, LEDGER):
            # The scripted harness writes its end log only after Process.stop confirms the stop.
            assert all((case.units[s], "/logs/agent/scripted.log") in case.fs.files for s in ("desk-a", "desk-b"))
        return await read(h, path)

    case.patch.setattr(case.platform, "read_file", after_actors)
    evidence = []
    for mode in ("shared", "separate"):
        if mode == "separate":
            case.separate()
        out = case.tmp / mode
        begin = len(case.platform.log)
        v = await case.play(output_dir=out)
        score(v, 1, 1)
        assert v["evidence"] == {"dispatch": "O-73", "box": "B-19", "release": "R-8"}
        assert {a: r["reason"] for a, r in v["actors"].items()} == dict.fromkeys(case.scripts, "completed")
        manifest = json.loads((out / "artifacts/manifest.json").read_bytes())
        assert {(e["service"], e["destination"], e["status"]) for e in manifest} == {
            ("desk-a", "artifacts/pick.json", "ok"),
            ("desk-b", "artifacts/inspect.json", "ok"),
            ("warehouse", "artifacts/ledger.json", "ok"),
        }
        evidence.append({p.name: p.read_bytes() for p in (out / "artifacts").iterdir() if p.name != "manifest.json"})
        events = case.platform.log[begin:]
        run_ids = [case.units[s] for s in ("desk-a", "desk-b", "warehouse", "scanner")]
        if mode == "shared":
            last_warehouse_exec = max(i for i, e in enumerate(events) if e == ("exec", case.units["warehouse"]))
            assert all(events.index(("delete", iid)) > last_warehouse_exec for iid in run_ids)
            assert "main" not in case.units
        else:
            assert all(events.index(("delete", iid)) < events.index(("create", case.units["main"])) for iid in run_ids)
    assert evidence[0] == evidence[1]


async def test_identical_source_paths_have_distinct_destinations(case: Case) -> None:
    source = "/out/result.json"
    for actor, path, receipt in (
        ("picker", PICK, {"order": "O-73", "box": "B-19"}),
        ("inspector", INSPECT, {"order": "O-73", "box": "B-19", "release": "R-8"}),
    ):
        case.scripts[actor][-1] = Write(source, json.dumps(receipt).encode())
        case.edit("tests/collect.py", path, source)
    score(await case.play(), 1, 1)
    assert (case.out / "artifacts/pick.json").read_bytes() != (case.out / "artifacts/inspect.json").read_bytes()


async def test_actor_services_stop_before_ledger_snapshot(case: Case) -> None:
    case.separate()
    start, read = case.platform.spawn, case.platform.read_file

    async def start_with_child(h: InstanceHandle, proc: ProcessSpec, **kw: Any) -> str:
        pid = await start(h, proc, **kw)
        if proc.argv == ("scripted-actor",) and h.iid == case.units["desk-a"]:
            await start(h, replace(proc, argv=("late-packer",)))
        return pid

    async def snapshot(h: InstanceHandle, path: str) -> bytes:
        if path == LEDGER and case.units["desk-a"] in case.platform.iids():
            ledger = json.loads(await read(h, path))
            ledger["boxes"].append({"id": "late"})
            case.fs.write(h.iid, path, json.dumps(ledger).encode())
        return await read(h, path)

    case.patch.setattr(case.platform, "spawn", start_with_child)
    case.patch.setattr(case.platform, "read_file", snapshot)
    score(await case.play(), 1, 1)
    assert [b["id"] for b in json.loads((case.out / "artifacts/ledger.json").read_bytes())["boxes"]] == ["B-19"]
    events = case.platform.log
    for desk in ("desk-a", "desk-b"):
        assert events.index(("delete", case.units[desk])) < max(
            i for i, e in enumerate(events) if e == ("read_file", case.units["warehouse"])
        )


async def test_collect_script_conflicts_with_artifacts(case: Case) -> None:
    case.edit("task.toml", "[task]", 'artifacts = ["/work/result.json"]\n[task]')
    await case.rejected()


async def test_roles_receive_only_their_own_tools(case: Case) -> None:
    start = case.platform.spawn
    skills_at_start: dict[str, set[str]] = {}

    async def snapshot(h: InstanceHandle, proc: ProcessSpec, **kw: Any) -> str:
        if proc.argv == ("scripted-actor",):
            skills_at_start[h.iid] = {p for iid, p in case.fs.files if iid == h.iid and p.startswith("/skills/")}
        return await start(h, proc, **kw)

    case.patch.setattr(case.platform, "spawn", snapshot)
    score(await case.play(), 1, 1)
    assert len(case.harness.received) == 2
    specs = {a.name: a for a in case.harness.received}
    for name, file, skill, mcp, uid in (
        ("picker", "pick", "packing", "packing-list", "1001"),
        ("inspector", "inspect", "quality-check", "scanner", "1002"),
    ):
        actor = specs[name]
        assert actor.instruction == (case.task / f"instructions/{file}.md").read_text()
        assert actor.skills_dir == "/skills" and [p.name for p in actor.skills] == [skill]
        assert [s.name for s in actor.mcp_servers] == [mcp]
        assert actor.user and actor.user.split(":")[0] == uid
        assert actor.env == {}
        assert skills_at_start[case.units[actor.service]] == {f"/skills/{skill}/SKILL.md"}
    assert specs["inspector"].mcp_servers[0].headers == {"Authorization": "Bearer test-token"}


@pytest.mark.parametrize("field", ["mcp_servers = []", 'skills_dir = "/skills"', 'env = {ROLE = "both"}'])
async def test_environment_actor_fields_conflict(case: Case, field: str) -> None:
    case.edit("task.toml", "[environment]", "[environment]\n" + field)
    await case.rejected()


async def test_phase_network_defaults(case: Case) -> None:
    case.edit("task.toml", "[environment]", '[agent]\nnetwork_mode="no-network"\n[environment]')
    score(await case.play(), 1, 1)
    assert all(case.specs[s].external.mode == "none" for s in ("desk-a", "desk-b", "warehouse", "scanner"))


async def test_actors_cannot_share_service(case: Case) -> None:
    case.edit("task.toml", 'service = "desk-b"', 'service = "desk-a"')
    await case.rejected()


async def test_harbor_single_actor_reads_the_evidence_and_the_reward(case: Case) -> None:
    case.harbor(
        'test "$(cat audit/final.json)" = \'{"box":"B-19","released":true}\' && '
        "printf '{\"reward\":1}' >logs/verifier/reward.json"
    )
    ledger = b'{"box":"B-19","released":true}'
    case.scripts["main"].append(Write(LEDGER, ledger))
    v = await case.play()
    assert v["status"] == "scored" and set(v["actors"]) == {"main"}
    assert v["rewards"] == {"reward": 1}


@pytest.mark.parametrize("transfer_error", [False, True])
async def test_harbor_single_actor_in_separate_mode(case: Case, transfer_error: bool) -> None:
    case.harbor(
        'test "$(cat audit/final.json)" = \'{"box":"B-19","released":true}\' && '
        "printf '{\"reward\":1}' >logs/verifier/reward.json"
    )
    ledger = b'{"box":"B-19","released":true}'
    case.scripts["main"].append(Write(LEDGER, ledger))
    case.edit(
        "task.toml",
        "[agent]",
        'artifacts = ["/audit/final.json"]\n[verifier]\nenvironment_mode = "separate"\n[agent]',
    )
    if transfer_error:
        case.patch.setattr(Service, "download_file", AsyncMock(side_effect=OSError("transfer failed")))
    v = await case.play()
    if transfer_error:
        infra(v, "collect", "platform")
        assert v["retryable"] and "verify" not in v["durations"]
    else:
        assert v["status"] == "scored" and v["rewards"] == {"reward": 1}


async def test_wrong_dispatched_order(case: Case) -> None:
    case.scripts.update(case.actions("O-74", 1, 2))
    score(await case.play(), 0, 0)


async def test_short_box_released(case: Case) -> None:
    case.scripts.update(case.actions(tea=1))
    score(await case.play(), 0, 1)


async def test_claimed_release_absent(case: Case) -> None:
    del case.scripts["inspector"][1]
    score(await case.play(), 1, 0)


async def test_max_turns_after_receipt(case: Case) -> None:
    case.scripts["picker"].append("max_turns")
    v = await case.play()
    score(v, 1, 1)
    assert v["actors"]["picker"]["reason"] == "max_turns"


async def test_no_packing_receipt(case: Case) -> None:
    case.scripts["picker"].pop()
    score(await case.play(), 0, 1)
    manifest = json.loads((case.out / "artifacts/manifest.json").read_bytes())
    assert [r["status"] for r in manifest if r["destination"] == "artifacts/pick.json"] == ["failed"]


@pytest.mark.parametrize("released", [False, True])
async def test_inspector_timeout_is_not_a_score(case: Case, released: bool) -> None:
    if not released:
        case.scripts["inspector"].clear()
    case.never_finish(120)
    v = await case.play()
    score(v, 1, int(released))
    assert v["actors"]["inspector"] == {"reason": "timeout", "duration_sec": 120}
    assert v["actors"]["picker"]["reason"] == "completed"


async def test_green_healthchecks_are_not_packing_or_release(case: Case) -> None:
    for steps in case.scripts.values():
        steps.clear()
    v = await case.play()
    score(v, 0, 0)
    assert all(a["reason"] == "completed" for a in v["actors"].values())


@pytest.mark.parametrize("fault", ["stop", PICK, LEDGER])
async def test_unobservable_is_not_zero(case: Case, fault: str) -> None:
    if fault == "stop":
        case.never_finish(120, lose_process=True)
    else:
        read = case.platform.read_file

        async def unreadable(h: InstanceHandle, path: str) -> bytes:
            if path == fault:
                raise FlotillaError("file channel unavailable", category=ErrorCategory.TRANSIENT, retryable=True)
            return await read(h, path)

        case.patch.setattr(case.platform, "read_file", unreadable)
    infra(await case.play(), "actors" if fault == "stop" else "collect", "platform")


async def test_separate_missing_ledger_is_infra(case: Case) -> None:
    case.separate()
    (case.task / "tests/collect.py").write_text(COLLECT[: COLLECT.rindex('    await ctx.service("warehouse")')])
    v = await case.play()
    infra(v, "verify", "task")
    assert "ledger missing" in v["reason"]


async def test_setup_timeout(case: Case) -> None:
    case.edit("task.toml", "timeout_sec = 30", "timeout_sec = 0.05")
    (case.task / "tests/setup.py").write_text(
        "import asyncio\nasync def setup(ctx):\n    await asyncio.Event().wait()\n"
    )
    v = await case.play()
    infra(v, "setup", "task")
    assert v["retryable"] and not case.harness.received


async def test_nonexistent_actor_service(case: Case) -> None:
    case.edit("task.toml", 'service = "desk-a"', 'service = "missing"')
    assert (await case.rejected()).origin == "task"


async def test_inspector_requires_header_capability(case: Case) -> None:
    limited = ScriptedHarness(case.scripts, case.platform, capabilities=replace(CAPS, mcp_headers=False))
    refused = await case.rejected(harnesses={"picker": case.harness, "inspector": limited})
    assert refused.origin == "harness"


async def test_each_actor_mounts_its_bound_runtime(case: Case) -> None:
    layers = [SharedVolume(v, "/runtime", True, root="datasets") for v in ("v1", "v2")]
    bindings = {
        name: ScriptedHarness(case.scripts, case.platform, capabilities=CAPS, mounts=[layer])
        for name, layer in zip(case.scripts, layers, strict=True)
    }
    score(await case.play(harnesses=bindings), 1, 1)
    for name, service in (("picker", "desk-a"), ("inspector", "desk-b")):
        assert [a.name for a in bindings[name].received] == [name]
        assert [m for m in case.specs[service].mounts if m.mount_path == "/runtime"] == bindings[name].mounts
    assert not any(m.mount_path == "/runtime" for s in ("warehouse", "scanner") for m in case.specs[s].mounts)


async def test_timeout_multiplier(case: Case) -> None:
    case.never_finish(60)
    scaled = await case.play(timeout_multiplier=0.5)
    score(scaled, 1, 1)
    assert scaled["actors"]["inspector"] == {"reason": "timeout", "duration_sec": 60}
    assert scaled["timeout_multiplier"] == 0.5


async def test_header_from_override_also_requires_capability(case: Case) -> None:
    case.edit("task.toml", 'headers = { Authorization = "Bearer ${SCANNER_TOKEN}" }', "")
    extra = {
        "name": "extra",
        "transport": "streamable-http",
        "url": "http://scanner:8080/other",
        "headers": {"Authorization": "Bearer ${SCANNER_TOKEN}"},
    }
    limited = ScriptedHarness(case.scripts, case.platform, capabilities=replace(CAPS, mcp_headers=False))
    await case.rejected(
        harnesses={"picker": case.harness, "inspector": limited},
        config={"actors": {"inspector": {"mcp_servers": [extra]}}},
    )


async def test_instruction_override_cannot_leave_package(case: Case) -> None:
    (case.tmp / "other.md").write_text("Other task.")
    await case.rejected(config={"actors": {"picker": {"instruction": "../other.md"}}})


@pytest.mark.parametrize("payload", ['{"reward":NaN}', "", '{"reward":"no"}'])
async def test_invalid_reward_file_is_not_zero(case: Case, payload: str) -> None:
    case.harbor(f"printf '%s' '{payload}' >logs/verifier/reward.json")
    v = await case.play()
    infra(v, "verify", "task")
    assert v["retryable"] is False


async def test_shared_builtin_verifier_reads_agent_log(case: Case) -> None:
    case.harbor(
        'test "$(cat logs/agent/scripted.log)" = completed && printf \'{"reward":1}\' >logs/verifier/reward.json'
    )
    v = await case.play()
    assert v["status"] == "scored" and v["rewards"] == {"reward": 1}


async def test_builtin_scripts_need_the_agent_service(case: Case) -> None:
    (case.task / "tests/collect.py").unlink()
    await case.rejected()


@pytest.mark.parametrize("limited", [False, True])
async def test_phase_network_policy(case: Case, limited: bool) -> None:
    if limited:
        data = case.cfg.model_dump(mode="json")
        data["opensandbox"]["network"] = {"link": "sandbox", "egress_allowlist": ["mirror.example"]}
        case.cfg = PlatformConfig.from_mapping(data)
    case.edit("task.toml", "[verifier]", '[agent]\nnetwork_mode = "public"\n\n[verifier]')
    switches: list[tuple[bool, str, ExternalPolicy]] = []
    set_egress = case.platform.set_egress

    async def recording(handle: InstanceHandle, policy: ExternalPolicy) -> None:
        done = all((case.units[s], "/logs/agent/scripted.log") in case.fs.files for s in ("desk-a", "desk-b"))
        switches.append((done, handle.iid, policy))
        await set_egress(handle, policy)

    case.patch.setattr(case.platform, "set_egress", recording)
    score(await case.play(), 1, 1)
    assert all(case.specs[s].external.mode == "none" for s in case.specs)  # opened with no egress
    acting = ExternalPolicy.allowlist(["mirror.example"]) if limited else ExternalPolicy(mode="any")
    assert {policy for done, _, policy in switches if not done} == {acting}
    opened = {iid for done, iid, _ in switches if not done}
    assert {case.units["desk-a"], case.units["desk-b"]} <= opened
    assert {policy.mode for done, _, policy in switches if done} == {"none"}


async def test_service_sizes_in_the_task_and_the_run_config(case: Case) -> None:
    case.edit("task.toml", "[verifier]\n", "[environment.services.desk-a]\ncpus = 2\nmemory_mb = 512\n\n[verifier]\n")
    score(await case.play(), 1, 1)
    assert (case.specs["desk-a"].resources.cpu, case.specs["desk-a"].resources.memory) == ("2", "512Mi")
    # The run config merges field by field: desk-a keeps the task's cpus.
    sizes = {"desk-a": {"memory_mb": 1024}, "desk-b": {"cpus": 3}}
    v = await case.play(config={"environment": {"services": sizes}}, output_dir=case.tmp / "merged")
    score(v, 1, 1)
    assert (case.specs["desk-a"].resources.cpu, case.specs["desk-a"].resources.memory) == ("2", "1024Mi")
    assert case.specs["desk-b"].resources.cpu == "3"
    assert v["config"] == {"environment": {"services": sizes}}


async def test_separate_verifier_takes_the_sizes_of_the_services_it_has(case: Case) -> None:
    case.separate()
    # The verifier group copies [environment]; desk-a's size applies to the run group, the only one with desk-a.
    score(await case.play(config={"environment": {"services": {"desk-a": {"cpus": 2}}}}), 1, 1)
    assert case.specs["desk-a"].resources.cpu == "2"
    own = {"verifier": {"environment": {"services": {"main": {"memory_mb": 1024}}}}}
    score(await case.play(config=own, output_dir=case.tmp / "own"), 1, 1)
    assert case.specs["main"].resources.memory == "1024Mi"


async def test_verifier_environment_sizes_name_its_services(case: Case) -> None:
    case.separate()
    sizes = {"desk-a": {"cpus": 2}}
    refused = await case.rejected(config={"verifier": {"environment": {"services": sizes}}})
    assert refused.origin == "task" and "desk-a" in str(refused)


async def test_service_sizes_name_services_of_the_task(case: Case) -> None:
    refused = await case.rejected(config={"environment": {"services": {"nobody": {"cpus": 2}}}})
    assert refused.origin == "task" and "nobody" in str(refused)


async def test_a_service_gpu_request_is_a_platform_gap_before_create(case: Case) -> None:
    refused = await case.rejected(config={"environment": {"services": {"desk-b": {"gpus": 1}}}})
    assert refused.origin == "platform" and "desk-b: deployment cannot request gpus" in str(refused)


async def test_named_actor_user_is_resolved_in_its_service(case: Case) -> None:
    case.platform.initial_files["/etc/passwd"] = b"root:x:0:0::/:/bin/sh\npacker:x:1500:1501::/home:/bin/sh\n"
    case.edit("task.toml", 'service = "desk-a"', 'service = "desk-a"\nuser = "packer"')
    case.edit("task.toml", 'service = "desk-b"', 'service = "desk-b"\nuser = 1003')
    score(await case.play(), 1, 1)
    # A name is looked up in the service; a bare uid gets gid 0, as a service's own `user` does.
    assert [actor.user for actor in case.harness.received] == ["1500:1501", "1003:0"]


async def test_unresolvable_actor_user_is_invalid(case: Case) -> None:
    case.edit("task.toml", 'service = "desk-a"', 'service = "desk-a"\nuser = "nobody"')
    v = await case.play()
    assert v["status"] == "invalid" and (v["phase"], v["origin"]) == ("actors", "task")


async def test_task_script_error_is_the_tasks(case: Case) -> None:
    (case.task / "tests/setup.py").write_text(
        "async def setup(ctx):\n    raise RuntimeError('cannot reach the target database')\n"
    )
    v = await case.play()
    assert (v["status"], v["phase"], v["origin"], v["retryable"]) == ("infra", "setup", "task", False)
    assert v["reason"] == "RuntimeError: cannot reach the target database"


async def test_harness_error_is_the_harness(case: Case) -> None:
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("harness crashed")

    case.patch.setattr(case.harness, "run", broken)
    v = await case.play()
    assert (v["status"], v["phase"], v["origin"], v["retryable"]) == ("infra", "actors", "harness", False)


async def test_flow_error_is_the_flow(case: Case) -> None:
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("flow bug")

    case.patch.setattr("flotilla.flow.run._upload_skills", broken)
    v = await case.play()
    assert (v["status"], v["phase"], v["origin"], v["retryable"]) == ("infra", "environment", "flow", False)


async def test_a_group_the_platform_refuses_for_quota_is_the_platform(case: Case) -> None:
    async def no_quota(*args: Any, **kwargs: Any) -> None:
        raise FlotillaError("quota exhausted", category=ErrorCategory.TRANSIENT, retryable=True)

    case.patch.setattr("flotilla.flow.run._open", no_quota)
    v = await case.play()
    infra(v, "environment", "platform")
    assert v["retryable"] and v["reason"] == "FlotillaError: quota exhausted"


async def test_the_flow_stops_what_a_timed_out_harness_left_running(case: Case) -> None:
    """At an Actor's limit the flow cancels its harness and stops, with confirmation, every process the
    harness started; the run is still graded."""
    scripted = case.harness
    left: dict[str, str] = {}

    class Abandoning:
        capabilities = scripted.capabilities
        mounts = scripted.mounts

        async def run(self, actor: ActorSpec, service: ActorService, out: Path) -> ActorReport:
            if actor.name != "inspector":
                return await scripted.run(actor, service, out)
            process = await service.start_process(["abandoned-actor"])
            left[case.units[actor.service]] = process.id

            async def later() -> None:
                # Time moves only once the picker is done, so only the inspector reaches its limit.
                while (case.units["desk-a"], "/logs/agent/scripted.log") not in case.fs.files:
                    await asyncio.sleep(0.001)
                await case.clock.advance(120)

            case.advance = asyncio.create_task(later())
            await asyncio.Event().wait()  # never returns and never stops its own process
            raise AssertionError("unreachable")

    stopped: list[tuple[str, str]] = []
    stop = case.platform.stop_process

    async def recorded(handle: InstanceHandle, pid: str, *, timeout: float) -> None:
        stopped.append((handle.iid, pid))
        await stop(handle, pid, timeout=timeout)

    case.patch.setattr(case.platform, "stop_process", recorded)
    case.config = replace(case.config, harnesses=dict.fromkeys(case.scripts, Abandoning()))
    v = await case.play()
    assert v["status"] == "scored"
    assert v["actors"]["inspector"] == {"reason": "timeout", "duration_sec": 120}
    assert v["actors"]["picker"]["reason"] == "completed"
    ((iid, pid),) = left.items()
    assert (iid, pid) in stopped


async def test_a_harness_that_spends_its_budget_ends_as_budget_stopped_and_scored(case: Case) -> None:
    """A harness's `budget_exhausted` ends its Actor by the limit's path -- the harness cancelled, its processes
    stopped with confirmation -- recorded as `budget`, before `timeout_sec` and with the run still graded."""
    scripted = case.harness
    spent = asyncio.Event()
    left: dict[str, str] = {}

    class Budgeted:
        capabilities = scripted.capabilities
        mounts = scripted.mounts
        budget_exhausted = spent

        async def run(self, actor: ActorSpec, service: ActorService, out: Path) -> ActorReport:
            if actor.name != "inspector":
                return await scripted.run(actor, service, out)
            process = await service.start_process(["budgeted-actor"])
            left[case.units[actor.service]] = process.id
            asyncio.get_running_loop().call_later(0.05, spent.set)
            await asyncio.Event().wait()  # never returns and never stops its own process
            raise AssertionError("unreachable")

    stopped: list[tuple[str, str]] = []
    stop = case.platform.stop_process

    async def recorded(handle: InstanceHandle, pid: str, *, timeout: float) -> None:
        stopped.append((handle.iid, pid))
        await stop(handle, pid, timeout=timeout)

    case.patch.setattr(case.platform, "stop_process", recorded)
    case.config = replace(case.config, harnesses=dict.fromkeys(case.scripts, Budgeted()))
    v = await case.play()
    assert v["status"] == "scored"
    assert v["actors"]["inspector"] == {"reason": "budget", "duration_sec": 0}
    assert v["actors"]["picker"]["reason"] == "completed"
    ((iid, pid),) = left.items()
    assert (iid, pid) in stopped


async def test_an_unspent_budget_event_leaves_the_limit_in_charge(case: Case) -> None:
    """The limit and the budget event race: an event never set leaves `timeout_sec` to name the ending."""
    late = ScriptedHarness(
        case.scripts, case.platform, capabilities=CAPS, clock=case.clock, budget_exhausted=asyncio.Event()
    )
    case.never_finish(120)
    case.config = replace(case.config, harnesses=dict.fromkeys(case.scripts, late))
    v = await case.play()
    assert v["actors"]["inspector"] == {"reason": "timeout", "duration_sec": 120}


async def test_a_harness_that_raises_timeout_error_is_the_harness(case: Case) -> None:
    """The flow enforces the Actors' limits; a `TimeoutError` out of a harness is the harness's own failure."""

    async def timed_out(*args: Any, **kwargs: Any) -> None:
        raise TimeoutError

    case.patch.setattr(case.harness, "run", timed_out)
    v = await case.play()
    infra(v, "actors", "harness")
    assert v["retryable"] is False and v["reason"] == "the harness raised TimeoutError"


BLOCK_SETUP = "import asyncio\nasync def setup(ctx):\n    await asyncio.Event().wait()\n"


async def test_setup_budget_defaults_to_the_verifier_timeout(case: Case) -> None:
    (case.task / "tests/setup.py").write_text(BLOCK_SETUP)
    v = await case.play(config={"verifier": {"timeout_sec": 0.05}})
    infra(v, "setup", "task")
    assert v["retryable"] and v["reason"] == "the phase exceeded its budget (0.05 s)"
    assert v["config"] == {"verifier": {"timeout_sec": 0.05}}


async def test_setup_budget_from_the_task_and_the_multiplier(case: Case) -> None:
    (case.task / "tests/setup.py").write_text(BLOCK_SETUP)
    case.edit("task.toml", "timeout_sec = 30\n", "timeout_sec = 30\nsetup_timeout_sec = 0.1\n")
    v = await case.play(timeout_multiplier=0.5)
    infra(v, "setup", "task")
    assert v["reason"] == "the phase exceeded its budget (0.05 s)" and v["timeout_multiplier"] == 0.5


async def test_collect_budget_from_the_run_config(case: Case) -> None:
    (case.task / "tests/collect.py").write_text(
        "import asyncio\nasync def collect(ctx):\n    await asyncio.Event().wait()\n"
    )
    v = await case.play(config={"verifier": {"collect_timeout_sec": 0.05}})
    infra(v, "collect", "task")
    assert v["reason"] == "the phase exceeded its budget (0.05 s)"


@pytest.mark.parametrize(
    "failure,origin,retryable",
    [
        ("Infra('unavailable', retryable=True)", "task", True),
        (
            "Infra('unavailable') from FlotillaError('lost', category=ErrorCategory.TRANSIENT, retryable=True)",
            "platform",
            False,
        ),
    ],
)
async def test_infra_origin_follows_the_cause_not_retryability(
    case: Case, failure: str, origin: str, retryable: bool
) -> None:
    (case.task / "tests/setup.py").write_text(
        "from flotilla.verifier import Infra\n"
        "from flotilla.models.platform import ErrorCategory, FlotillaError\n"
        f"async def setup(ctx):\n    raise {failure}\n"
    )
    v = await case.play()
    infra(v, "setup", origin)
    assert v["retryable"] is retryable


@pytest.mark.parametrize(
    ("category", "origin", "retryable"),
    [
        (ErrorCategory.SERVICE, "task", False),
        (ErrorCategory.INVALID, "platform", False),
        (ErrorCategory.TRANSIENT, "platform", True),
    ],
)
async def test_runtime_error_origin_follows_its_category(
    case: Case, category: ErrorCategory, origin: str, retryable: bool
) -> None:
    async def failing(fleet: Any, group: Any, run_id: str) -> Any:
        raise FlotillaError("warehouse: did not come up", stage="start", category=category, retryable=True)

    case.patch.setattr("flotilla.flow.run._open", failing)
    v = await case.play()
    infra(v, "environment", origin)
    assert v["retryable"] is retryable
    assert v["reason"] == "FlotillaError: warehouse: did not come up"


@pytest.mark.parametrize(
    ("field", "origin"),
    [
        ("profiles: [day]", "flow"),
        ("command: !override [other]", "flow"),
        ("command: !reset []", "flow"),
        ("profiles: [day]\n    pid: host", "task"),
        ("command: !unknown []", "task"),
    ],
)
async def test_compose_limit_is_not_a_task_fault(case: Case, field: str, origin: str) -> None:
    case.edit("environment/docker-compose.yaml", "  desk-a:\n", f"  desk-a:\n    {field}\n")
    assert (await case.rejected()).origin == origin


def children(spans: InMemorySpanExporter, parent: ReadableSpan | trace.Span) -> dict[str, list[ReadableSpan]]:
    """The finished spans directly under `parent`, by name."""
    context = parent.get_span_context()
    assert context is not None
    parent_id = context.span_id
    found: dict[str, list[ReadableSpan]] = {}
    for span in spans.get_finished_spans():
        if span.parent is not None and span.parent.span_id == parent_id:
            found.setdefault(span.name, []).append(span)
    return found


async def test_a_run_nests_its_phases_under_the_callers_span(case: Case, spans: InMemorySpanExporter) -> None:
    with trace.get_tracer("test").start_as_current_span("episode") as episode:
        v = await case.play()
    score(v, 1, 1)
    assert set(v["durations"]) == {"setup", "collect", "verify"}
    assert {span.context.trace_id for span in spans.get_finished_spans()} == {episode.get_span_context().trace_id}
    top = children(spans, episode)
    assert set(top) == {
        "sandbox.queue",
        "sandbox.open",
        "flow.setup",
        "actor.picker",
        "actor.inspector",
        "flow.collect",
        "flow.verify",
        "sandbox.release",
    }
    [opening] = top["sandbox.open"]
    assert {"create", "connect", "start"} <= set(children(spans, opening))
    assert opening.attributes is not None and opening.attributes["flotilla.recreated"] == ()
    [released] = top["sandbox.release"]
    assert released.attributes is not None and released.attributes["flotilla.outcome"] == "clean"
    for phase in ("setup", "collect", "verify"):
        [script] = top[f"flow.{phase}"]
        assert script.attributes is not None and script.attributes["flotilla.timed_out"] is False
    [picker] = top["actor.picker"]
    assert picker.attributes is not None and picker.attributes["flotilla.end_reason"] == "completed"
    [command] = children(spans, picker)["sandbox.exec"]
    assert command.attributes is not None
    assert command.attributes["flotilla.service"] == "warehouse" and command.attributes["flotilla.exit_code"] == 0
    assert command.attributes["flotilla.slot_wait_s"] >= 0  # type: ignore[operator]
    [stop] = children(spans, picker)["sandbox.cancel"]  # the harness stops its process once the Actor is done
    assert stop.attributes is not None and stop.attributes["flotilla.outcome"] == "confirmed"


async def test_a_separate_run_opens_and_releases_two_groups(case: Case, spans: InMemorySpanExporter) -> None:
    case.separate()
    with trace.get_tracer("test").start_as_current_span("episode") as episode:
        score(await case.play(), 1, 1)
    top = children(spans, episode)
    assert len(top["sandbox.open"]) == len(top["sandbox.release"]) == 2


async def test_an_actor_at_its_limit_ends_its_span_as_timeout(case: Case, spans: InMemorySpanExporter) -> None:
    case.never_finish(120)
    await case.play()
    reasons = {}
    for span in spans.get_finished_spans():
        if span.name.startswith("actor.") and span.attributes is not None:
            reasons[span.name] = span.attributes["flotilla.end_reason"]
    assert reasons == {"actor.picker": "completed", "actor.inspector": "timeout"}


async def test_a_script_phase_out_of_budget_is_a_timed_out_span(case: Case, spans: InMemorySpanExporter) -> None:
    case.edit("task.toml", "timeout_sec = 30", "timeout_sec = 0.05")
    (case.task / "tests/setup.py").write_text(
        "import asyncio\nasync def setup(ctx):\n    await asyncio.Event().wait()\n"
    )
    v = await case.play()
    infra(v, "setup", "task")
    assert set(v["durations"]) == {"setup"}
    [setup] = [span for span in spans.get_finished_spans() if span.name == "flow.setup"]
    assert setup.attributes is not None and setup.attributes["flotilla.timed_out"] is True
    assert setup.status.status_code is StatusCode.ERROR and setup.attributes["error.type"] == "TimeoutError"

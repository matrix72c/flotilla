# Integrating Flotilla into a framework

This guide is for authors of evaluation runners, RL rollout workers, and agent frameworks that want to run their tasks on Flotilla. A run is one call, `client.run(task_dir, run_config)`: Flotilla plans the task, opens its environment, runs each Actor through a harness you supply, grades and writes `verdict.json`. [Task flow](Task_Flow.md) describes the run; the [client API](API.md) lists every call.

## Who owns what

Flotilla owns resolving a task into a trial, the environment resources that trial needs -- sandboxes,
network policies, shared directories, renewal and cleanup -- and the order of a run: Setup, Actors,
collect, verify. Your framework decides which tasks to run, supplies the harness that drives the agent,
interprets the verdict, decides episode retries and admits results into training.

Two consequences follow:

- An environment belongs to the run that opened it and is released before `run` returns. A harness gets a handle on its Actor's service for as long as the Actor runs, never the environment.
- A score never makes a cleanup failure acceptable. Check `CleanupReport.clean` separately and treat an unclean report as an infrastructure problem.

## Loading a deployment

Load the platform's TOML file once per process and give it to the client. Do not read backend tables, timeout names or storage settings from the file yourself.

```python
from flotilla import Flotilla, PlatformConfig

config = PlatformConfig.from_toml("/srv/platform.toml")
config.bind_credentials("private.env")                 # the platform credential, nothing else in the file
registry_variables = set(config.registry.credential_envs.values())  # yours to bind, if the registry needs them
client = Flotilla(config, on_event=on_event)
```

`bind_credentials` binds only the platform's credential variable. The registry section names the environment variables registry credentials are read from; a caller with them in the same private file binds those itself.

## One client per launch

Create one `Flotilla` per process and keep it for the process lifetime. Its runtime starts at the first run and owns a background event loop thread for renewal and cleanup; it keeps no sandbox of its own. Do not share one across processes, and do not create one per episode.

```python
from flotilla import RuntimeEvent


def on_event(event: RuntimeEvent) -> None:
    metrics.increment(f"flotilla.{event.kind}")  # called on a separate thread


try:
    ...  # run episodes
finally:
    report = await client.close()
    if not report.clean:
        log.error("flotilla cleanup incomplete: %r", report)
```

`on_event` receives best-effort diagnostic events: lifecycle kinds such as `queued`, `admitted`, `open_failed`, `operation_started`, `operation_finished`, `cancel_requested`, `service_terminated`, and `cleanup_finished`, plus one timing event per startup stage with `elapsed_s` set. They never contain argv, output, environment values, or credentials. Don't use them as lifecycle acknowledgements; the return values and exceptions are authoritative.

## Selecting and checking tasks

Name task directories, or a dataset root holding them. Do not reduce identities to basenames when
combining selections.

```python
from pathlib import Path

from flotilla import Refused, RunConfig

check = RunConfig(run_id="check", output_dir=Path("unused"), config=recipe_overrides)
for source in sorted(p.parent for p in Path("/srv/datasets/demo").rglob("task.toml")):
    try:
        plan = client.plan(source, check)    # the planning step of a run; creates nothing
    except Refused as refused:
        skip(source, refused.origin, str(refused))
```

Planning reads the task's own files and each image's config from the registry, and nothing else. With
no harnesses in the run config it checks the task alone; with them it also checks the binding. A task
that plans is one a run will open. An image config is cached by digest, so a repeated image costs no
network, and a tag is resolved once per process and pinned. Task files are read when the plan is made
and again when each sandbox's files are written, so a task directory must not change while jobs are
running it.

See [Running tasks](Native_Tasks.md) for path binding. Snapshot the task directories and the image
digests the task's tags resolve to.

## Writing a harness

A harness runs one Actor's agent process in the service the Actor names. It gets that service's handle,
an `ActorService`: commands, background processes with their streams redirected to files, directories
created with an owner, and file transfers -- nothing else of the environment.

```python
import time
from pathlib import Path

from flotilla import ActorReport, ActorService, ActorSpec, HarnessCapabilities, SharedVolume


class MyAgent:
    capabilities = HarnessCapabilities()
    # A runtime layer is a read-only mount from an [inputs.<name>] root, put into the Actor's service.
    mounts = (SharedVolume(key="node/node22", mount_path="/opt/runtime/node", read_only=True, root="runtimes"),)

    async def run(self, actor: ActorSpec, service: ActorService, out: Path) -> ActorReport:
        uid, gid = (int(part) for part in str(actor.user).split(":"))
        started = time.monotonic()
        await service.write_file("/tmp/instruction.md", actor.instruction.encode())
        await service.mkdir("/tmp/agent", uid=uid, gid=gid)
        process = await service.start_process(
            ["/opt/runtime/node/bin/agent", "--print"],
            cwd=actor.workdir, env={**actor.env, "OPENAI_BASE_URL": proxy_url}, uid=uid, gid=gid,
            stdin="/tmp/instruction.md", stdout="/tmp/agent/stdout.json", stderr="/tmp/agent/stderr.txt",
        )
        status = await process.wait(poll_interval=10)
        out.mkdir(parents=True, exist_ok=True)
        await service.download_file("/tmp/agent/stdout.json", out / "stdout.json")
        return ActorReport("completed" if status.exit_code == 0 else "failed", time.monotonic() - started)
```

For a runtime layer the consumer names the layer, the `[inputs.<name>]` root it lives on and where it is
mounted; Flotilla mounts it read-only and nothing more, and does not check that the layer exists. The
flow enforces the Actor's `timeout_sec`: at the limit it cancels `run`, stops every process started
through the handle with confirmation, and records the end as `timeout`. A harness raises rather than
returns `failed` when the process never started or the platform failed; the verdict then names the
harness as the origin.

## Budgeting concurrent work

Nothing in a client queues or reserves: every run opens its environments on the platform, and a platform refusing for want of quota is that run's `infra` verdict, `origin` `platform`. The worker pool is what keeps the total inside the platform's quota. Count the instances one episode needs: one per service, plus the storage sandboxes a trial creates, and a second group when the task grades in a separate verifier environment. How fast requests go out is the backend's own pacing, in `[opensandbox.create]`, `[opensandbox.reap]` and `[opensandbox.exec]`.

## Running an episode

```python
from flotilla import Refused, RunConfig

run = RunConfig(
    run_id=episode_id,             # reported in events for correlation
    output_dir=episodes / episode_id,
    harnesses={"main": MyAgent()}, # exactly one per Actor
    config=recipe_overrides,       # task.toml's shape: sizes, budgets, egress
)
try:
    verdict = await client.run(task_dir, run)
except Refused as refused:         # before anything was created
    discard(episode_id, reason=f"{refused.origin}: {refused}")
else:
    if verdict.status == "scored":
        admit(episode_id, verdict.rewards)
    elif verdict.retryable:
        requeue(episode_id)
    else:
        discard(episode_id, reason=f"{verdict.status} in {verdict.phase} ({verdict.origin}): {verdict.reason}")
```

A run ends in a verdict, written to `verdict.json` and returned: `scored` with rewards, or `infra` or
`invalid` naming the phase, whose code failed (`origin`) and whether a retry may help. It raises only
`Refused`, before anything is created, and a `CleanupError` when a release could not be confirmed --
after the verdict is written. Each outcome's meaning and retry policy is in the [SDK error
table](SDK.md#errors-whose-fault-and-what-to-do).

## After a crash

A process that dies without closing its client leaves its sandboxes behind until their TTL expires. `flotilla gc --config /srv/platform.toml`, from any machine that can read the platform TOML, deletes them and removes the launch directory; a client that closed normally leaves that directory behind too, and the same command collects it. GC finds launches both from `launches/` on shared storage and from sandbox labels, so a client that died before creating its directory is still found. A launch is collected when two observations at least `gc_window` seconds apart list no unit of it, so a live client is never collected. Use `--launch ID` only after confirming that client has exited: it skips the wait and refuses while a unit of the launch is still listed. If GC cannot start its own storage sandbox (for example, the storage image cannot be pulled), it still deletes sandboxes by label, leaves directories in place, and exits 1.

## Testing your integration

Install the `testing` extra and use the public helpers in `flotilla.testing`. They run planning, the client, the runtime and a whole run against an in-memory platform and a fake registry, without a deployment, Docker, or credentials:

```python
import pytest

from flotilla import Flotilla, HarnessCapabilities, PlatformConfig, RunConfig
from flotilla.testing.harness import ScriptedHarness, Write
from flotilla.testing.planning import APP
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as deployment  # pytest fixture


@pytest.mark.asyncio
async def test_episode_releases_its_environment(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree], tmp_path
) -> None:
    cfg, platform, _ = deployment
    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "instruction.md").write_text("Say hello.\n")
    (task / "tests/test.sh").write_text("#!/bin/sh\nexit 0\n")
    (task / "task.toml").write_text(f'[environment]\ndocker_image = "{APP}"\n')
    harness = ScriptedHarness({"main": [Write("/tmp/hello", b"hi")]}, platform, capabilities=HarnessCapabilities())
    async with Flotilla(cfg) as client:
        verdict = await client.run(task, RunConfig("episode-1", tmp_path / "out", {"main": harness}))
    assert verdict.actors["main"].reason == "completed"
    assert platform.instances() == []
```

The `deployment` fixture plans with a fake registry, so it needs no network. It is for unit contracts,
not a production task input or a platform-acceptance result.

`FakePlatform` lets tests inject faults (`inject_fault`, `inject_create_then_fail`), add latency, replace the command handler (`set_exec_handler`), and lose background processes, so you can test your handling of the outcomes above. It is a test double, not a production backend or an isolation boundary, and it deliberately fails on operations it does not model.

`flotilla.testing.task` drives a real task environment on the fake platform: `write_task` and `prepared_source` write a task with hidden tests and return its directory, and `TaskHarness` installs the in-sandbox file tree and the grading command. An integration's episode -- open, transfer, grade -- runs end to end with no platform, registry, or network. What a [checked](SDK.md) surface import is and which parts may move between versions is the SDK surface doc's business; this guide's snippets use it.

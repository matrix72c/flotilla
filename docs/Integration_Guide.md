# Integrating Flotilla into a framework

This guide is for authors of evaluation runners, RL rollout workers, and agent frameworks that want to run their environments on Flotilla. The [Harbor adapter](../src/flotilla/integrations/harbor.py) is a complete example; if your framework is Harbor itself, see [running harbor trials](#running-harbor-trials) -- the loop already exists. To run whole tasks rather than environments, `flotilla.flow.run` does the run for you, the Actors through a harness you supply; [Task flow](Task_Flow.md) describes it. The rest of this guide drives the runtime directly.

## Who owns what

Flotilla owns resolving a task into a trial and the environment resources that trial needs: sandboxes,
network policies, shared directories, renewal and cleanup. Your framework decides which tasks to run,
drives the agent, interprets verification outputs, decides episode retries and admits results into
training.

Two consequences follow:

- Each opened environment has exactly one owner: whoever opened it. Your framework stops the agent before grading; grading then runs in the environment the task's own declaration picks -- the agent environment, or a separate verifier environment opened the same way. `flotilla.flow.run` does both in that order.
- A score never makes a cleanup failure acceptable. Check `CleanupReport.clean` separately and treat an unclean report as an infrastructure problem.

## Running harbor trials

`FlotillaTaskEnvironment` is a harbor environment: each instance a harbor trial creates resolves the
task itself and opens the one environment its role needs -- the agent instance opens main, a separate
verifier instance opens the verifier. Nothing crosses between the instances, so whichever one stops
releases exactly what it opened, and harbor's trial loop owns every other part of the handoff.

```sh
harbor run \
  --env flotilla.integrations.harbor:FlotillaTaskEnvironment \
  --ek config=/srv/platform.toml \
  --path /srv/tasks/example/ds/demo
```

`config` is the platform's TOML file, the same file every other flotilla command loads it from;
credentials live in that file's environment variables and never pass through `--ek`. `--path` names
the task directory harbor hands each instance; the client reads it and uploads what the task's
services need. Preflight loads the config before the trial is queued, so a mistyped option or an
unusable file fails fast.

What the environment does with one trial:

- Each instance resolves the task from the directory harbor handed it and opens its role's
  environment. CPU and memory overrides fold into the open; there is no storage, GPU, or TPU knob to
  fold, and those flags are rejected with the reason. A baseline network policy of NO_NETWORK
  disables internet; phase policies broader than the baseline are refused by harbor itself before
  the trial starts.
- Grading follows the task's own declaration. Tests with their own Compose, or
  `[verifier].environment.docker_image`, grade in a separate verifier environment the verifier
  instance opens; anything else grades inside the agent environment. Harbor uploads the tests
  itself and reads the verifier's outputs back, and published test scripts must carry their own
  execute bits, since chmod on the read-only mount is best-effort.
- `stop` releases exactly the environment this instance opened. If harbor never grades (verifier
  disabled, an agent failure), the agent instance's stop releases the agent environment; in separate
  mode the verifier instance follows in harbor's loop and releases its own.

One process runs one fleet per platform, closed at interpreter exit; a process embedding harbor
should call `flotilla.integrations.harbor.shutdown()` instead of relying on exit. Grading in another
process just opens its own verifier environment against the same task directory: no attempt state
lives in the process.

## Loading a deployment

Load the platform's TOML file once per process into a `Deployment` and ask it for everything platform-side. Do not read backend tables, timeout names or storage settings from the file yourself.

```python
from pathlib import Path

from flotilla import Deployment, OpenOptions
from flotilla.models.platform import SharedVolume

deployment = Deployment.from_toml("/srv/platform.toml", credentials="private.env")
fleet = deployment.client(on_event=on_event)
tasks = Path("/srv/datasets/demo")
sources = sorted(p.parent for p in tasks.rglob("task.toml"))
plan = deployment.plan(sources[0])          # resolve one task locally; creates nothing
budget = deployment.setup_budget()          # worst case from create to started services, seconds:
                                            # the per-phase timeouts' sum, capped by runtime.startup_timeout_s
peak = deployment.dataset_peak(sources)     # local reservation maxima; creates nothing
options = OpenOptions(                      # a runtime layer is a read-only mount from an [inputs.<name>] root:
    external_mounts={
        plan.agent: (SharedVolume(key="node/node22", mount_path="/opt/runtime/node", read_only=True, root="runtimes"),)
    },
    request_id="episode-1",
)
report = await deployment.validate(sources, sandboxes=True, options=lambda role, plan: ...)
```

`credentials` binds only the credential environment variables, nothing else in the file.
Planning reads image configs through one reader, held for as long as the deployment lives: `deployment.close()` releases it, and `async with Deployment(...) as deployment:` does so on exit.
For a runtime layer the consumer names the layer, the `[inputs.<name>]` root it lives on and where it is mounted; Flotilla mounts it read-only and nothing more, and does not check that the layer exists. `validate` records each task's failure instead of raising, never opens a separate verifier role and closes its client cleanly.

## One client per process

Create one `Flotilla` per process and keep it for the process lifetime. It owns a background event loop thread for renewal and cleanup, and the config's concurrency limits; it keeps no sandbox of its own. Do not share one across processes, and do not create one per episode.

```python
from flotilla import RuntimeEvent


def on_event(event: RuntimeEvent) -> None:
    metrics.increment(f"flotilla.{event.kind}")  # called on a separate thread


fleet = deployment.client(on_event=on_event)
await fleet.start()
try:
    ...  # run episodes
finally:
    report = await fleet.close()
    if not report.clean:
        log.error("flotilla cleanup incomplete: %r", report)
```

`on_event` receives best-effort diagnostic events: lifecycle kinds such as `queued`, `admitted`, `open_failed`, `operation_started`, `operation_finished`, `cancel_requested`, `service_terminated`, and `cleanup_finished`, plus one timing event per startup stage with `elapsed_s` set. They never contain argv, output, environment values, or credentials. Don't use them as lifecycle acknowledgements; the return values and exceptions are authoritative.

## Selecting tasks

Name task directories, or a dataset root holding them. Do not reduce identities to basenames when
combining selections.

```python
source = Path("/srv/datasets/demo/vulhub/cve-2017-7529")
# Planning is local and synchronous: check a whole dataset before spending a sandbox on any of it.
plan = deployment.plan(source)
```

Planning reads the task's own files and each image's config from the registry, and nothing else. An
image config is cached by digest, so a repeated image costs no network, and a tag is resolved once
per process and pinned. Task files are read when the
plan is made and again when each sandbox's files are written, so a task directory must not change while jobs
are running it.

See [Running tasks](Native_Tasks.md) for path binding. Snapshot the task directories and the image
digests the task's tags resolve to.

## Budgeting concurrent work

Before opening many environments, compute what they will reserve. This is local and creates nothing:

```python
per_episode = fleet.reservation(plan).instances  # services x 2: one active generation plus one for retries
```

A client keeps no sandbox of its own, so episodes are all a worker pool has to size against `limits.instance_budget` and `limits.trial_concurrency`, especially when one episode opens a main and a verifier environment. These are upper bounds computed locally, not a remote quota check. Flotilla also enforces the limits itself: excess opens wait in its admission queue for up to `admission_timeout` and then raise `AdmissionTimeout`. Time spent queued does not count against `startup_timeout`.

## Running an episode

```python
from flotilla import ErrorCategory, ExecOutcomeUnknown, FlotillaError, OpenOptions

options = OpenOptions(
    request_id=episode_id,         # reported in events and env.info() for correlation
    admission_timeout=3600,        # waiting for a trial_concurrency / instance_budget slot
    startup_timeout=900,           # from admission until ready
    lifetime=3600,                 # starts when the environment is ready
    exec_env={"main": {"OPENAI_BASE_URL": proxy_url}},  # added to every command in that service
    disable_internet=True,
)
try:
    env = await fleet.open(plan, options)
    for action in agent.actions():
        result = await env.agent.shell(action, timeout=120)
        if result.timed_out:
            agent.observe_timeout()  # the remote process was confirmed stopped
        else:
            agent.observe(result.exit_code, result.stdout, result.stderr)
    await agent.stop()  # stop writes before grading reads them
    reward = await grade(env)  # your grading step; see below
except ExecOutcomeUnknown:
    discard(episode_id, reason="command outcome unknown")
except FlotillaError as exc:
    if exc.category is ErrorCategory.SERVICE:
        discard(episode_id, reason=f"task fault in {exc.service}")
    elif exc.retryable:
        requeue(episode_id)
    else:
        fail(episode_id, exc)
finally:
    await env.release()
```

On the runtime alone, grading is your call. A task that ships `tests/` grades by running `bash /tests/test.sh`
in the environment the task's own declaration picks -- the verifier environment when it declares
one, the agent environment otherwise -- and reading the reward from `/logs/verifier/reward.txt`
(or `.json`), falling back to the command's exit code. The [harbor
adapter](../src/flotilla/integrations/harbor.py) implements that loop completely; drive it through
harbor, copy it into your own runner, or let `flotilla.flow.run` do it.

Each outcome's meaning and retry policy is in the [SDK error table](SDK.md#errors-whose-fault-and-what-to-do). In short: `timed_out=True` is a normal observation (the remote process was confirmed stopped); `ExecOutcomeUnknown` discards the episode and is never replayed; `SERVICE` is a task fault; `LOST` and other `retryable` errors are infrastructure and may be retried in a new environment; `CleanupError` is recorded and left for `flotilla gc`.

## Background processes

```python
process = await env.agent.start_process(["python", "-m", "http.server", "8000"])
status = await process.wait(timeout=5)  # stops waiting; the process keeps running
if status.running:
    await process.stop()                # returns only once termination is confirmed
await env.check()                       # confirm the environment is still healthy
```

A wait deadline or cancellation only stops waiting; the process stays owned by its environment until the environment is released. `stop()` on an already-exited process returns without side effects. If termination cannot be confirmed, `stop()` releases the environment and raises `ExecOutcomeUnknown`.

## Owned and borrowed handles

An adapter that opens an environment owns it and must release it. An adapter that receives an existing `Environment` from elsewhere borrows it and must not release it. The harbor task environment opens and owns its environment; `FlotillaEnvironment.view` over a live handle only borrows it. Keep this distinction explicit in your own adapter, and make sure exactly one owner calls `release()`.

## After a crash

A process that dies without closing its client leaves its sandboxes behind until their TTL expires. `flotilla gc --config /srv/platform.toml`, from any machine that can read the platform TOML, deletes them and removes the launch directory; a client that closed normally leaves that directory behind too, and the same command collects it. GC finds launches both from `launches/` on shared storage and from sandbox labels, so a client that died before creating its directory is still found. A launch is collected when two observations at least `gc_window` seconds apart list no unit of it, so a live client is never collected. Use `--launch ID` only after confirming that client has exited: it skips the wait and refuses while a unit of the launch is still listed. If GC cannot start its own storage sandbox (for example, the storage image cannot be pulled), it still deletes sandboxes by label, leaves directories in place, and exits 1.

## Testing your integration

Install the `testing` extra and use the public helpers in `flotilla.testing`. They run planning, the client, the runtime, and the attempt lifecycle against an in-memory platform and a fake registry, without a deployment, Docker, or credentials:

```python
import pytest

from flotilla import Flotilla
from flotilla.config import PlatformConfig
from flotilla.testing.planning import APP, planned_environment
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as deployment  # pytest fixture


@pytest.mark.asyncio
async def test_episode_releases_its_environment(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree], tmp_path
) -> None:
    cfg, platform, _ = deployment
    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "task.toml").write_text(f'[environment]\ndocker_image = "{APP}"\n')
    async with Flotilla(config=cfg) as fleet:
        async with fleet.environment(planned_environment(task, cfg)) as env:
            assert (await env.agent.exec(["true"], timeout=10)).exit_code == 0
    assert fleet.cleanup_report is not None and fleet.cleanup_report.clean
    assert platform.instances() == []
```

`planned_environment` resolves a task directory with a fake registry, so it needs no network. It is for
unit contracts, not a production task input or a platform-acceptance result.

`FakePlatform` lets tests inject faults (`inject_fault`, `inject_create_then_fail`), add latency, replace the command handler (`set_exec_handler`), and lose background processes, so you can test your handling of the outcomes above. It is a test double, not a production backend or an isolation boundary, and it deliberately fails on operations it does not model.

`flotilla.testing.task` drives a real task environment on the fake platform: `write_task` and `prepared_source` write a task with hidden tests and return its directory, and `TaskHarness` installs the in-sandbox file tree and the grading command. An integration's episode loop -- open, transfer, grade -- runs end to end with no platform, registry, or network. What a [checked](SDK.md) surface import is and which parts may move between versions is the SDK surface doc's business; this guide's snippets use it.

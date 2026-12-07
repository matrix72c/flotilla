# Task flow

`client.run(task_dir, run_config)` runs one task directory from planning to `verdict.json`: it plans,
opens the environment, runs the task's setup, starts every Actor through a harness the caller supplies,
waits until they have all stopped, collects the evidence, grades, writes the verdict and releases. The
[client API](API.md) describes the client and the service handle a harness gets. The task directory
itself is described in [Running tasks](Native_Tasks.md).

An **Actor** is a role that runs one agent process in one service of the task; a task without
`[[actors]]` has one, named `main`. A **harness** is the caller's object that starts and stops that
process. The **run group** is the environment holding the task's services; in `separate` mode a
second environment, the **verifier group**, is opened for grading once the run group is gone.

## Module architecture

| Block | Where | What it owns |
|---|---|---|
| Task definition | `compose/definition.py`, `models/task.py` | Reading a task directory into a `TaskDefinition`: offline, with every check that needs only the task and the parameters |
| Control flow | `flow/run.py` | Planning (`plan`, which `Flotilla.plan` and `Flotilla.run` both call), the order of one run, its timeouts, its network switches and its verdict |
| Harness boundary | `flow/harness.py` | The `Harness` protocol, `ActorReport`, `HarnessCapabilities` and `ActorService`, the handle on the Actor's service: what the caller supplies and what an Actor may ask of it |
| Grading SDK | `verifier/` | `Infra`, `Result` and the `Context` that `tests/setup.py`, `tests/collect.py` and `tests/verify.py` use |

The boundaries are import contracts in `pyproject.toml`:

- Task definition knows neither harnesses nor platform. The two planning checks that need them --
  one harness per Actor and each within its harness's capabilities; the trial plan of each group --
  belong to the flow.
- The runtime does not grade: it opens environments, switches their egress for a phase and gives
  out service handles. Opening one is the flow's, inside a run; there is no public way to open one
  on its own.
- The grading SDK never imports the flow: a task script sees a `Context` and raises `Infra`, nothing
  of `run`. Nothing below imports either: the `layers` contract puts `models`, `platform`, `storage`,
  `compose`, `core`, `config` and `runtime` under both.

## Control flow

```python
from flotilla import Flotilla, PlatformConfig, RunConfig

async with Flotilla(PlatformConfig.from_toml("platform.toml")) as client:
    verdict = await client.run(task_dir, RunConfig(
        run_id="trial-42",
        output_dir=out_dir,
        harnesses={"main": my_harness},  # exactly one per Actor
        config={  # task.toml's shape: what it writes replaces the task's field of the same name
            "actors": {"main": {"timeout_sec": 3600}},
            "environment": {"services": {"main": {"cpus": 2, "memory_mb": 4096}}},
            "verifier": {"setup_timeout_sec": 60, "collect_timeout_sec": 300, "timeout_sec": 900},
        },
    ))
```

`client.plan(task_dir, run_config)` is step 1 alone: the same function, creating nothing. With no
harnesses it skips the harness checks, which is how a dataset is checked before a run.

The built-in `flotilla.flow.oracle.OracleHarness(task_dir)` runs the task's reference solution as an
Actor, for checking that a task can be solved. It uploads `solution/` as selected by `.harborignore`
to `/solution`, and runs `solution/solve.sh` in the Actor's service, as the Actor's identity, in its
workdir. The environment is the Actor's env plus `DEBIAN_FRONTEND=noninteractive` and the task's
`[solution].env`, which wins and resolves `${VAR}` from the host. Output goes to
`/logs/agent/oracle.txt` and is copied to `oracle.txt` in the harness's output directory. Exit 0 is
`completed`, anything else `failed`. Collection and grading are the same as for any Actor. A task
without `solution/solve.sh` raises.

`run` returns the verdict it wrote. A planning error raises `Refused`, a `ValueError` whose
`origin` is the same attribute a verdict carries, before anything is created and writes nothing. A
release that cannot be confirmed raises after the verdict is written.

### Planning

Planning is synchronous and needs no sandbox. It refuses, as `Refused`, everything that can be
judged from the task directory, the parameters and the harnesses. Each item below ends with whose
it is, which is the `origin` of the refusal:

- `load_definition` reads the task: its own errors are `TaskError`, found in this order -- read and
  normalize, merge the run config, apply the timeout multiplier, check. The
  [inputs](#inputs-what-planning-reads) list what it reads and refuses. `origin` is `task`.
- Every `${VAR}` has a value in `params` or a default. Those in `[environment].env`, `[verifier].env`
  and the verifier environment's `env` are filled here; each Actor's env and MCP servers are filled
  just before it starts. `task`.
- The run group, and in `separate` mode the verifier group, each resolve to a trial plan carrying
  each service's size and this run's mounts. `[environment.services.<name>]` names only services of
  the run group, and `[verifier.environment.services.<name>]` only services of the verifier group; a
  verifier group without `[verifier.environment]` takes `[environment]`'s sizes for the services it
  has. `task`.
- A task with no `main` service writes both `tests/collect.py` and `tests/verify.py`, because the
  built-ins work on `main`. `task`.
- `harnesses` binds each Actor exactly once. `flow`. No Actor asks its harness for what the
  harness's `capabilities` do not include: Skills, an MCP transport, MCP headers. `harness`. Planning
  alone may leave `harnesses` empty and skips both; a run refuses it.
- Each group is admitted against what the deployment can create (`flotilla.core.admission`), with the
  egress it opens with, and each phase's network mode is one the deployment can express. `platform`.

### The nine steps

| Phase | Step | What happens | Bounded by |
|---|---|---|---|
| Preparation | 1. Plan | Planning above | nothing to bound |
| | 2. Open the run group | the runtime opens it with the run's `request_id` | one budget for the whole open: the task's `build_timeout_sec` |
| | 3. Upload Skills | each Actor's Skills are unpacked as root under its `skills_dir`, before the agent starts | each command's timeout |
| | 4. Setup | `tests/setup.py(ctx)`, when the task has one | `[verifier].setup_timeout_sec`, else `[verifier].timeout_sec` |
| Acting | 5. Start the Actors | each Actor is bound -- `user` resolved to `uid:gid` in its service, `${VAR}` in its env and MCP servers filled --; the network is switched to the acting policy when it differs; every harness starts | each command's timeout |
| | 6. Wait for the Actors | the harnesses run concurrently; the first exception cancels the others. At an Actor's `timeout_sec` the flow cancels its harness, stops every process the harness started in the service with confirmation, and records the Actor's end as `timeout`; the run goes on to be graded | each Actor's `timeout_sec`, enforced by the flow |
| Grading | 7. Collect | the network is switched to the grading policy; `tests/collect.py(ctx)`, or the built-in collect hooks and artifacts | `[verifier].collect_timeout_sec`, else `[verifier].timeout_sec` |
| | 8. Verify | in `separate` mode the run group is released and the verifier group opened first, with the grading policy; then `tests/verify.py(ctx)`, which reads the evidence with `ctx.artifact(name)` and must return `ctx.result(...)`, or the built-in verifier, which in `separate` mode first puts the saved `artifacts/` back where they were collected from | `[verifier].timeout_sec`; the verifier group's `build_timeout_sec` |
| | 9. Verdict and release | `verdict.json` is written, then each group is released | `runtime.close_timeout_s` |

Setup, collect and verify each have their own budget, all three `task.toml` fields:
`[verifier].setup_timeout_sec` and `[verifier].collect_timeout_sec`, each defaulting to
`[verifier].timeout_sec`, which bounds verify. The run config sets them like any other field.

The built-in collect reads the services the Actors ran in first; in `separate` mode it stops those
services before reading the others, and `ctx.stop()` is available to `tests/collect.py` there for the
same purpose. The built-in verifier yields the one overall reward the task's `tests/test.sh` writes; rewards
for individual Actors and named evidence come from a task's own `verify.py`. A sandbox's lifetime and
every command's limit are the platform file's.

### How a run ends

A run that is graded has status `scored` and carries the verifier's `rewards`, `by_actor` and
`evidence`. Any other end is a verdict without rewards, naming the phase it ended in and, in
`origin`, whose code failed:

- `task`: the task's own definition, scripts, tests and services.
- `harness`: the caller's harness, while the Actors ran.
- `platform`: the runtime and the sandbox platform behind it.
- `flow`: the flow itself, and the run configuration it refuses.

| Status | When | `origin` | `retryable` |
|---|---|---|---|
| `infra` | a task script, or the built-in collect or verify, ran past its budget | `task` | `True` |
| `infra` | a group could not be opened in time: the platform admitted no slot for it, or did not start it | `platform` | `True` |
| `infra` | an `Infra` raised with `retryable=True`: the grading SDK saw a command or file channel fail | `platform` | `True` |
| `infra` | a `FlotillaError` or `CleanupError` from the runtime | `task` when its category is `SERVICE`, a service of the task that did not come up or exited against its restart policy; else `platform` | `True` |
| `infra` | an `Infra` raised without `retryable=True`, which is a script's default | `task` | `False` |
| `infra` | any other exception; the flow logs it | the code that was executing: a task script, a harness, or the flow's own | `False` |
| `invalid` | the task is at fault in a way only a sandbox could show: `ScriptError` (a script that fails to import or does not define one `async def <name>(ctx)`), `UnknownService`, an Actor `user` its service cannot resolve, a `verify.py` returning anything but `ctx.result(...)` | `task` | absent |

The Actor reports a run collected before it ended travel with every verdict.

An Actor that reaches its `timeout_sec` is not a failure: the run is collected and
graded, and the Actor's report says `timeout`. A harness returns `completed`, `max_turns` or
`failed`; a `TimeoutError` a harness raises itself is that harness's failure like any other
exception (`infra`, `origin = harness`, not retryable).

Three rules hold in every end:

- Stop, then collect. Nothing is collected while an Actor may still write; one Actor's harness
  raising cancels the others before collect.
- Not graded is not zero. A run that could not grade has no rewards, only a status, a phase, an
  origin and a reason.
- The run group and the verifier group never exist together. What crosses between them is
  `artifacts/` alone.

### Cancellation

Cancelling `run` releases every group still open, waits for the confirmations and re-raises. A run
cancelled while it acts or grades writes no verdict; a `verdict.json` an earlier run left in the
same `output_dir` is removed when the run starts, so none is left behind.

## Data flow

### Inputs: what planning reads

| Input | Shape | Effect |
|---|---|---|
| Task directory | `task.toml`, `instruction.md`, `environment/`, `tests/` | the task as written |
| `params` | names to strings | fill `${VAR}` and `${VAR:-default}` in the Compose files and the `env` tables of `[environment]`, `[verifier]` and the verifier environment, each Actor's env and its MCP servers |
| `config` | tables in `task.toml`'s own shape | the run's own source of the task's configuration, merged over it: a field it writes replaces the task's field of the same name, anything it leaves out keeps the task's value. Tables merge key by key (`environment.services` per service and field), lists of named tables by name, anything else is replaced; `actors` merges by Actor name and neither adds nor renames an Actor |
| `timeout_multiplier` | a positive number | multiplies `[agent].timeout_sec` and each Actor's, `[verifier].timeout_sec`, `setup_timeout_sec` and `collect_timeout_sec`, each collect hook's timeout and `build_timeout_sec`; no limit stays no limit |
| `default_resources` | `cpus`, `memory_mb` | the size of every service that neither its Compose file nor the task sizes |
| `harnesses` | Actor name to `Harness` | one per Actor; each harness's `mounts` are mounted into every service its Actors run in and, in `separate` mode, into the verifier group's services of the same names |

The result is a `TaskDefinition`: Harbor's `TaskConfig` with the run config and the multiplier
applied, one `ActorSpec` per Actor, the `environment_mode` (`shared` or `separate`), the three script
paths with `None` meaning the built-in, and `task_hash`: the digest of the configuration as it now
stands, the Actors and every file of the directory, so whatever the run config writes is part of it.
The verdict carries `task_hash`, `config` and `timeout_multiplier`, so it names exactly the task it
graded.

How a task declares its Actors:

- The Harbor form, without `[[actors]]`, has one Actor `main` in the service `main`, instructed by
  `instruction.md`. `[agent]` gives its `timeout_sec` and `user`; `[environment]` gives its `env`,
  `workdir`, `mcp_servers` and `skills_dir`.
- `[[actors]]` declares each Actor with `name`, `service`, `instruction` (a file in the task) and any
  Actor field. A service hosts at most one Actor, and `[agent]` and `[environment]` then carry no
  Actor field. `schema_version` is optional metadata; it does not select or enable extensions.

`[environment]` (including the separate verifier's environment) may request `storage_mb`, `gpus`,
`gpu_types`, `tpu` or `os` for its `main` service. `[environment.services.<name>]` sizes one service
of that environment with the same field names -- `cpus`, `memory_mb`, `storage_mb`, `gpus`,
`gpu_types`, `tpu` -- over the size its Compose file declares, field by field; for `main` it applies
after `[environment]`'s own. Admission checks the backend's create capabilities; requests it cannot
express are platform gaps, not malformed tasks. Unset fields and `os = "linux"` need no capability.

A trajectory is the conversation an Actor starts from. The Harbor form's Actor takes the task's
root `trajectory.json` when there is one; an `[[actors]]` entry names its own file with
`trajectory`. The file is part of the task and of `task_hash`, and reaches the harness as
`ActorSpec.trajectory`. A harness declares `HarnessCapabilities.trajectory` when it replays one;
planning does not check that the file fits the harness, which reports a mismatch when it runs.

Planning refuses: unknown keys; `network_mode = "allowlist"`; multi-step tasks
(`steps`, a `steps/` directory); a task with neither `tests/verify.py` nor
`tests/test.sh` nor a separate verifier environment that carries its tests; a separate verifier
image to build from `tests/Dockerfile`; and `tests/collect.py` together with `artifacts` or
`verifier.collect`.

### Outputs

```text
<output_dir>/
  verdict.json
  actor/<Actor>/     # the harness's own files; it decides what goes here
  artifacts/         # the evidence collect saved, and manifest.json with one entry per path
  verifier/          # the built-in verify: the verifier's outputs (test-stdout.txt, reward.txt or reward.json)
```

`verdict.json`:

| Key | Present | Meaning |
|---|---|---|
| `status` | always | `scored`, `infra` or `invalid` |
| `task_hash` | always | the task as planned |
| `actors` | as far as the run got | Actor name to its `reason` (`completed`, `max_turns`, `failed` or `timeout`) and `duration_sec` |
| `rewards`, `by_actor`, `evidence` | `scored` | what the verifier returned: the task's rewards, the rewards it gives individual Actors, and the evidence it names |
| `phase`, `origin`, `reason` | `infra`, `invalid` | the phase the run ended in, whose code failed ([above](#how-a-run-ends)) and why |
| `retryable` | `infra` | whether the same task may be run again |
| `config`, `timeout_multiplier` | when given | what the run changed against the task directory |

A key whose value is empty is omitted.

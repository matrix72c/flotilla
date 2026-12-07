# Task flow

`flotilla.flow.run` runs one task directory from planning to `verdict.json`: it plans, opens the
environment, runs the task's setup, starts every Actor through a harness the caller supplies, waits
until they have all stopped, collects the evidence, grades, writes the verdict and releases. The
[runtime API](Runtime_API.md) is the layer below it. The task directory itself is described in
[Running tasks](Native_Tasks.md).

An **Actor** is a role that runs one agent process in one service of the task; a task without
`[[actors]]` has one, named `main`. A **harness** is the caller's object that starts and stops that
process. The **run group** is the environment holding the task's services; in `separate` mode a
second environment, the **verifier group**, is opened for grading once the run group is gone.

## Module architecture

| Block | Where | What it owns |
|---|---|---|
| Task definition | `compose/definition.py`, `models/task.py` | Reading a task directory into a `TaskDefinition`: offline, with every check that needs only the task and the parameters |
| Control flow | `flow/run.py` | The order of one run, its timeouts, its network switches and its verdict |
| Harness boundary | `flow/harness.py` | The `Harness` protocol, `ActorReport` and `HarnessCapabilities`: what the caller supplies and what an Actor may ask of it |
| Grading SDK | `verifier/` | `Infra`, `Result` and the `Context` that `tests/setup.py`, `tests/collect.py` and `tests/verify.py` use |

The boundaries are import contracts in `pyproject.toml`:

- Task definition knows neither harnesses nor platform. The two planning checks that need them --
  one harness per Actor and each within its harness's capabilities; the trial plan of each group --
  belong to the flow.
- The runtime does not grade. Its one addition for the flow is `Environment.set_internet(enabled)`;
  everything else the flow calls is the public [runtime API](Runtime_API.md).
- The grading SDK never imports the flow: a task script sees a `Context` and raises `Infra`, nothing
  of `run`. Nothing below imports either: `models`, `platform`, `core`, `compose` and `runtime` are
  each forbidden to.

## Control flow

```python
from flotilla.flow.run import RunConfig, run

verdict = await run(deployment, fleet, RunConfig(
    task=task_dir,
    run_id="trial-42",
    output_dir=out_dir,
    harnesses={"main": my_harness},  # exactly one per Actor
    overrides={"actors": {"main": {"timeout_sec": 3600}}},
    timeouts={"setup": 60, "collect": 300, "verify": 900},  # in place of [verifier].timeout_sec, per phase
))
```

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
  normalize, merge the overrides, apply the timeout multiplier, check. The
  [inputs](#inputs-what-planning-reads) list what it reads and refuses. `origin` is `task`.
- Every `${VAR}` has a value in `params` or a default. Those in `[environment].env`, `[verifier].env`
  and the verifier environment's `env` are filled here; each Actor's env and MCP servers are filled
  just before it starts. `task`.
- The run group, and in `separate` mode the verifier group, each resolve to a `TrialPlan` carrying
  this run's resources and mounts. `task`.
- A task with no `main` service writes both `tests/collect.py` and `tests/verify.py`, because the
  built-ins work on `main`. `task`.
- `harnesses` binds each Actor exactly once. `flow`. No Actor asks its harness for what the
  harness's `capabilities` do not include: Skills, an MCP transport, MCP headers. `harness`.
- `timeouts` names only `setup`, `collect` and `verify`, each with a positive number of seconds.
  `flow`.
- `resources` names only services the task defines, and each only `cpus` and `memory_mb`. `flow`.

### The nine steps

| Phase | Step | What happens | Bounded by |
|---|---|---|---|
| Preparation | 1. Plan | Planning above | nothing to bound |
| | 2. Open the run group | `fleet.open` with the run's `request_id` | admission by the platform's `admission_timeout`; start by the task's `build_timeout_sec` |
| | 3. Upload Skills | each Actor's Skills are unpacked as root under its `skills_dir`, before the agent starts | the platform file's limits |
| | 4. Setup | `tests/setup.py(ctx)`, when the task has one | `timeouts.setup`, else `[verifier].timeout_sec` |
| Acting | 5. Start the Actors | each Actor is bound -- `user` resolved to `uid:gid` in its service, `${VAR}` in its env and MCP servers filled --; the network is switched to the acting policy when it differs; every harness starts | the platform file's limits |
| | 6. Wait for the Actors | the harnesses run concurrently; the first exception cancels the others. At an Actor's `timeout_sec` the flow cancels its harness, stops every process the harness started in the service with confirmation, and records the Actor's end as `timeout`; the run goes on to be graded | each Actor's `timeout_sec`, enforced by the flow |
| Grading | 7. Collect | the network is switched to the grading policy; `tests/collect.py(ctx)`, or the built-in collect hooks and artifacts | `timeouts.collect`, else `[verifier].timeout_sec` |
| | 8. Verify | in `separate` mode the run group is released and the verifier group opened first, its network switched; then `tests/verify.py(ctx)`, which reads the evidence with `ctx.artifact(name)` and must return `ctx.result(...)`, or the built-in verifier, which in `separate` mode first puts the saved `artifacts/` back where they were collected from | `timeouts.verify`, else `[verifier].timeout_sec`; the verifier group's `build_timeout_sec` |
| | 9. Verdict and release | `verdict.json` is written, then each group is released | the platform file's limits |

Setup, collect and verify each have their own budget: a run may replace any of the three with
`timeouts`, and each phase that is not replaced keeps the task's `[verifier].timeout_sec`.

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
- `flow`: `flotilla.flow.run` itself, and the run configuration it refuses.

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
| `params` | names to strings | fill `${VAR}` and `${VAR:-default}` in the Compose files and the `env` tables of `[environment]`, `[verifier]` and the verifier environment, each Actor's env and its MCP servers; the platform's `runtime_params` come first, `RunConfig.params` over them |
| `overrides` | tables in `task.toml`'s own shape | merged over the task: tables key by key, lists of named tables by name, anything else replaced; `overrides.actors` merges by name and neither adds nor renames an Actor |
| `timeout_multiplier` | a positive number | multiplies `[agent].timeout_sec`, `[verifier].timeout_sec`, each collect hook's timeout and `build_timeout_sec`; no limit stays no limit |
| `timeouts` | `setup`, `collect`, `verify` to a positive number of seconds | the budget of that one phase, in place of `[verifier].timeout_sec`; a phase not named keeps the task's value. It changes no file and no table, so `task_hash` is the same with or without it |
| `resources` | service to `cpus`, `memory_mb` | replaces that service's resources in the plan |
| `harnesses` | Actor name to `Harness` | one per Actor; each harness's `mounts` are mounted into every service its Actors run in and, in `separate` mode, into the verifier group's services of the same names |

The result is a `TaskDefinition`: Harbor's `TaskConfig` with the overrides and the multiplier
applied, one `ActorSpec` per Actor, the `environment_mode` (`shared` or `separate`), the three script
paths with `None` meaning the built-in, and `task_hash`: the digest of the configuration as it now
stands, the Actors and every file of the directory. The verdict carries `task_hash`, `overrides` and
`timeout_multiplier`, so it names exactly the task it graded, and `timeouts` when the run set any.

How a task declares its Actors:

- The Harbor form, without `[[actors]]`, has one Actor `main` in the service `main`, instructed by
  `instruction.md`. `[agent]` gives its `timeout_sec` and `user`; `[environment]` gives its `env`,
  `workdir`, `mcp_servers` and `skills_dir`.
- `[[actors]]` declares each Actor with `name`, `service`, `instruction` (a file in the task) and any
  Actor field. A service hosts at most one Actor, and `[agent]` and `[environment]` then carry no
  Actor field. `schema_version` is optional metadata; it does not select or enable extensions.

`[environment]` (including the separate verifier's environment) may request `storage_mb`, `gpus`,
`gpu_types`, `tpu` or `os` for its `main` service. Admission checks the backend's create capabilities;
requests it cannot express are platform gaps, not malformed tasks. Unset fields and `os = "linux"` need no capability.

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
| `overrides`, `timeout_multiplier` | when given | what the run changed against the task directory |
| `timeouts` | when given | the budgets the run set, in seconds by phase |

A key whose value is empty is omitted.

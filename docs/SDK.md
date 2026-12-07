# SDK surface

What a consumer, a harness author and an extension package built on Flotilla may import -- and what
each side may rely on. The surface is `import flotilla` for running tasks and writing harnesses,
`flotilla.verifier` (`Infra`, `Result`) for the scripts that grade a task, `flotilla.flow.oracle`
(`OracleHarness`) for the built-in harness, and `flotilla.testing` for contract tests. Everything else
is internal, the runtime included: there is no public way to open an environment outside a run. The
import contracts in `pyproject.toml` pin the layer graph, not module layouts, so deep imports move
without notice. [Task flow](Task_Flow.md) uses each of the run's names, and the [client API](API.md)
describes the calls.

## Imported from `flotilla`

| Symbol | What it is |
|---|---|
| `PlatformConfig` | The deployment configuration: `from_toml`, `bind_credentials`, `registry.credential_envs` |
| `Flotilla` | The client: one launch's `plan`, `run` and `close` |
| `RunConfig` | What one run decides: harness bindings, parameters, default size, the run config in `task.toml`'s shape |
| `EnvironmentResources` | The size a run gives every service whose task declares none |
| `Plan` | A task planned for one run, before anything is created |
| `Group` | One container group of a plan: its services and sizes, its open budget, its warnings |
| `Refused` | A planning error, raised before anything is created; `origin` says whose it is |
| `Verdict` | The one result of a run, as written to `verdict.json` |
| `Harness` | The protocol a harness implements: `capabilities`, `mounts`, `run` |
| `HarnessCapabilities` | What a harness can give an Actor: Skills, MCP transports and headers, trajectories |
| `ActorSpec` | The Actor a harness runs: instruction, user, env, workdir, MCP servers, Skills |
| `ActorService` | The handle on the Actor's service: execution, processes with redirected streams, directories and files |
| `ActorReport` | How an Actor ended and how long it took |
| `SharedVolume` | A read-only input a harness mounts into its Actor's service |
| `Process` | A background process started on a service |
| `ExecResult` | A foreground exec's outcome: exit code, output, timeout flag |
| `ProcessStatus` | A background process's status, by process ID |
| `ErrorCategory` | Why a platform call failed; the core's retry decisions use it |
| `FlotillaError` | Platform-side failure, carrying `stage` (set by the core), `category`, `retryable` |
| `CommandBusy` | The exec channel rejected a command before accepting it |
| `ExecOutcomeUnknown` | An exec may have taken effect; never a result, never replayed |
| `CleanupError` | Cleanup left resources behind; carries the `CleanupReport` |
| `CleanupReport` | What a close released and what it could not |
| `RuntimeEvent` | One diagnostic event, delivered best-effort to `on_event` |

## `flotilla.testing`

Contract-test doubles for downstreams, shipped in the wheel behind the `testing` extra:
fake clocks, a fake registry (`FakeConfigs`), task-tree planning fixtures, a fake platform
(`FakePlatform`, `SharedTree`), and a task harness (`TaskHarness`, `prepared_source`)
that drives a real task environment -- transfers and grading included -- on that platform. The
runtime never imports it. See [the integration guide](Integration_Guide.md).

## Stability

Before 1.0, minor versions may contain breaking changes; the commit history records each of
them. Within that, the commitments below are what an extension can plan around:

- The tables above. Names are added without notice; a removal or a signature change shows in
  these tables' history, and every table is checked against its package's `__all__` by a unit
  test, so the doc and the surface cannot drift apart silently.
- `Flotilla.run`'s result: a graded run is a `scored` verdict, any other end is an `infra` or
  `invalid` verdict naming its phase, and only a `scored` verdict carries rewards.
  [Task flow](Task_Flow.md) lists what each status means.
- The layer graph: `models` at the bottom, `compose` offline, the runtime free of compose, the
  client on top of the flow ([Architecture](Architecture.md#layers)). The import contracts enforce it
  in CI, so an extension importing from a layer finds the same layer below it in every version.

## Errors: whose fault, and what to do

Grading returns an outcome; infrastructure fails by raising. A grading command's exit code
is the task's own result -- including nonzero -- and never an exception. Everything that
raises instead is about running the environment, and an extension mapping retries onto its own
protocol has two attributes to read: `FlotillaError.category` and `FlotillaError.retryable`.
A run does that mapping itself: it writes the failure into the verdict's `status`,
`phase`, `origin`, `reason` and `retryable` instead of raising, and raises only for a planning error
or a release it could not confirm.

| Situation | Raised type | Category | Retry |
|---|---|---|---|
| Sandbox create rejected: rate limit, capacity, transient transport | `FlotillaError` | `RATE_LIMITED` / `CAPACITY` / `TRANSIENT` | The core reconciles uncertain creates; the caller may reopen |
| The task's own services fail: start, health check, one-shot exit | `FlotillaError` | `SERVICE` | No -- the sample is discarded, the task is at fault |
| An environment is lost after readiness | `FlotillaError` | `LOST` | Yes -- infrastructure, after readiness |
| A command's outcome is unknown | `ExecOutcomeUnknown` | `TRANSIENT` | Never replay; never turn it into a result |
| A command's `timeout` passes before it is sent | `FlotillaError` | `CAPACITY` | Yes -- nothing ran and the environment is still usable |
| Cleanup cannot confirm deletion | `CleanupError` | -- | Close again or `flotilla gc`; the report says what is left |
| Grading exceeds its timeout | an `infra` verdict | -- | Policy choice; a longer `verifier.timeout_sec` or a discard |
| The task's data is malformed, or the deployment cannot create it | `Refused` at planning time, `origin` `task` or `platform` | -- | Fix the task or the deployment; the same task fails the same way every time |

`retryable` means the caller may try again, not that a command with side effects may be
replayed: `ExecOutcomeUnknown` is deliberately `retryable=False`, and nothing in the runtime
replays an exec. `COMMAND_BUSY` (`CommandBusy`) is a transient a caller may re-issue,
because the backend rejected it before accepting it; a backend's page lists its other
rejections of that kind.

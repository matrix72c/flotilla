# SDK surface

What a consumer, and an extension package built on Flotilla, may import -- and what each side
may rely on. The surface is `import flotilla` for the runtime, `flotilla.flow.run` (`RunConfig`,
`run`), `flotilla.flow.harness` (`Harness`, `ActorReport`, `HarnessCapabilities`) and
`flotilla.flow.verdict` (`Verdict`) for running a task end to end, `flotilla.verifier` (`Infra`,
`Result`) for the scripts that grade one, `flotilla.integrations.harbor` for
running harbor trials, and `flotilla.testing` for contract tests. Modules below those are
internal: the import contracts in `pyproject.toml` pin
the layer graph, not module layouts, so deep imports move without notice. [Task flow](Task_Flow.md)
uses each of the flow's names.

## Imported from `flotilla`

| Symbol | What it is |
|---|---|
| `Deployment` | Consumer entry point: planning, clients, validation, capacity |
| `Flotilla` | The runtime client: one per process, owns renewal, monitoring, cleanup |
| `OpenOptions` | What one run decides: timeouts, resources, mounts, exec environment |
| `Environment` | One running task: a group of sandboxes, one per service |
| `Service` | One service of an environment: exec, file transfer, health |
| `Process` | A background process started on a service |
| `TrialPlan` | What a task resolves to: everything one trial runs, in memory |
| `DatasetPeak` | Per-role maxima over a dataset, for sizing concurrency |
| `TaskValidation` | One task's validation outcome; failures reported, not raised |
| `EnvironmentInfo` | Resource metadata of an opened environment |
| `ServiceInfo` | One service's metadata inside `EnvironmentInfo` |
| `ExecResult` | A foreground exec's outcome: exit code, output, timeout flag |
| `ProcessStatus` | A background process's status, by process ID |
| `ErrorCategory` | Why a platform call failed; the core's retry decisions use it |
| `FlotillaError` | Platform-side failure, carrying `stage` (set by the core), `category`, `retryable` |
| `CommandBusy` | The exec channel rejected a command before accepting it |
| `ExecOutcomeUnknown` | An exec may have taken effect; never a result, never replayed |
| `AdmissionTimeout` | The admission queue's budget ran out, with the current counts |
| `CleanupError` | Cleanup left resources behind; carries the `CleanupReport` |
| `CleanupReport` | What a close released and what it could not |
| `ResourceReservation` | The admission budget of one environment, locally computed |
| `RuntimeEvent` | One diagnostic event, delivered best-effort to `on_event` |

## Imported from `flotilla.integrations.harbor`

| Symbol | What it is |
|---|---|
| `FlotillaTaskEnvironment` | The environment a harbor trial runs on: resolves its own task and role, opens and releases its own environment, and the per-process fleet |
| `FlotillaTaskOptions` | Its `--ek` options: `config` as a TOML path |
| `FlotillaEnvironment` | A borrowed view over one live handle: exec, file transfer, service stops |
| `shutdown` | Close every fleet this process opened; harbor's CLI may rely on exit instead |

The module is not re-exported at the top level -- `import flotilla` stays harbor-free -- and
its names import harbor itself, which is a required dependency of the distribution.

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
- The harbor adapter's ownership contract: each environment instance resolves its own task and
  role and releases exactly what it opened; grading stays in harbor's own loop.
  An extension that drives a trial through harbor keeps working when the internals change.
- `flotilla.flow.run`'s result: a graded run is a `scored` verdict, any other end is an `infra` or
  `invalid` verdict naming its phase, and only a `scored` verdict carries rewards.
  [Task flow](Task_Flow.md) lists what each status means.
- The layer graph: `models` at the bottom, `compose` offline, the runtime free of compose. The
  import contracts enforce it in CI, so an extension importing from a layer finds the same
  layer below it in every version.

## Errors: whose fault, and what to do

Grading returns an outcome; infrastructure fails by raising. A grading command's exit code
is the task's own result -- including nonzero -- and never an exception. Everything that
raises instead is about running the environment, and an extension mapping retries onto its own
protocol has two attributes to read: `FlotillaError.category` and `FlotillaError.retryable`.
`flotilla.flow.run` does that mapping itself: it writes the failure into the verdict's `status`,
`phase`, `origin`, `reason` and `retryable` instead of raising, and raises only for a planning error
or a release it could not confirm.

| Situation | Raised type | Category | Retry |
|---|---|---|---|
| Sandbox create rejected: rate limit, capacity, transient transport | `FlotillaError` | `RATE_LIMITED` / `CAPACITY` / `TRANSIENT` | The core reconciles uncertain creates; the caller may reopen |
| The task's own services fail: start, health check, one-shot exit | `FlotillaError` | `SERVICE` | No -- the sample is discarded, the task is at fault |
| An environment is lost after readiness | `FlotillaError` | `LOST` | Yes -- infrastructure, after readiness |
| A command's outcome is unknown | `ExecOutcomeUnknown` | `TRANSIENT` | Never replay; never turn it into a result |
| A command's `timeout` passes before it is sent | `FlotillaError` | `CAPACITY` | Yes -- nothing ran and the environment is still usable |
| The admission queue's budget runs out | `AdmissionTimeout` | -- | Yes, when capacity frees; queueing does not eat `startup_timeout` |
| Cleanup cannot confirm deletion | `CleanupError` | -- | Close again or `flotilla gc`; the report says what is left |
| Grading exceeds its timeout | `TimeoutError`; under `flotilla.flow.run` an `infra` verdict | -- | Policy choice; a longer `verifier.timeout_sec` or a discard |
| The task's data is malformed | `PlanError`, `TaskError`, `ValueError` at planning time | -- | Fix the task; the same task fails the same way every time |

`retryable` means the caller may try again, not that a command with side effects may be
replayed: `ExecOutcomeUnknown` is deliberately `retryable=False`, and nothing in the runtime
replays an exec. `COMMAND_BUSY` (`CommandBusy`) is a transient a caller may re-issue,
because the backend rejected it before accepting it; a backend's page lists its other
rejections of that kind.

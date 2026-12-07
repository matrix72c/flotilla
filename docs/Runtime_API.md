# Runtime API

Import public types from `flotilla`. Configuration is loaded locally at construction; `start()` begins remote ownership. The client runs renewal, monitoring, and cleanup on its own event-loop thread, independent of the caller's event loop.

## Environments

| Operation | Behavior |
|---|---|
| `Flotilla(config=..., on_event=None)` | Owns a configuration snapshot and one runtime; do not share across processes |
| `await fleet.start()` | Shared, idempotent initialization |
| `await fleet.open(plan, options=None)` | Opens a plan resolved from a task directory; builds and uploads nothing |
| `async with fleet.environment(plan, options=None)` | Opens and releases on exit |
| `await env.info()` / `await env.check()` | Resource metadata / current health and ownership check |
| `await env.release(timeout=None)` | Idempotent, confirmed environment cleanup |
| `await fleet.drain(timeout=None)` | Waits for pending cleanup; does not release active environments |
| `await fleet.close(timeout=None)` | Releases owned environments and closes the runtime; returns a cleanup report |

A graded task is one plan per environment, opened one at a time: `deployment.plan(source)` resolves the agent's, and the verifier's plan (when the task declares a separate verifier) comes from the same task directory. Grading itself -- running `bash /tests/test.sh` in the environment the task's declaration picks and reading the reward -- belongs to your runner; `flotilla.flow.run` runs that whole loop over this API. Release each environment yourself, in `finally`.

`TrialPlan` is the in-memory boundary for `fleet.open`: everything one trial runs, resolved from the task directory in this process. `open` takes only a plan; resolve the task directory first with `deployment.plan(task_dir)`. Checking a whole set of tasks before a sandbox is spent on it is the same local computation, run per task (`deployment.validate`, or `flotilla inspect` as a command). [Running tasks](Native_Tasks.md) documents task files and path binding.

A trial volume that starts with content is written before the trial's instances are created, through a temporary **storage sandbox** for each operation: an ordinary instance of the storage image, labeled with the launch and the `storage` role, deleted once the operation ends, and swept by label with the rest of the launch if that deletion is not confirmed. The storage image is a scratch image with one pinned BusyBox; it needs no Python, Harbor, Compose, Docker or push credentials.

`OpenOptions` accepts `request_id`, `startup_timeout`, `lifetime`, per-service `exec_env` and `resources`, `parameters` and `external_mounts`. Resource overrides support CPU and memory. Compose variables are resolved when the task is planned, so `parameters` are the values planning interpolates; only explicit network-policy targets are interpreted as network destinations.

One budget bounds the whole open: `startup_timeout` starts when the open begins and ends when the environment is ready. The caller sets it -- `flotilla.flow.run` passes the task's `[environment].build_timeout_sec` -- and `None` leaves it unbounded. There is no queue: the caller decides how many environments are open at once, and a platform refusing for want of quota is this open's answer. `lifetime` starts at readiness and cannot exceed `runtime.run_timeout_s`.

The egress a group opens with comes from its plan (the task's `[environment]`). A phase that changes it calls `await env.set_egress(policy)`, which gives every unit its egress under that policy and keeps its peers; a unit the task keeps off the external network stays off whatever the phase says.

## Shared-storage stat read recovery

The toolkit's `SandboxRoot.stat`, the metadata read (permission bits, owner, size) on shared storage through a storage sandbox, **retries transient/rate-limited transport errors and unknown command responses** (for example an HTTP 504 after sending `stat`): at most five attempts with 0.5/1/2/4 second delays and a 30-second retry-admission window. Command exit failures and malformed stat output are not retried. Cancellation interrupts recovery. OpenSandbox result downloads already use the HTTP layer's bounded idempotent GET retries; no outer download or batch retry multiplies them. Generic execution, writes, copies, builds and workloads remain non-replayed even when their response is unknown.

These limits bound retry admission and added waiting, not kernel-blocked reads on a hard NFS mount. Existing command timeouts, settled cancellation and cleanup remain in force. This is transient-read recovery, not a repair of the underlying storage service.

## Services and processes

`env.agent` is the main service; `env.service(name)` selects another service.

- `await service.exec(argv, timeout=None, cwd=None, env=None, uid=None, gid=None)` returns `ExecResult(exit_code, stdout, stderr, timed_out)`. Output is bytes. `argv` is an argument sequence without implicit shell interpretation. `timeout` defaults to `runtime.exec_default_timeout_s`.
- `await service.shell(command, shell="/bin/sh", ...)` explicitly invokes a shell.
- `await service.start_process(argv, ...)` returns a `Process`; `await process.status()` reports its state. Release the environment or terminate its service to end its owned background processes.
- `read_file` / `write_file` transfer bytes; `stat` says what is at a path (None when nothing is); `identity` resolves a `user` (`name`, `uid`, optionally `:group`) to `uid:gid` by Docker's rules against the image's own `/etc/passwd` and `/etc/group`. `upload_file`, `download_file`, `upload_dir`, and `download_dir` transfer local paths through the instance's `FileRoot`; a backend that stages an archive in the instance uses `[transfer].scratch_dir` (the `/.flotilla` tmpfs on a read-only root). Transfers enforce path constraints and the backend's `max_transfer_bytes`; links and special files are refused on the way in and, on the way out, kept inside the tree or skipped by Harbor's rules. `upload_dir` places the tree as the service's own identity or as the `uid`/`gid` given; a tree placed as root is made readable by every identity.
- `await service.terminate()` confirms deletion of that service while allowing surviving sidecars to remain usable.

## Cancellation and errors

Commands are non-idempotent and are never automatically replayed. Execution tracks whether a request was sent and its remote command ID, including background starts. Cancellation waits for termination confirmation or for invalidation and transfer of cleanup responsibility. While that confirmation is pending, a new command in the same service is refused with a non-retryable error (`command cancellation is being confirmed`); the other services keep serving, and a call that addresses the whole environment is refused as well. Cancellation during result delivery is covered by the same ownership rule.

One rejection is retried: a 429 rate limit refused the request before any effect, so nothing ran, and the transport retries it with the same bounded backoff it uses for idempotent requests. When the refusals persist the error surfaces as `rate_limited` — a known no-effect outcome, never converted to an unknown one. A 429 that carries `QUOTA_EXCEEDED` is a quota refusal instead: it is not retried and surfaces as `capacity`, the same kind of known no-effect outcome.

`timeout` is one budget for each of two phases. It bounds the wait for a command slot in this client and for a connection at the backend; once the command is sent, it starts again as the command's deadline. If it passes before the command is sent, the call raises a retryable `CAPACITY` `FlotillaError`: nothing has run and the environment stays usable. `timed_out=True` means the command's deadline expired after it was sent and remote stopping was confirmed. A normal signal exit is an ordinary execution result. Missing IDs, missing status records, or unconfirmed termination produce `ExecOutcomeUnknown`; the environment is invalidated and released. Do not retry unknown execution automatically.

The environment's `lifetime` does not shorten a command's budget. When it ends, or when the environment or its service is released while commands are in flight, a command that was sent gets `ExecOutcomeUnknown` and one still waiting gets the `CAPACITY` error; file transfers and process status get `LOST` (`INVALID` for a terminated service). These replace the `CancelledError` that only the caller's own cancellation produces. Cancelling a command keeps the environment unless its service is then proven lost.

`CommandBusy` means the backend explicitly rejected the command before accepting it. Foreground and background calls raise this error without releasing the environment or automatically replaying the command. A busy healthcheck waits for its next interval; an unknown healthcheck outcome fails startup and triggers cleanup. A backend's other refusals before any effect are documented with the backend and behave the same way.

```python
from flotilla import CleanupError, ExecOutcomeUnknown

try:
    result = await env.agent.exec(["make", "test"], timeout=600)
except ExecOutcomeUnknown:
    # The command may or may not have run. The environment is already invalidated;
    # open a new one instead of retrying blindly.
    raise
if result.timed_out:
    ...  # the deadline expired and the remote process was confirmed stopped

try:
    await env.release()
except CleanupError as exc:
    print(exc.report)  # what is still left on the platform
```

`FlotillaError` carries `stage`, `category`, and `retryable`; a platform raises it without a stage and the core names the stage of the trial the failure belongs to. These describe an operation's failure, not permission to replay a command. HTTP exceptions exclude raw remote response bodies. Do not add command output, credentials, or complete configuration objects to diagnostics.

`CleanupReport.clean` requires no remaining instances and no uncertain creates. Each unclean `CleanupRecord` in `report.remaining` has a `reason` (`create_in_flight`, `create_outcome_unknown`, `delete_unconfirmed`, or `in_progress`) and, when one was seen, the last related `error`. `CleanupError` exposes that report. Context managers preserve a primary application error and attach cleanup failure information. A timed-out waiter does not cancel an owned deletion. A cleanup is about instances: once they are confirmed deleted the record is clean, whatever is still under the launch directory on shared storage. A cleanup that could not confirm the deletions stays in the report, and the client retries it in the background (1 s delay, doubling up to 60 s).

`Flotilla.close()` retries each still-unconfirmed cleanup once, within the same close timeout, using retained ownership records and not a scan of unrelated resources. It does not touch `launches/<launch>`: the directory, with every trial directory below it, stays on shared storage, and `flotilla gc` collects it once no unit of the launch is listed at two observations. Persistent failures and exhausted deadlines still produce an unclean report; successful final cleanup does not retroactively accept an episode whose release failed.

## Diagnostic events

`on_event` receives `RuntimeEvent` on a separate dispatcher thread. Callbacks must be thread-safe. The queue holds 1024 diagnostic events; when full, new events are dropped and counted internally. Events are best-effort observations, never lifecycle acknowledgements. Slow callbacks cannot delay renewal or cleanup. No argv, output, environment values, or credentials are included in event fields.

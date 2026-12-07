# Client and harness API

Import public names from `flotilla`. A client is one launch: it plans and runs tasks on one deployment and owns
everything it creates until `close`. Environments are opened only inside a run; there is no public way to open
one on its own.

## The client

| Operation | Behavior |
|---|---|
| `PlatformConfig.from_toml(path)` | Load the deployment configuration (the platform file); `config.bind_credentials(env_file)` binds its platform credential from a literal `KEY=value` file, and `config.registry.credential_envs` names the variables the registry credentials are read from |
| `Flotilla(config, on_event=None)` | One launch: a configuration snapshot, the runtime and the image-config cache; do not share across processes |
| `client.plan(task_dir, run_config) -> Plan` | The planning step of a run, creating nothing; raises `Refused` |
| `await client.run(task_dir, run_config) -> Verdict` | One run: plan, open, Setup, Actors, collect, verify, `verdict.json` ([Task flow](Task_Flow.md)) |
| `await client.close() -> CleanupReport` | Stops the launch's processes, deletes its instances and confirms the deletions; safe to call again |
| `async with Flotilla(config) as client:` | Closes on exit, raising `CleanupError` when the report is not clean |

Planning reads the task directory and each image's config, and nothing else remote: a client that has only
planned never reached the platform, and closes without calling it. The runtime starts at the first run, and
runs its renewal, monitoring and cleanup on its own event-loop thread, independent of the caller's loop.
How many runs are in flight at once is the caller's decision; there is no queue, and a platform refusing for
want of quota is that run's answer.

`RunConfig(run_id, output_dir, harnesses={}, params={}, default_resources=..., config={}, timeout_multiplier=None)`
is what one run decides. `config` is in `task.toml`'s shape and replaces the task's fields of the same name;
`harnesses` binds each Actor to one `Harness`. Planning alone may leave `harnesses` empty, which skips the
harness checks and mounts -- that is how `flotilla inspect` checks a dataset -- while a run refuses unless
every Actor is bound once. Planning reads neither `run_id` nor `output_dir`.

A `Plan` holds the task as the run config wrote it (`definition`), the group the Actors run in (`run`) and,
in `separate` mode, the group grading opens (`verifier`); `plan.groups` lists them in the order a run opens
them. Each `Group` reports its `services` (name to the size it opens with), its `build_timeout_sec` -- the one
budget for opening it -- and the Compose fields the dialect kept with a remark (`warnings`).

## Harnesses and the service handle

A `Harness` has `capabilities` (`HarnessCapabilities`), `mounts` -- read-only inputs (`SharedVolume`, with
`root` naming an `[inputs.<name>]` root) the flow mounts into the service the Actor runs in -- and
`async run(actor, service, out) -> ActorReport`. `actor` is an `ActorSpec` with placeholders substituted and
`user` as `uid:gid`; `out` is the harness's own output directory. The flow enforces the Actor's
`timeout_sec`: at the limit it cancels `run` and stops every process started through `service`.

`service` is an `ActorService`: that one service's files and execution, nothing else. Paths are absolute
paths in the service; `uid`/`gid` default to the service's own identity.

- `await service.exec(argv, timeout=None, cwd=None, env=None, uid=None, gid=None)` returns `ExecResult(exit_code, stdout, stderr, timed_out)`. Output is bytes. `argv` is an argument sequence without implicit shell interpretation. `timeout` defaults to `runtime.exec_default_timeout_s`.
- `await service.start_process(argv, ..., stdin=None, stdout=None, stderr=None)` returns a `Process`. `stdin` is a file the process reads its input from; `stdout` and `stderr` are files its output goes to, created or truncated. Each is opened as the process's identity, the way a shell's `<`, `>` and `2>` open them: a missing `stdin` ends the process before it runs. `await process.status()` reports a `ProcessStatus`; `await process.wait(timeout=None, poll_interval=0.2)` stops waiting at its timeout without stopping the process; `await process.stop()` returns once termination is confirmed.
- `await service.mkdir(path, mode=0o755, uid=None, gid=None)` is `mkdir -p` as that identity: the directories it creates are theirs; one that exists keeps its mode and owner.
- `read_file` / `write_file` transfer bytes (a file written is the service's own); `stat` says what is at a path (None when nothing is); `identity` resolves a `user` (`name`, `uid`, optionally `:group`) to `uid:gid` by Docker's rules against the image's own `/etc/passwd` and `/etc/group`. `upload_file`, `download_file`, `upload_dir`, and `download_dir` transfer local paths. Transfers enforce path constraints and the backend's `max_transfer_bytes`; links and special files are refused on the way in and, on the way out, kept inside the tree or skipped by Harbor's rules. `upload_dir` places the tree as the service's own identity or as the `uid`/`gid` given; a tree placed as root is made readable by every identity.

A harness returns `completed`, `max_turns` or `failed`; a process that never started, a stop that cannot be
confirmed and any platform error are raised, and the run's verdict names the harness as the origin.
`flotilla.flow.oracle.OracleHarness(task_dir)` is the built-in harness that runs the task's reference solution.

## Cancellation and errors

Commands are non-idempotent and are never automatically replayed. Execution tracks whether a request was sent and its remote command ID, including background starts. Cancellation waits for termination confirmation or for invalidation and transfer of cleanup responsibility. While that confirmation is pending, a new command in the same service is refused with a non-retryable error (`command cancellation is being confirmed`); the other services keep serving, and a call that addresses the whole environment is refused as well. Cancellation during result delivery is covered by the same ownership rule.

One rejection is retried: a 429 rate limit refused the request before any effect, so nothing ran, and the transport retries it with the same bounded backoff it uses for idempotent requests. When the refusals persist the error surfaces as `rate_limited` — a known no-effect outcome, never converted to an unknown one. A 429 that carries `QUOTA_EXCEEDED` is a quota refusal instead: it is not retried and surfaces as `capacity`, the same kind of known no-effect outcome.

`timeout` is one budget for each of two phases. It bounds the wait for a command slot in this client and for a connection at the backend; once the command is sent, it starts again as the command's deadline. If it passes before the command is sent, the call raises a retryable `CAPACITY` `FlotillaError`: nothing has run and the environment stays usable. `timed_out=True` means the command's deadline expired after it was sent and remote stopping was confirmed. A normal signal exit is an ordinary execution result. Missing IDs, missing status records, or unconfirmed termination produce `ExecOutcomeUnknown`; the environment is invalidated and released. Do not retry unknown execution automatically.

An environment lives at most `runtime.run_timeout_s` from readiness, which does not shorten a command's budget. When it ends, or when the environment or its service is released while commands are in flight, a command that was sent gets `ExecOutcomeUnknown` and one still waiting gets the `CAPACITY` error; file transfers and process status get `LOST` (`INVALID` for a terminated service). These replace the `CancelledError` that only the caller's own cancellation produces. Cancelling a command keeps the environment unless its service is then proven lost.

`CommandBusy` means the backend explicitly rejected the command before accepting it. Foreground and background calls raise this error without releasing the environment or automatically replaying the command. A busy healthcheck waits for its next interval; an unknown healthcheck outcome fails startup and triggers cleanup. A backend's other refusals before any effect are documented with the backend and behave the same way.

```python
result = await service.exec(["make", "test"], timeout=600)  # in a harness
if result.timed_out:
    ...  # the deadline expired and the remote process was confirmed stopped
# ExecOutcomeUnknown is not caught: the command may or may not have run, the environment is already
# invalidated, and the run's verdict says so.
```

`FlotillaError` carries `stage`, `category`, and `retryable`; a platform raises it without a stage and the core names the stage of the trial the failure belongs to. These describe an operation's failure, not permission to replay a command. HTTP exceptions exclude raw remote response bodies. Do not add command output, credentials, or complete configuration objects to diagnostics.

`CleanupReport.clean` requires no remaining instances and no uncertain creates. Each unclean `CleanupRecord` in `report.remaining` has a `reason` (`create_in_flight`, `create_outcome_unknown`, `delete_unconfirmed`, or `in_progress`) and, when one was seen, the last related `error`. `CleanupError` exposes that report. Context managers preserve a primary application error and attach cleanup failure information. A timed-out waiter does not cancel an owned deletion. A cleanup is about instances: once they are confirmed deleted the record is clean, whatever is still under the launch directory on shared storage. A cleanup that could not confirm the deletions stays in the report, and the client retries it in the background (1 s delay, doubling up to 60 s).

`Flotilla.close()` retries each still-unconfirmed cleanup once, within the same close timeout, using retained ownership records and not a scan of unrelated resources. It does not touch `launches/<launch>`: the directory, with every trial directory below it, stays on shared storage, and `flotilla gc` collects it once no unit of the launch is listed at two observations. Persistent failures and exhausted deadlines still produce an unclean report; successful final cleanup does not retroactively accept an episode whose release failed.

### Shared-storage stat read recovery

The toolkit's `SandboxRoot.stat`, the metadata read (permission bits, owner, size) on shared storage through a storage sandbox, **retries transient/rate-limited transport errors and unknown command responses** (for example an HTTP 504 after sending `stat`): at most five attempts with 0.5/1/2/4 second delays and a 30-second retry-admission window. Command exit failures and malformed stat output are not retried. Cancellation interrupts recovery. OpenSandbox result downloads already use the HTTP layer's bounded idempotent GET retries; no outer download or batch retry multiplies them. Generic execution, writes, copies, builds and workloads remain non-replayed even when their response is unknown.

These limits bound retry admission and added waiting, not kernel-blocked reads on a hard NFS mount. Existing command timeouts, settled cancellation and cleanup remain in force. This is transient-read recovery, not a repair of the underlying storage service.

## Diagnostic events

`on_event` receives `RuntimeEvent` on a separate dispatcher thread. Callbacks must be thread-safe. The queue holds 1024 diagnostic events; when full, new events are dropped and counted internally. Events are best-effort observations, never lifecycle acknowledgements. Slow callbacks cannot delay renewal or cleanup. No argv, output, environment values, or credentials are included in event fields.

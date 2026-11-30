# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/). Before 1.0, minor versions may contain breaking changes.

## [Unreleased]

### Added

- `Platform.ping`: a liveness read off the command channel, used by `check()` to review a probe the command channel never answered. The OpenSandbox backend answers it from execd's `GET /ping` over the maintenance pool without waiting for the daemon to come up; `FakePlatform` answers while the instance exists.
- `Unit.uploads` and the trial `upload` stage: the client packs each unit's declared task files and directories locally, lands one archive through the platform's file channel, and extracts it with the pinned busybox as the unit's own identity, before its services start — a single-file source lands at its target itself. A `None` source creates an empty directory where a single-service named volume would sit. `timeouts.upload` (default 300 s) bounds the stage, and `[transfer].scratch_dir` (default `/tmp`) names the in-sandbox scratch directory for every unit-side transfer in both directions; a read-only-root unit ignores it and keeps its scratch on the runtime mount.
- A multi-service shared volume's source is seeded through the anchor: the client packs the directory, `Anchor.upload` lands one staging archive, the anchor's busybox extracts it into the volume, and the staging file is removed. Only references that share live storage — a bind group with a writer and several referencing services, or any reference on a read-only-root service — become platform storage; everything else is uploaded per sandbox.

- `flotilla.integrations.harbor:FlotillaTaskEnvironment`: `harbor run --env flotilla.integrations.harbor:FlotillaTaskEnvironment --ek config=<path>` runs one harbor trial, each instance opening the one environment its role needs (the agent instance main, a separate verifier instance the verifier) and releasing it on `stop`, with one fleet per process (`shutdown()` closes it). Grading in another process just opens its own verifier environment.
- `flotilla.testing.task`: `TaskHarness`, `prepared_source`, `write_task` and `VERIFY_COMMAND` drive a real task environment through open, transfer and grading on the fake platform.
- `docs/SDK.md`: the import surface of `flotilla`, `flotilla.integrations.harbor` and `flotilla.testing`, stability commitments, and the error classification; a unit test checks each table against `__all__`. `CommandBusy` is exported at the top level.
- `InstanceState.internal_address` (optional): the address the platform reports with the instance's state. The OpenSandbox backend answers `internal_address()` from the sandbox's `podIP`, read with `get` and `list`, and runs the two `ip` commands inside the sandbox only for an instance adopted without one.
- `flotilla.platform.base.RouteMissing`: the OpenSandbox proxy's answer for a sandbox it holds no route for (transient, refused before any effect). The backend rebuilds the route with one detail read and sends the request again; when that read no longer finds the sandbox, the request fails as `NOT_FOUND`.
- `[platform]`: `list_visibility_s`, `max_ttl_s`, `max_label_value_len`, `link_max_members`, `implicit_egress` and `cluster_dns`, declared per deployment. `reaper.grace + platform.list_visibility_s < reaper.gc_window` and `reaper.anchor_ttl <= platform.max_ttl_s` are checked at load.
- `flotilla.compose.plan_task.plan_task` and `PlatformConfig.plan_for(task, task_dir, configs)`, the single way a task directory becomes a `TrialPlan`; `Deployment.plan(task_dir)` and `Deployment.plan_environment(task, task_dir, options)` for consumers. The plan carries the task directory, where uploads and volume sources are read.
- `flotilla.runtime.client.with_options` applies one run's `OpenOptions` (`resources`, `external_mounts`) to a plan resolved without them.
- `flotilla.registry.ImageConfigs` reads image configs from a registry over HTTP, by digest, with in-memory and optional on-disk caching. The token realm comes from the registry's `WWW-Authenticate` challenge.
- `flotilla.inspect` (`inspect_source`, `sources_of`) and `flotilla inspect`: check task directories without creating anything; nonzero exit if any task would not open.
- `Deployment.management_anchor()`: a temporary Anchor for shared-storage work outside a run.
- `ResourceDefaults.for_services`.
- Compose `extra_hosts` (literal addresses; `host-gateway` rejected), `links`, `volumes_from`, top-level `x-*` fields, and `devices: /dev/fuse`. **Breaking** for deployments setting `fuse` in a static extensions table: that key is now written per instance and rejected there.
- `flotilla.Deployment`: one consumer entry point for planning, clients, credentials binding (`bind_credentials` reads only `credential_env`), validation, capacity and runtime layers.
- Caller-owned external read-only mounts (`OpenOptions.external_mounts`), excluded from trial volume lifecycle management.
- Backends are selected with `backend = "<name>"` and configured in `[backends.<name>]`; another backend is registered in the in-tree `BACKENDS` table. A backend also decides where compose reads each image's config (`image_configs`); the built-in returns `flotilla.registry.ImageConfigs` configured by `[registry]`.
- Opt-in read-only root filesystems, native tmpfs and `shm_size` on the `sandbox-system-v1` filesystem dialect, verified per instance against the effective configuration.
- Compose `privileged: true` (warning) and `devices` `/dev/kvm` / `/dev/net/tun` (with `cap_add: [NET_ADMIN]` for TUN), run on the privileged runtime with per-instance device extensions.
- Task-level `network_mode = "no-network"` / `allow_internet = false`, explicit cluster DNS declarations, and opt-in sandbox ingress enforcement; Compose `network_mode: none` checks outbound exceptions and inbound isolation.
- Correlated execd request timing logs, without command contents or credentials.
- A single-service trial skips the internal-address lookup and the `/etc/hosts` write (no peer exists), so a backend with no internal address per sandbox runs it; declared `extra_hosts` are still written.
- Compose `${VAR:+alt}` / `${VAR+alt}`, nested references in defaults, and Harbor's `CONTEXT_DIR`.
- `Deployment.close()` and `async with Deployment(...)`: a deployment releases the image-config reader it asked its backend for. `ImageConfigSource` gains `close()`, which a backend's own reader implements too.

### Changed

- A unit whose create failed is deleted and recreated up to four more times, after waits of 30 s, 60 s, 120 s and 240 s (`RECREATE_DELAYS_S`), instead of once at once. The create stage budget still bounds the whole run, and a non-retryable or `LOST` failure is not retried. Platform trouble comes in windows of minutes and the immediate retry landed in the same one: on a real OpenSandbox deployment 16 of 19 recreated sandboxes failed again within seconds, while creates were succeeding again about a minute later.
- A health check the command channel could not confirm no longer marks the trial lost at once. The no-op probe gets 15 s instead of 5 s, and when the check budget passes with probes taken in, or a probe's query fails, `check()` pings each unit whose probe was taken in (10 s budget, off the command channel): a daemon that answers leaves the trial unconfirmed (`TRANSIENT`, retryable, with the original failure as its cause) and only one that does not answer is lost. Units retired during the check are not pinged.
- The first request to each OpenSandbox instance waits for execd to answer `/ping`: at most 30 s, once per instance, and stop confirmation does not wait. The platform reports `Running` before the proxy route is active and the guest's execd is up, and a command is never replayed, so a single-instance trial's first command could fail with 409 `sandbox route not active` or a transport error.
- A proxied `404 sandbox route not found` is no longer read as a lost command record. It is `RouteMissing`; one `GET /v1/sandboxes/{id}` rebuilds the route and the request is sent again. Only a sandbox that read no longer lists fails as `NOT_FOUND`.
- Create sends the requested expiry as `timeout` without a floor; an expiry below 60 s used to be raised to 60 s silently.
- A command's `timeout` is one budget per phase: it bounds the wait for a client execution slot and for a backend connection, then starts again as the command's deadline once the command is sent. A command that is not sent when it passes raises a retryable `CAPACITY` error and the environment stays usable; a sent command gets its whole budget even when the environment's lifetime is nearer. The environment's lifetime no longer shortens `proc.timeout_s` and no longer raises a built-in `TimeoutError`: it ends in-flight commands with `ExecOutcomeUnknown` (sent) or the `CAPACITY` error (unsent) and releases the environment. The same errors replace the bare `CancelledError` when a release or a service termination interrupts a command; the caller's own cancellation still raises `CancelledError`. One call can now wait up to slot queue + connection queue + run, each bounded by `timeout`, plus the stop confirmation.
- The stop confirmation after a command deadline or a cancellation has one budget, `runtime.cancel_confirm_timeout_s`; the exec channel used to allow itself 30 s. The backend receives it as `ExecdSettings.confirm_timeout_s`.
- A cancelled command keeps its environment unless its service is then proven lost; an unconfirmed or voided health result is left to the next `check()` instead of releasing it.
- `env.check()` marks the environment lost only for a probe that was sent and failed, or for a platform that failed to answer. When the budget passes with every probe still unsent, it returns a retryable `TRANSIENT` error and nothing is marked. A probe that expired or was refused before it was sent is repeated within the budget like a transport failure. Probes carry an `ExecAttempt`, so they take the workload connection pool (a new connection each) instead of the maintenance pool.
- A cleanup whose instances are deleted but that left directories behind returns its admission reservation at once and retries the removal in the background (1 s, doubling to 60 s); `close()` still retries it once more. Admission counts active environments instead of scanning them.
- `flotilla.testing.platform.FakePlatform.exec` sets `attempt.sent` on entry and clears it for a refused-before-effect fault. A `timeout_s` that passes with the stop confirmed is not modelled; tests patch `exec` to emulate it.
- **Breaking:** internal module paths are reorganized into packages; the documented SDK entry points (`flotilla`, `flotilla.integrations.harbor`, `flotilla.testing`) are unchanged. The probe driver is `flotilla.probe` with `checks` / `network` / `opensandbox` submodules; the anchor tooling is `flotilla.anchor_build` with its `assets` package; `flotilla.busybox` → `flotilla.share.busybox`; `flotilla.units` → `flotilla.compose.units`; `flotilla.scan` is `flotilla.inspect.scan`; `flotilla.environment` → `flotilla.deployment`; `flotilla.resources` → `flotilla.models.platform`. `flotilla.config` is a package: the section models live in `flotilla.config.sections` and the built-in backend's settings and class in `flotilla.platform.opensandbox.settings` / `.backend`, all re-exported from `flotilla.config`.
- A service `image:` may name a tag; `ImageConfigs.resolve` (formerly `image_config`) pins it to the digest the registry returns and reads that digest's config, once per tag per process. The plan's units and the run record carry the digest, so a tag moving later cannot change what a running trial uses, and a task directory no longer needs its tags rewritten to digests before a run.
- User commands (`exec` with an `ExecAttempt`) never reuse an HTTP connection: the workload pool keeps no idle connections, so a connection pinned to a proxy backend that stopped answering cannot wedge later commands in the same process. The execd end log gains `phases=` offsets (`connect`, `connected`, `sent`, `status_wait`, `status`), which locate where a request that ended without a status line stopped.
- `Deployment.setup_budget()` is the per-phase timeouts' sum capped by `runtime.startup_timeout_s`, the bound one open really has.
- The import contracts pin the current layer graph: `models` at the bottom, `compose` offline, the runtime free of `compose` and of every consumer layer.
- **Breaking:** the shared vocabulary lives in `flotilla.models`. `flotilla.core.plan` → `flotilla.models.plan`; `flotilla.native.models` → `flotilla.models.paths` (its `Artifact`, `Verification` and `check_against_plans` are removed, see below); `flotilla.platform.filesystem` → `flotilla.models.filesystem`; the value objects and errors of `flotilla.platform.base` → `flotilla.models.platform` (still re-exported from `platform.base`). The top-level `flotilla` surface is unchanged.
- **Breaking:** `flotilla.integrations.harbor_source.task_environments` is `flotilla.compose.harbor_source.task_environments`.
- **Breaking:** `harbor` is a required dependency (`harbor>=0.26.0,<0.27`, from PyPI); the `harbor` extra is gone.
- **Breaking:** the spec is a `PlatformConfig` loaded from a TOML file: `PlatformConfig.from_toml(path)` / `Deployment.from_toml(path, credentials=...)`, `Flotilla(config=...)`, and every CLI command's `--config`. `FlotillaConfig.load` and the `--deployment` flag are renamed; a backend is chosen with top-level `backend` and its `[backends.<name>]` table, so the file's shape no longer assumes OpenSandbox.
- **Breaking:** client-side paths in a spec (`agent_runtime.layers.<name>.local_root`) must be absolute.
- **Breaking:** `flotilla probe` measures only isolation and writes no report. `probe()` returns an `IsolationEvidence` of seven properties and their privileged counterparts; `--out` is gone.
- **Breaking:** the isolation gate is the probe's exit status. `FlotillaConfig.check_isolation` runs in the probe; clients no longer re-check a report. `EnvironmentInfo.security_gaps` is replaced by `accepted_security_gaps`.
- **Breaking:** flotilla reads Compose itself (`flotilla.compose.parse.load_project`) and no longer runs `docker compose config`. `tests/contract/compose_differential.py` compares the two readers; a bare `$VAR` and a `$` in an env file value are rejected.
- A `root`/`0` image `USER` or Compose `user` resolves to 0:0 without reading the image's `/etc/passwd`.
- Every rejected Compose field carries a category (`unimplemented`, `platform-gap`, `no-model`, `out-of-scope`, `unsafe`, `not-reproducible`, `docker-internal`), checked against the support table. Fields the sandbox API has no counterpart for (`cap_drop`, `security_opt`, `ulimits`, `sysctls`, `group_add`, `pid`, `ipc`, ...) say so, and `pids_limit`, `dns*`, `platform`, `memswap_limit` and `cgroup` are listed.
- `[share]` is optional; the built-in release `busybox-1.36.1-r31` is published from the Anchor image's BusyBox when missing.
- `[agent_runtime].layers.<name>.local_root` is optional.
- Compose fields that only change local Docker behavior (`init`, `logging`, `stop_signal`, `stop_grace_period`, `pull_policy`, `ports`, network `gw_priority`, bridge options, `depends_on.*.restart`) are recorded instead of rejected.
- `flotilla gc` finds launches from sandbox labels as well as `launches/`; without an anchor it deletes sandboxes by label only and exits 1. `--staging-age` bounds staging cleanup.
- `CleanupRecord` gains `reason` and `error`.
- **Breaking:** an open's budgets are split by phase: `OpenOptions.admission_timeout` (default `limits.admission_timeout`) bounds the admission queue and raises `AdmissionTimeout`; `startup_timeout` starts at admission.
- The share check at client start reads only `RELEASE.json` and confirms `bin/busybox`.
- `flotilla probe` and `gc` build their platform through the runtime's factory, so `opensandbox.privileged_extensions` applies to them too.
- **Breaking:** tmpfs requires native support; the empty-directory approximation is gone.
- **Breaking:** `PlatformConfig.anchor_settings` selects the client's own anchor with `runtime=True`; the keyword was `workspace=True`. The temporary anchors of `flotilla probe`, `flotilla gc` and `Deployment.management_anchor()` still take no argument.
- The trial's `upload` stage uploads to every unit at the same time instead of unit after unit; within a unit the plan's order still holds.
- The trial's `prepare` stage creates and seeds its volumes side by side, and opens the writable mounts of privileged-runtime units together; the trial directory is still created first and registered with the reaper before anything else.
- `OpenSandboxPlatform.link` sends every member's network policy in one round trip; a failed or cancelled link takes the remaining requests down with it before the error surfaces.
- `FlotillaTaskEnvironment.start` and `Deployment.validate` plan their tasks in a worker thread, so reading the registry no longer blocks the event loop other trials run on.
- `Execd.write_file` builds the multipart body in a worker thread and no longer scans the uploaded payload for the boundary; only the metadata part may not contain it.

### Removed

- **Breaking:** `flotilla.models.verification` (`Artifact`, `Verification`, `check_against_plans`), `flotilla.compose.verification` (`verification_of`, `artifacts_of`) and `flotilla.models.paths.absolute_path`: nothing consumed them, and `check_against_plans` was never called. The hidden tests stay out of a task's own inputs by the caller staging `tests/` for the verifier only.
- **Breaking:** native `harbor run` (`flotilla.integrations.harbor_native`), superseded by `FlotillaTaskEnvironment`.
- **Breaking:** `FlotillaConfig.base_dir` and `to_mapping()`.
- **Breaking:** the capability report (`capabilities.json`, `CapabilityReport`, its sections and states) and the functional probe checks.
- **Breaking:** the release and the manifest (`flotilla.manifest`, `flotilla.prepare`); a task directory becomes a trial in the process that runs it.
- **Breaking:** task files are not staged or mounted from platform storage: each sandbox's declared directories are uploaded by the client before its services start, and only references that share live storage become a trial-owned volume.
- **Breaking:** the Compose adapter (`compose/adapter.py`, `ComposeConfigAdapter`) and the `compose_adapter` arguments.
- **Breaking:** named volumes start empty instead of emulating Docker's copy-up.
- **Breaking:** flotilla no longer builds, adapts or publishes images. Compose `build:` is rejected (`out-of-scope`), and a non-root image `USER` is rejected instead of adapted.
- **Breaking:** the legacy Harbor source-task API (`HarborAttempt`, `HarborVerification`, `prepare/runner.py`, `share/publish.py`).
- **Breaking:** deferred interpolation (`runtime/values.py`, `RuntimeExpression`) and `OpenOptions.runtime_params`; references are resolved when the task is read.
- **Breaking:** image inspection of tmpfs and read-only mount targets during preparation.
- **Breaking:** the CLI is `inspect`, `probe` and `gc`; the other subcommands are gone.
- **Breaking:** `[datasets]` and dataset admission: a run names task directories itself, so the table, `TaskSource`, `Dataset`, the `flotilla.dataset` module and `Deployment.datasets()` are gone; `flotilla inspect` and the `sources_of` helper take task directories or roots as explicit arguments.
- **Breaking:** the `volume_file` capability: a single-file bind is uploaded by the client, so no platform file mount is involved and no deployment needs to declare one.
- **Breaking:** `Deployment.client_overhead()`. `Deployment.dataset_peak()` is a local calculation that builds no client; the per-client anchor overhead is `flotilla.runtime.client.client_reservation(config)`, which `Flotilla.client_reservation()` returns.
- Unreachable symbols: the `Backend.profile` / `FlotillaConfig.filesystem_profile` chain, `compile_host_volumes`, `compile_pvc_volumes`, `derive_dockerfile`, `share.release.release_json`.
- **Breaking:** the attempt workspace (`flotilla.runtime.workspace`, `Manager.release_workspace`, `RunRequest.workspace_id`, `OpenOptions.workspace_id` / `workspace_root` / `workspace_mounts`, `TrialPlan.workspace_root` / `workspace_mounts`). Nothing could create a workspace, so any `workspace_id` failed at `open`.
- **Breaking:** `[prepare].concurrency` and `[prepare].workspace_timeout`: nothing read them (an anchor's concurrency is `limits.anchor_concurrency`). A config still naming either is refused at load, like any unknown key.
- `images/management/`, the Harbor compiler image with a Docker daemon: nothing used it, and its build check imports `flotilla.integrations.workspace`, which does not exist.

### Fixed

- Cancelling a command of an environment that is already released, or was never opened, no longer fails inside the client's worker.
- A startup healthcheck does not fail on a probe that expired unsent in a queue or was refused; the round is skipped like a transient failure.
- A plan resolved beforehand keeps its run's `OpenOptions` (`resources`, `external_mounts`).
- A verifier role receives the agent's artifacts through harbor's trial loop, never a declared handoff mount; the never-wired `/handoff/agent` is gone.
- A declared named volume no service mounts is dropped, as Compose does.
- An undefined Compose variable without a default is refused instead of substituted with a blank string.
- `flotilla inspect` reads a task exactly as a run does.
- Read-only anchor `stat` recovers transient or unknown transport responses (at most five attempts, 30-second window) without replaying writes.
- Healthchecks propagate non-retryable execution errors, including unknown outcomes.
- A service with both `service_healthy` and `service_completed_successfully` dependents drives both conditions.
- A sandbox no longer expires while its environment is still starting.
- Environment variable names Docker accepts but shells do not (`discovery.type`) are passed through.
- A sandbox the platform never starts is recreated once after `timeouts.pending` (new, default 300 s) instead of holding its trial for `timeouts.create`.
- Commands waiting for a free HTTP connection are not counted as sent and do not run down their timeout.
- A lost create response is recovered after `timeouts.create_request` (new, default 60 s) by label lookup.
- A confirmed timeout of the internal health probe is retried within the check budget.
- execd command-stream `409 CONFLICT` is an explicit `CommandBusy` rejection.
- A 429 refused the request before any effect, so create, command and upload retry it with the bounded backoff instead of failing on the first refusal; a persistent refusal surfaces as `rate_limited`, never as an unknown outcome, and does not release the environment.
- `[opensandbox.extensions] runtimeClassName` names the runtime every non-privileged instance gets; the platform contract refuses `tmpfsMounts` under the kata and sysbox runtimes, so a deployment on one of them turns `native_tmpfs` off and Compose `tmpfs` is refused at admission instead of failing create on the platform.
- Network policy replacement sends the sandbox's execd access token (upstream returned 401).
- Command output from execd 1.1.1+ no longer doubles line terminators.
- A whole CPU count reaches the platform as a plain decimal (`10`, not `1E+1`), for declared resources and run overrides alike.
- A 429 carrying `QUOTA_EXCEEDED` is a quota refusal, not a rate limit: it is not retried and surfaces as `capacity`, a known no-effect outcome.
- A background process start uses the workload connection pool, so a long-lived process stream holds no keep-alive maintenance connection.
- `Flotilla.close()` closes the client's image-config reader, whether or not the client started; `flotilla inspect` closes the one it created.
- Sandbox listing requests `pageSize=100`, the maximum the platform manual documents.
- A registry that refuses the token its realm issued is reported as a refused credential (`refused the credentials offered for <host>`), not as an HTTP 401 status.

## [0.1.1] - 2026-10-20

Initial public release plus downstream orchestration contracts.

### Added

- Async Python API (`Flotilla`, `open_task`, `open_environment`, `environment`) for running a Compose task as one sandbox per service, with confirmed cleanup reports.
- Command execution with explicit argv, identity, and environment; background processes; binary file and directory transfers.
- Cancellation and timeout semantics that never replay commands and report unknown outcomes as `ExecOutcomeUnknown`.
- Automatic image preparation with Docker BuildKit, including digest resolution, mirroring, and derived images.
- Explicit network policies (`none`, allowlist, `any`) with CIDR or sandbox-ID peer links.
- OpenSandbox backend supporting the `current` and `legacy` execd protocols.
- CLI: `inspect`, `probe`, `gc`, and `share publish|verify|gc`.
- Optional Harbor 0.24.0 environment adapter (`flotilla.integrations.harbor:FlotillaEnvironment`).

- Environment-specific inspection and public resource reservations, including per-client anchor overhead.
- Process waits with bounded observation timeouts, and explicit stop with confirmed termination.
- Public `flotilla.testing` helpers for downstream contract tests, separate from runtime imports.

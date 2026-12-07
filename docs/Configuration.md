# Configuration reference

A platform is a TOML file, loaded with `PlatformConfig.from_toml(path)`. Every section below is a table of it, so loading reports a missing or misspelled one before anything runs. A worked example is in [`deployments/examples/`](../deployments/examples/).

Commands outside the calling process -- `flotilla gc`, `flotilla inspect` -- take `--config <path>` and load the same file. That is how `flotilla gc` reaches the platform a crashed launch was using: nothing is left to read the SDK, but the file it loaded is still on disk. A program holding the values constructs the model directly; nothing distinguishes the two afterwards.

This page names each field as a bracketed path, the shape the TOML file itself takes:
`[opensandbox.network]` is the network table of `[opensandbox]`, and
`[inputs.<name>]` one entry of the inputs mapping. Durations are in seconds. Validation errors show field paths without echoing input values.

The file describes one platform. What a task or a caller decides -- a service's size, the network a phase may reach, how many environments run at once -- is not here; see [Task flow](Task_Flow.md) and the [client API](API.md).

## Fields

### `backend` and `[backends.<name>]`

| Key | Default | Meaning |
|---|---|---|
| `backend` | `"opensandbox"` | Sandbox backend. The built-in `opensandbox` backend reads `[opensandbox]`; `docker` reads `[backends.docker]`; any other name must be a backend registered in the `BACKENDS` table in the `flotilla/config` package |
| `[backends.<name>]` | | The selected backend's settings, validated by that backend. `endpoint` and `credential_env` mean what they mean in `[opensandbox]`, for a backend that has them |

A configuration contains exactly one backend table: `[opensandbox]` for the built-in backend, or `[backends.<name>]` matching `backend`. See [Writing a backend](Writing_a_Backend.md).

### `[backends.docker]`

A local Docker daemon ([Docker backend](backends/docker.md)). It has no `endpoint` and no `credential_env`.

| Key | Default | Meaning |
|---|---|---|
| `socket` | `"/var/run/docker.sock"` | Absolute path of the daemon's unix socket |

`[backends.docker.create]`, `[backends.docker.reap]` and `[backends.docker.exec]` take the keys and defaults of `[opensandbox.create]`, `[opensandbox.reap]` and `[opensandbox.exec]` below. `[storage]` and every `[inputs.<name>]` must be `volumes = "host"` with an absolute `host_path` on the Docker host.

### `[opensandbox]` (required for the built-in backend)

| Key | Default | Meaning |
|---|---|---|
| `endpoint` | required | OpenSandbox server root (`http(s)://...`); the backend appends `/v1` |
| `credential_env` | required | Name of the environment variable holding the API credential. Never put the credential itself here |
| `filesystem_protocol` | `"upstream"` | Lifecycle filesystem mapping: `"upstream"` omits extension fields and rejects tasks needing read-only rootfs, tmpfs or `shm_size`; `"sandbox-system-v1"` enables the internal wire format and those capabilities |
| `extensions` | `{}` | Extra `extensions` sent with every create request |
| `privileged_extensions` | `{}` | Extra `extensions` sent only for privileged services, including services declaring `/dev/fuse`, `/dev/kvm` or `/dev/net/tun`. The device keys `fuse`, `kvm` and `tun` are written per instance and cannot be set in any extensions table |
| `create_fields` | `{}` | Extra top-level create-request fields. Fields managed by Flotilla (`image`, `entrypoint`, `metadata`, `timeout`, `resourceLimits`, `resourceRequests`, `volumes`, `networkPolicy`, `extensions`, `env`, `readOnlyRootFilesystem`, `tmpfsMounts`) are rejected |
| `group_extension` | unset | Extension key used to place all sandboxes of one environment in one scheduling group. Set only if the deployment implements it |
| `max_connections` | `100` | HTTP connections per pool. There are three pools: control plane, internal commands (health probes, connecting services), and user commands. Requests beyond this wait in Flotilla; a command's timeout starts when it is sent, not while it waits |
| `volume_ownership` | `[]` | Instance classes whose create declares `uid`/`gid`/`mode "0755"` on writable volume entries, so the platform creates the mount point owned by the service instead of root: `"ordinary"` for the ordinary runtime, `"privileged"` for the privileged runtime (a privileged service, or one with devices). Requires a platform that accepts the fields for that class; otherwise the create is refused. A class left out sends no fields for its instances, and the trial gives their volumes an owner itself |

The backend paces its own API calls; the runtime adds no limit of its own, and how many environments are open at once is the caller's decision.

`[opensandbox.create]`:

| Key | Default | Meaning |
|---|---|---|
| `rate` | `5.0` | Create requests per second, process-wide |
| `concurrency` | `64` | Concurrent create requests |
| `request_timeout_s` | `60` | One create request. When no response arrives in time (for example, the gateway drops it under load), the sandbox is looked up by its labels and adopted |

`[opensandbox.reap]`:

| Key | Default | Meaning |
|---|---|---|
| `concurrency` | `16` | Concurrent deletions |

`[opensandbox.exec]`:

| Key | Default | Meaning |
|---|---|---|
| `rate` | `500.0` | Command requests per second |
| `concurrency` | `64` | Concurrent commands in task environments. A command waits for a slot within its own `timeout` and fails unsent (`CAPACITY`, retryable) when it passes |

`[opensandbox.network]`:

| Key | Default | Meaning |
|---|---|---|
| `link` | `"cidr"` | How services reach each other: `"cidr"` (policies use sandbox IP ranges) or `"sandbox"` (policies use `sandbox:<id>` targets) |
| `ingress` | `"deployment"` | Use deployment-provided inbound isolation, or opt into `"sandbox"` identity-based ingress rules on platforms supporting that extension. Requires `link = "sandbox"`; never sent by default to upstream OpenSandbox |
| `sandbox_cidrs` | `[]` | Sandbox address ranges, used when `link = "cidr"` |
| `platform_cidrs` | `[]` | Platform infrastructure ranges excluded from an `any` egress policy. A policy cannot ask for `any` under `link = "cidr"` unless these are declared |
| `max_rules` | `4096` | Maximum rules in one network policy |

Filesystem checks run when the explicitly selected backend protocol can express them. An unsupported dialect is `skipped`; behavior that violates the request is `failed`; unavailable tools or an incomplete test are `error`. There is no protocol or runtime fallback. Configuration selects a path but never grants a capability, including `ingress = "sandbox"`.

### `[storage]` (required)

| Key | Default | Meaning |
|---|---|---|
| `volumes` | `"host"` | `"host"`: a host path backed by the same shared storage on every worker. `"pvc"`: an existing volume every worker can mount read-write |
| `host_path` | `""` | Shared root for `volumes = "host"`: an absolute host path or a platform-defined identifier, passed to the platform verbatim |
| `claim_name` | `""` | Volume claim for `volumes = "pvc"` |
| `root_subpath` | `""` | Subdirectory of the host path or claim used as the shared root; every mount, including a storage sandbox's, stays inside it |

`[storage]` is the writable work root: launch and trial directories live there, and `flotilla gc` collects the launches that ended.

### `[inputs.<name>]` (optional)

Same keys as `[storage]`. Each section declares a named read-only root for external read-only payloads such as an Agent runtime, for example an owner's storage shared read-only with this deployment. Names match `[a-z][a-z0-9_-]{0,62}`, at most 63 characters; `work` is reserved for `[storage]`. A caller names the root on each mount it passes (`root` of a `SharedVolume` in a harness's `mounts`); task instances mount files from an input root read-only, and only then. Nothing is written, cleaned or garbage-collected there.

Runtime upload is outside Flotilla.

### `[platform]`

Platform properties a request cannot discover. Everything else a platform either does or refuses, and a refusal at create is a better answer than a stored report; what cannot work that way is a number a request has to be built around, where a wrong value refuses nothing and misbehaves later.

| Key | Default | Meaning |
|---|---|---|
| `list_visibility_s` | `30` | Worst-case delay before a created instance appears in listings. GC waits this out, so a value below the truth can collect a live launch. Subject to `list_visibility_s < reaper.gc_window` |
| `max_ttl_s` | unset | Largest TTL the platform grants an instance, if it caps them. A trial's TTL is clamped to it; a value above the truth lets a sandbox expire mid-trial. `storage.sandbox.ttl_s` must not exceed it |
| `max_label_value_len` | `63` | Longest label value the platform stores; longer values are truncated to fit |
| `link_max_members` | `9` | Largest group the platform links; a task with more services is rejected before any create |

### `[reaper]`

| Key | Default | Meaning |
|---|---|---|
| `gc_window` | `180` | Time between GC's two observations: a launch listed without units at both is collected. Must exceed `platform.list_visibility_s` |
| `trial_ttl` | `1800` | Platform TTL of each service sandbox; renewed while the environment is alive. Sandboxes are not renewed during startup, so each is created with at least the open's budget plus `renew_before_s` |
| `renew_before_s` | `600` | Renew a service sandbox when this much TTL remains (capped at `trial_ttl / 2`) |
| `renew_margin_s` | `120` | Safety margin for renewal (capped at half of `renew_before_s`) |

### `[runtime]`

| Key | Default | Meaning |
|---|---|---|
| `run_timeout_s` | `21600` | How long an environment lives from readiness |
| `exec_default_timeout_s` | `300` | Command timeout when none is given |
| `cancel_confirm_timeout_s` | `15` | One budget for confirming that a timed-out or cancelled command stopped |
| `check_timeout_s` | `60` | Timeout for health and ownership checks. Health is each instance's state and its main process's, as the backend reports them; a platform that does not answer within this budget leaves health unconfirmed (`TRANSIENT`, retryable), not a lost environment |
| `close_timeout_s` | `60` | Timeout for releasing one environment and for `client.close()` |
| `exec_output_limit_bytes` | `8388608` | Maximum captured stdout + stderr per command |

`[process].poll_interval` (default `2`) sets how often background process status is polled.

### `[transfer]` (optional)

Client-side transfer settings.

| Key | Default | Meaning |
|---|---|---|
| `scratch_dir` | `"/tmp"` | Scratch directory inside a sandbox for the runtime API's directory transfers (`upload_dir`, `download_dir`), which pack a tar archive: a canonical absolute path that overlaps no reserved mount. A plan's task files are written file by file and do not use it. A read-only-root sandbox ignores it and keeps its scratch in its `/.flotilla` tmpfs, the one writable directory it is sure to have |

### `[storage.sandbox]`

How the work storage is reached for file operations: each one (seeding a trial volume with content, a `flotilla gc` listing or removal) runs in a storage sandbox, an ordinary instance, `0.5` CPU and `6Gi`, that mounts the work root and is deleted as soon as the operation ends. Only `[storage]` has one; an input root is mounted, never written.

| Key | Default | Meaning |
|---|---|---|
| `image` | required for file operations | Storage image by remote digest (`repo@sha256:...`), built with `flotilla.storage_build.build_storage_image`. Without it the work storage still mounts; seeding a volume fails, and `flotilla gc` collects sandboxes only |
| `ttl_s` | `600` | TTL requested for each storage sandbox: the bound on one whose deletion fails, since it is deleted when its caller is done. Must not exceed `platform.max_ttl_s` when that is declared |

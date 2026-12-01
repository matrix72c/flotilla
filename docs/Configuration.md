# Configuration reference

A platform is a TOML file, loaded with `PlatformConfig.from_toml(path)`. Every section below is a table of it, so loading reports a missing or misspelled one before anything runs. A worked example is in [`deployments/examples/`](../deployments/examples/).

Commands outside the calling process -- `flotilla probe`, `gc`, `inspect` -- take `--config <path>` and load the same file. That is how `flotilla gc` reaches the platform a crashed launch was using: nothing is left to read the SDK, but the file it loaded is still on disk. A program holding the values constructs the model directly; nothing distinguishes the two afterwards.

This page names each field as a bracketed path, the shape the TOML file itself takes:
`[opensandbox.network]` is the network table of `[opensandbox]`, and
`[agent_runtime.layers.<name>]` one entry of the layers mapping. Durations are in seconds. A
client-side path must be absolute: a spec outlives the directory it was written in. Validation errors show field paths without echoing input values.

## Fields

### `backend` and `[backends.<name>]`

| Key | Default | Meaning |
|---|---|---|
| `backend` | `"opensandbox"` | Sandbox backend. The built-in `opensandbox` backend reads `[opensandbox]`; any other name must be a backend registered in the `BACKENDS` table in the `flotilla/config` package |
| `[backends.<name>]` | | The selected third-party backend's settings, validated by that backend. Every backend table has `endpoint` and `credential_env` with the same meaning as in `[opensandbox]` |

A configuration contains exactly one backend table: `[opensandbox]` for the built-in backend, or `[backends.<name>]` matching `backend`. See [Writing a backend](Writing_a_Backend.md).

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
| `max_connections` | `100` | HTTP connections per pool. There are three pools: control plane, internal commands (health probes, address and hosts setup), and user commands. Requests beyond this wait in Flotilla; a command's timeout starts when it is sent, not while it waits |
| `volume_ownership` | `[]` | Instance classes whose create declares `uid`/`gid`/`mode "0755"` on writable volume entries, so the platform creates the mount point owned by the service instead of root: `"ordinary"` for the ordinary runtime, `"privileged"` for the privileged runtime (a privileged service, or one with devices). Requires a platform that accepts the fields for that class; otherwise the create is refused. A class left out sends no fields for its instances, and the trial gives their volumes an owner itself |

`[opensandbox.network]`:

| Key | Default | Meaning |
|---|---|---|
| `link` | `"cidr"` | How services reach each other: `"cidr"` (policies use sandbox IP ranges) or `"sandbox"` (policies use `sandbox:<id>` targets) |
| `ingress` | `"deployment"` | Use deployment-provided inbound isolation, or opt into `"sandbox"` identity-based ingress rules on platforms supporting that extension. Requires `link = "sandbox"`; never sent by default to upstream OpenSandbox |
| `sandbox_cidrs` | `[]` | Sandbox address ranges. Required when `link = "cidr"` |
| `platform_cidrs` | `[]` | Platform infrastructure ranges excluded from `external = "any"`. Required for `external = "any"` with `link = "cidr"` |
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

Same keys as `[storage]`. Each section declares a named read-only root for external read-only payloads such as an Agent runtime, for example an owner's storage shared read-only with this deployment. Names match `[a-z][a-z0-9_-]{0,62}`, at most 63 characters; `work` is reserved for `[storage]`. A runtime layer binding selects its root with `input`; other consumers name the root on their mounts. Task instances mount files from an input root read-only when a caller passes layer mounts. Nothing is written, cleaned or garbage-collected there.

Runtime upload is outside Flotilla. Run `flotilla probe` again after changing these sections.

### `[agent_runtime]` (optional)

Typed, layer-agnostic bindings for a consumer's agent runtime. Flotilla validates the shape, layer names and roots, and mounts each layer read-only; **which layers must exist is the consumer's contract** — Flotilla does not count layers, interpret their names, or learn anything about the agent. Layer names match `[a-z][a-z0-9_-]{0,62}`, at most 63 characters.

| Key | Meaning |
|---|---|
| `input` | Optional `[inputs.<name>]` holding the layers; omitted means the work root `[storage]` |
| `layers.<name>.local_root` | Optional local directory of the layer, absolute when given; Flotilla only records it |
| `layers.<name>.platform_root` | Layer location on its root, same forms as a release's `platform_root` |

Agent identity, runtime mount paths and timeouts belong to the consumer's recipe, not to this section. Secrets must not be embedded here or in task definitions.

### `[network]`

| Key | Default | Meaning |
|---|---|---|
| `external` | `[]` | Outbound access for services on non-internal networks: `[]` (none), a list of IPs, CIDRs, or host names (`*.example.com` allowed), or the string `"any"`. `link = "sandbox"` does not support `"any"` |

### `[platform]`

Platform properties a request cannot discover. Everything else a platform either does or refuses, and a refusal at create is a better answer than a stored report; what cannot work that way is a number a request has to be built around, where a wrong value refuses nothing and misbehaves later.

| Key | Default | Meaning |
|---|---|---|
| `list_visibility_s` | `30` | Worst-case delay before a created instance appears in listings. GC waits this out, so a value below the truth can collect a live launch. Subject to `list_visibility_s < reaper.gc_window` |
| `max_ttl_s` | unset | Largest TTL the platform grants an instance, if it caps them. A trial's TTL is clamped to it; a value above the truth lets a sandbox expire mid-trial. `storage_sandbox.ttl_s` must not exceed it |
| `max_label_value_len` | `63` | Longest label value the platform stores; longer values are truncated to fit |
| `link_max_members` | `9` | Largest group the platform links; a task with more services is rejected before any create |
| `implicit_egress` | `[]` | Destinations a sandbox reaches regardless of policy, as `host:port/proto` (for example `10.96.0.10:53/udp,tcp`). An entry outside `cluster_dns` on port 53 forbids offline tasks |
| `cluster_dns` | `[]` | Exact resolver IPs behind the port-53 entries of `implicit_egress`. Only concrete unicast addresses; a CIDR or a name is rejected |

### `[security]`

| Key | Default | Meaning |
|---|---|---|
| `accept_insecure` | `[]` | Isolation properties you accept running without: any of `"inbound_isolation"`, `"exec_auth"`, `"no_auto_mount"`. `flotilla probe` exits nonzero on a gap not named here; it reports a waiver that matches no gap as unused. Confirmed cleanup is not waivable |

### `[reaper]`

| Key | Default | Meaning |
|---|---|---|
| `gc_window` | `180` | Time between GC's two observations: a launch listed without units at both is collected. Must exceed `platform.list_visibility_s` |
| `trial_ttl` | `1800` | Platform TTL of each service sandbox; renewed while the environment is alive. Sandboxes are not renewed during startup, so each is created with at least the open's startup budget plus `renew_before_s` |
| `renew_before_s` | `600` | Renew a service sandbox when this much TTL remains (capped at `trial_ttl / 2`) |
| `renew_margin_s` | `120` | Safety margin for renewal (capped at half of `renew_before_s`) |

### `[runtime]`

| Key | Default | Meaning |
|---|---|---|
| `startup_timeout_s` | `1800` | Default `OpenOptions.startup_timeout`: from admission until the environment is ready. Queueing is bounded separately |
| `run_timeout_s` | `21600` | Upper bound for `OpenOptions.lifetime` |
| `exec_default_timeout_s` | `300` | Command timeout when none is given |
| `cancel_confirm_timeout_s` | `15` | One budget for confirming that a timed-out or cancelled command stopped |
| `check_timeout_s` | `60` | Timeout for health and ownership checks. A health check that passes with its probes unsent, or with probes taken in but unanswered while every unit's exec daemon still answers a ping, reports unconfirmed health (`TRANSIENT`, retryable), not a lost environment |
| `exec_output_limit_bytes` | `8388608` | Maximum captured stdout + stderr per command |

### `[limits]`

Set these from measured platform quotas.

| Key | Default | Meaning |
|---|---|---|
| `trial_concurrency` | `512` | Maximum concurrent environments per client |
| `instance_budget` | `4096` | Maximum sandboxes per client, including startup replacement reservations |
| `create_rate` | `5.0` | Sandbox create requests per second |
| `create_concurrency` | `64` | Concurrent create requests |
| `reap_concurrency` | `16` | Concurrent deletions |
| `exec_rate` | `500.0` | Command requests per second |
| `exec_concurrency` | `64` | Concurrent commands in task environments. A command waits for a slot within its own `timeout` and fails unsent (`CAPACITY`, retryable) when it passes |
| `exec_timeout` | `21600` | Maximum timeout accepted for a single command |
| `admission_timeout` | `3600` | Default `OpenOptions.admission_timeout`: how long an open waits for a `trial_concurrency` / `instance_budget` slot. On expiry it raises `AdmissionTimeout` (a `TimeoutError`) with the current counts; nothing has been created |

### `[timeouts]`

Per-stage startup deadlines. The whole startup, from admission to ready, is also bounded by `OpenOptions.startup_timeout`.

| Key | Default | Stage |
|---|---|---|
| `prepare` | `600` | Giving each trial volume its owner and its content, through a unit's own root or a temporary storage sandbox |
| `create` | `600` | Creating all sandboxes |
| `create_request` | `60` | One create request. When no response arrives in time (for example, the gateway drops it under load), the sandbox is looked up by its labels and adopted. Must be below `create` |
| `pending` | `300` | One sandbox staying pending. It is deleted and created again once; if the replacement also stays pending, the open fails. An explicit numeric value must be below `create`; the default is off when `create` is not above it. Set to `None` to disable pending replacement |
| `address` | `30` | Resolving sandbox addresses |
| `wire` | `60` | Applying peer network links |
| `hosts` | `30` | Writing `/etc/hosts` entries |
| `upload` | `300` | Uploading a unit's declared task files into its sandbox |
| `start_max` | `1800` | Upper bound for starting services and waiting for health gates |
| `close` | `60` | Default timeout for `fleet.drain()` and `fleet.close()` |

`[process].poll_interval` (default `2`) sets how often background process status is polled.

### `[transfer]` (optional)

Client-side transfer settings.

| Key | Default | Meaning |
|---|---|---|
| `scratch_dir` | `"/tmp"` | Scratch directory inside a sandbox for the runtime API's directory transfers (`upload_dir`, `download_dir`), which pack a tar archive: a canonical absolute path that overlaps no reserved mount. A plan's task files are written file by file and do not use it. A read-only-root sandbox ignores it and keeps its scratch in its `/.flotilla` tmpfs, the one writable directory it is sure to have |

### `[resources]`

```python
resources=ResourceDefaults(
    default=Resource(cpu="1", memory="2Gi"),            # every service without an explicit setting
    services={"main": Resource(cpu="2", memory="4Gi")},  # by service name, for every task
    tasks={                                              # one service of one task
        "my-task": TaskResources(services={"db": Resource(cpu="4", memory="8Gi")}),
    },
)
```

Precedence, lowest first: `[resources.default]`, resources declared in the Compose file, `[resources.services.*]`, `[resources.tasks.*]`, and finally `OpenOptions.resources` at runtime.

### `[storage_sandbox]`

The image and TTL of the temporary storage sandboxes: ordinary instances, `0.5` CPU and `512Mi` each, that mount a directory of shared storage for the moments a process has to act on it directly. A trial creates one to arrange a volume no unit's root can; `flotilla probe` and `flotilla gc` take one whenever they read or change the work root. Each is deleted as soon as its caller is done with it.

| Key | Default | Meaning |
|---|---|---|
| `image` | required | Storage image by remote digest (`repo@sha256:...`), built with `flotilla.storage_build.build_storage_image`. Required by every command that reaches the platform: opening environments, `flotilla probe` and `flotilla gc` |
| `ttl_s` | `600` | TTL requested for each storage sandbox: the bound on one whose deletion fails, since it is deleted when its caller is done. Must not exceed `platform.max_ttl_s` when that is declared |

### `runtime_params` and `[agent_overlay]`

| Key | Meaning |
|---|---|
| `runtime_params` | Deployment-wide interpolation values for task Compose files, applied when a task is prepared or inspected; a per-call value for the same name wins |
| `agent_overlay.env` | Environment variables added to the agent service. `${VAR}` refers to the service's original value, e.g. `PATH = "/opt/tools/bin:${PATH}"` |
| `agent_overlay.services` | Services that receive the overlay instead of only the main service |

### `[probe]`

All probe inputs are fields of the spec. Images must be pinned `repo@sha256:<64 lowercase hex>` references; empty optional images skip the corresponding phase.

| Key | Default | Meaning |
|---|---|---|
| `image` | `""` | Required ordinary probe image |
| `privileged_image` | `""` | Image for the configured privileged create path. Enables the privileged phase, which measures the same storage, egress, inbound and exec-channel restrictions again inside the privileged runtime |
| `total_timeout_s` | `3600` | Total check budget; cleanup has its own budget |
| `cleanup_timeout_s` | `180` | Bounded reconciliation and deletion confirmation |
| `external_targets` | `[]` | Explicit `{host, port, protocol, service}` controls: `service = "echo"` (default, TCP/UDP), `"https"` (TCP), or `"ntp"` (UDP); `protocol` defaults to `"tcp"`; never inferred from workload egress |
| `dns_name` | `""` | DNS query name for explicit TCP/UDP resolver checks |

For external isolation, provide TCP and UDP service controls (for example HTTPS and NTP, without operating echo servers) and a DNS query name. HTTPS/NTP resolve once under an allowing policy and use the same pinned IP for allow, deny and allow again; HTTPS retains certificate hostname verification and SNI. Missing positives, invalid responses, certificate errors and restore failures never prove isolation. The `platform.cluster_dns` resolvers are allowed on TCP/UDP 53; that is not complete network disconnection. See the [deployment guide](Deployment.md#isolation-measurement). Probe targets do not extend `[network].external` for tasks.

The probe image needs the configured execd interface, shell and file utilities, and Python 3's standard socket/TLS libraries with a CA trust store for HTTPS.

## Isolation evidence

`flotilla probe` prints one line per isolation property with what was observed, and exits nonzero if any of them did not hold without being named in `security.accept_insecure`, or if cleanup was not confirmed. It writes no file: the observations exist only for the length of the run, and a client in another process cannot re-derive them, so running the probe and reading its exit status is the gate. See the [deployment guide](Deployment.md#isolation-measurement).

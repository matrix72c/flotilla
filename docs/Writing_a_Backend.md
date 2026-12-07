# Writing a backend

A backend connects Flotilla to one sandbox platform. Everything above it is platform-independent: Compose parsing, task resolution, storage sandboxes, file publication, network-policy planning, health gates, renewal, cleanup, and GC all go through the `Platform` protocol, the union of four boundary protocols under [`flotilla/platform/`](../src/flotilla/platform/): `Lifecycle` ([`lifecycle.py`](../src/flotilla/platform/lifecycle.py)), `Execution` ([`execution.py`](../src/flotilla/platform/execution.py)), `Files` ([`files.py`](../src/flotilla/platform/files.py)) and `Network` ([`network.py`](../src/flotilla/platform/network.py)), composed in [`base.py`](../src/flotilla/platform/base.py). The built-in backend is OpenSandbox ([`flotilla/platform/opensandbox/`](../src/flotilla/platform/opensandbox/)), split along the same four boundaries; the Docker backend ([`flotilla/platform/docker/`](../src/flotilla/platform/docker/)) is a second, smaller example. Both are registered in the `BACKENDS` table in the `flotilla/config` package; adding a key to that table is the whole registration mechanism.

Read [Architecture](Architecture.md) first for the terminology (launch, trial, storage sandbox).

## What the platform must offer

Before writing code, check that the platform can do the following. Flotilla does not emulate any of them.

| Need | Used for |
|---|---|
| Create, get, list-by-label, delete, and renew (extend the expiry of) single-container instances | Ownership, reconciliation after lost create responses, GC |
| Run a command with an explicit argv, uid/gid, cwd, and a complete environment; stream or return its output and exit code | All execution, health checks, file operations in units and storage sandboxes |
| Run a command in the background, query its status, and stop that exact command | Background processes, confirmed timeouts and cancellation |
| Create a directory and read and write a file with numeric owner and mode, without running a command | Task files (one request per directory and per file), file transfer |
| Mount subdirectories of one shared storage root, read-only or read-write | Trial volumes, read-only input roots, the work root a storage sandbox mounts |
| A per-instance egress policy: none, an allowlist, or any, changeable while the instance runs | Network isolation, per-phase network policy |
| A way for instances of one environment to reach each other by name | Multi-service tasks (optional: single-service tasks work without it) |

A backend that needs the instance to retain Linux capabilities for non-root file ownership must
list them in `Capabilities.file_owner_needs`. An empty set means ownership does not depend on the
instance retaining capabilities. OpenSandbox declares `SETUID` and `SETGID`: execd writes as the
requested uid:gid, not as a platform-side copier that assigns ownership afterwards. Docker declares `CHOWN`,
`DAC_OVERRIDE` and `FOWNER`: its writes need none, but the root commands of its file root (`stat`, `remove`,
fetching a tree, making a volume writable) act on files of other identities. The target
identity still needs permission to write in the destination directory. Admission rejects a non-root
upload when the security options drop a required capability; it does not add capabilities back.

## Layout

`Platform` is the union of four boundaries, one protocol each under `flotilla/platform/`:

| Protocol | File | Calls |
|---|---|---|
| `Lifecycle` | `lifecycle.py` | `create`, `start`, `state`, `logs`, `stop`, `forget_creates`, `get`, `aclose`, `delete`, `list`, `renew` |
| `Execution` | `execution.py` | `exec`, `spawn`, `status`, `output`, `stop_process` |
| `Files` | `files.py` | `files` (the instance's `FileRoot`), and `make_dir`, `write_file`, `read_file` |
| `Network` | `network.py` | `connect`, `set_egress` |

[`base.py`](../src/flotilla/platform/base.py) composes them into `Platform` (the four plus `caps`), holds `Capabilities`, and re-exports them, the `Clock` protocol (`clock.py`) and the value objects and error categories from `flotilla.models`, so a backend imports everything from that one module. Each boundary is `@runtime_checkable`: `isinstance` checks that an object has the boundary's calls, never their signatures.

A backend is one module under `flotilla/platform/` plus its settings and registration:

```text
src/flotilla/platform/mycloud/
  backend.py      # settings model + backend class, added to BACKENDS
  ...             # Platform implementation
```

The built-in OpenSandbox backend splits its implementation along the same four boundaries:

```text
src/flotilla/platform/opensandbox/
  backend.py      # settings model + backend class, added to BACKENDS
  base.py         # constants and `_State`: the attributes and cross-boundary helpers the parts share
  lifecycle.py    # `Lifecycle` and `SandboxApi`, the control-plane HTTP client
  execution.py    # `Execution`
  files.py        # `Files`
  network.py      # `Network` and policy compilation
  platform.py     # `OpenSandboxPlatform`: the four parts over one state, and `build`
  ...             # execd, HTTP, storage and filesystem plumbing
```

Register the class in the in-tree table in the `flotilla/config` package. The key is the value users put in `backend = "..."` and must match `[a-z][a-z0-9_-]*`:

```python
BACKENDS: dict[str, Backend[Any]] = {
    BUILTIN: OpenSandboxBackend(),
    "mycloud": MyCloudBackend(),
}
```

## Configuration

A deployment selects the backend by name and gives it a table under `backends`:

```python
backend="mycloud",
backends={
    "mycloud": {
        "endpoint": "https://api.mycloud.example",
        "credential_env": "MYCLOUD_TOKEN",
        "region": "cn-sh",
    }
},
storage=Storage(volumes="host", host_path="/mnt/shared/flotilla"),
# reaper, network, limits, ... are the same for every backend.
```

The table is validated by your settings model, which subclasses `BackendSettings`. The base class rejects unknown keys and provides two optional fields; a backend that needs them declares them again without a default (`endpoint: str`, `credential_env: str`), as OpenSandbox does, and one that needs neither leaves them unset, as Docker does (it narrows both to `None`, so its table refuses them):

| Field | Meaning |
|---|---|
| `endpoint` | `http(s)` URL identifying the deployment |
| `credential_env` | Name of the environment variable holding the credential. Flotilla reads it and passes the value to `build`; unset, `build` gets the empty string |

```python
from flotilla.backends import BackendSettings


class MyCloudSettings(BackendSettings):
    endpoint: str
    credential_env: str
    region: str
    instance_class: str = "standard"
```

Validation errors are reported with the field path (`backends.mycloud.region: Field required`) and never echo input values. Keep it that way: a pasted credential in the wrong key must not reach logs.

`[storage]` is shared by all backends. `cfg.storage_settings()` (and `cfg.input_settings()` for the named read-only input roots) returns its `volumes` (`"host"` or `"pvc"`), `host_path`, `claim_name`, and `root_subpath`. Map them to whatever your platform calls a shared mount. If your platform has a different storage model, add your own keys to the settings model and document how they relate to `[storage]`.

## The backend class

A backend satisfies the `Backend` protocol in [`flotilla/backends.py`](../src/flotilla/backends.py); there is no base class to inherit:

```python
from typing import TYPE_CHECKING

from flotilla.backends import DEFAULT_PACING, Pacing
from flotilla.config import PlatformConfig
from flotilla.platform.base import Capabilities, Clock, Platform
from flotilla.registry import ImageConfigs

from flotilla.platform.mycloud.platform import MyCloudPlatform

if TYPE_CHECKING:
    from flotilla.compose.plan_task import ImageConfigSource


class MyCloudBackend:
    settings_model = MyCloudSettings

    def check(self, settings: MyCloudSettings, cfg: PlatformConfig) -> list[str]:
        if cfg.storage.volumes != "pvc":
            return ["mycloud mounts shared storage only from a pvc claim"]
        return []

    def image_configs(self, settings: MyCloudSettings, cfg: PlatformConfig) -> ImageConfigSource:
        # MyCloud images live in a registry, so the built-in reader serves; a backend with its
        # own image store returns its own reader instead.
        return ImageConfigs(credentials=cfg.registry.credentials(), store=cfg.registry.config_cache)

    def pacing(self, settings: MyCloudSettings) -> Pacing:
        return DEFAULT_PACING  # or the table this backend defines, e.g. Pacing(create=..., exec=...)

    def build(
        self,
        settings: MyCloudSettings,
        cfg: PlatformConfig,
        *,
        clock: Clock,
        credential: str,
        caps: Capabilities,
        pacing: Pacing,
    ) -> Platform:
        return MyCloudPlatform(
            endpoint=settings.endpoint,
            token=credential,
            region=settings.region,
            storage=cfg.storage_settings(),
            caps=caps,
            clock=clock,
            pacing=pacing,
        )
```

| Hook | Purpose |
|---|---|
| `build` | Return a new `Platform`. The caller owns it and calls `aclose()`. The `pacing` it receives is this backend's own table: apply the create, reap and exec rate and concurrency there, in the request paths themselves |
| `check` | Cross-field checks between your table and the rest of the config, run at load time. Return messages; Flotilla raises them together |
| `capabilities` | Narrow the capabilities for what this configuration cannot provide; return them unchanged when nothing applies. OpenSandbox uses it to turn off read-only rootfs, tmpfs and `shm_size` unless `filesystem_protocol = "sandbox-system-v1"` is selected |
| `pacing` | Return the rate and concurrency this settings table gives creates, deletions and commands. The runtime and the core add no limits of their own |
| `image_configs` | Return where compose reads each image's `Entrypoint`, `Cmd`, `WorkingDir` and `User` from: the built-in backend returns `flotilla.registry.ImageConfigs`, configured by `[registry]`; a backend with its own image store returns its own reader. Called once per planning client, runtime client and CLI command, each of which calls the reader's `close()` when done; a reader of your own implements `close()` too |

`build` is called once per runtime client and once per `flotilla gc`. The same factory serves both, so a setting cannot apply to the runtime and silently not apply to the command.

## The four protocols

The core calls only these methods. Each docstring in the protocol files (`lifecycle.py`, `execution.py`, `files.py`, `network.py`) is the authoritative contract; the points below are the ones implementations most often get wrong.

**Error classification.** Raise `FlotillaError(message, category=..., retryable=...)` for every platform failure, without a stage: a backend does not know which stage of a trial the call belongs to, and the core attributes the failure where it makes the call. Raise the error as it is; do not wrap it in another class, since the core sets the stage on the error itself and callers rely on subclasses such as `ExecOutcomeUnknown`. The category drives core decisions:

| Category | Meaning |
|---|---|
| `TRANSIENT` | The platform may or may not have acted (5xx, dropped connection, timeout). For `create`, only this category triggers reconciliation by labels |
| `RATE_LIMITED`, `CAPACITY` | Rejected before acting; may be retried later |
| `IMAGE` | The image cannot be pulled or run |
| `INVALID`, `NOT_FOUND` | Definite rejection |

The enum also has `LOST` and `SERVICE`, decided by the core itself and never raised by a backend: an infrastructure failure after the environment reached readiness, and a task's own service failing to start, failing its health check, or exiting nonzero when successful completion is required.

Never include raw response bodies, credentials, environment values, or command output in messages.

**Lifecycle.**

- `create(spec)` is not idempotent and is never retried by the core. Apply `spec.labels` as platform labels or metadata; `list(labels)` must find the instance by them, because a lost create response is recovered that way. Use `spec.timeout_seconds` as the instance expiry. `spec.group`, when set, asks for co-placement of one environment's instances; ignore it if the platform does not need it.
- `InstanceHandle` holds only the instance ID. Anything else you need (an exec address, a node name) must be derivable from the ID, because the core rebuilds handles from `list` results.
- `get` and `list` return `InstanceState` with a normalized `InstanceStatus`: `PENDING` (cannot run commands yet), `RUNNING` (can), `TERMINAL` (never returns to running), `UNKNOWN` (anything you cannot map; treated as unhealthy). Put the native state string in `reason`. `internal_address` is the address the platform reports with the state, `None` when it reports none; the core does not read it.
- An instance is a service's container, with Docker's lifecycle: `create` makes it exist with its filesystem usable and its main process not yet running; `start` starts `spec.main` (argv, identity, cwd, env, `stop_signal`, `stop_grace_s`); `state` reports the main process as `created`, `running`, `exited` with its code, or `gone` when its record is lost (the backend says so, the core does not infer it); `logs` is the tail of its combined output; `stop` sends `stop_signal`, kills after `stop_grace_s` and returns once the process is confirmed stopped. `spec.main` is None for a service without a command: `start` is then a no-op and `state` is `running` while the instance runs. `spec.entrypoint` is set only for an instance the core runs no service in (a storage sandbox). The main process's env must not reach a platform query API that echoes creation parameters. How the main process runs (the container's own process, or a background command in a sandbox) is the backend's; the OpenSandbox backend creates the sandbox with its own placeholder entrypoint and starts the main process through execd.
- `Capabilities.restart` says the backend restarts a main process by its Compose `restart` policy; without it the core voids a run whose main process exits the way Docker would restart. `Capabilities.stop_signal` says `stop` sends the signal the spec names; without it the backend stops the process its own way within the grace period.
- `delete` of a missing instance succeeds. A rejected delete must raise; the core only considers an instance gone after its deletion is confirmed.
- `list` pages internally and returns every match. The deployment declares the platform's worst-case delay before a new instance appears in listings as `[platform].list_visibility_s`; GC safety depends on it.

**Execution.**

- `exec` runs exactly `proc.argv` (no shell) as `proc.uid:proc.gid` in `proc.cwd` with exactly `proc.env`. Do not merge in the platform agent's environment. If the platform cannot express identity or a clean environment natively, wrap the command; OpenSandbox runs it through the BusyBox it writes to `/.flotilla/bin/busybox` before an instance's first command.
- `proc.timeout_s` also bounds the wait before the command is sent: when it passes unsent, raise a retryable `CAPACITY` error and leave `attempt.sent` unset. Once the command is sent, it starts again as the command's deadline. When it passes then, stop the process and confirm it stopped before returning `ExecResult(timed_out=True)`. If you cannot confirm, raise `ExecOutcomeUnknown`. Never retry a command that may have been sent.
- Record progress in `attempt` when given: set `attempt.sent = True` once the request may have reached the platform, and `attempt.command_id` once the platform assigns an ID. Cancellation uses these to decide whether it must stop the command and confirm.
- An explicit "busy, not accepted" rejection from the exec channel is `CommandBusy`. Use it only when the platform guarantees the command did not start.
- `proc.stdin`, `proc.stdout` and `proc.stderr`, when set, are absolute paths in the instance the process's standard streams come from and go to, opened as `proc.uid:proc.gid` the way a shell's `<`, `>` and `2>` open them: a missing `stdin` ends the process with a nonzero exit before it runs, and an output file is created or truncated. OpenSandbox applies them in the outermost BusyBox shell of its wrapper.
- `spawn` returns a process ID that `status`, `output` and `stop_process` accept; they are for processes other than the main one (an Actor's agent, a task script's). `status` returns `found=False` when the platform has no record, which the core treats as lost.
- `output(handle, pid, nbytes)` returns the last `nbytes` of a background process's combined output. Diagnostics only: a failed read must surface as a normal `FlotillaError` (the core treats it as no output and never masks the original error with it).
- `stop_process(handle, pid, timeout)` stops the process and everything it started and returns once it has exited; when that cannot be confirmed within `timeout`, raise `ExecOutcomeUnknown`, and the core gives the environment up. The toolkit's `confirm_stopped` does this for a platform that can only signal a command and read its status.
- Readiness is the backend's: a running instance takes commands. When the platform reports an instance running before it takes requests, hold back its first request inside the backend (OpenSandbox waits for execd's `GET /ready`). A timed-out command must mean the command did not finish in its budget, never that the channel was briefly unreachable. The core runs no probe of its own.

**Files.** `files(handle)` returns the instance's filesystem as a `FileRoot` ([`fileroot.py`](../src/flotilla/platform/fileroot.py)) rooted at `/`, and it is the only file interface the core, the runtime, the flow and the grading SDK use: `stat` (kind, permission bits, owner, size; None when the path does not exist), `read`, `write`, `mkdir`, `put_tree`, `get_tree`, `remove`, `list`. A backend guarantees:

1. Docker-cp semantics: the result is owned by the `uid:gid` the caller gives, whoever the instance process runs as and whatever capabilities it dropped. A backend that can only write by acting as the owner declares the Linux capabilities the instance must keep for that in `Capabilities.file_owner_needs` (OpenSandbox: `SETUID`, `SETGID`); admission refuses a plan whose non-root uploads would need a dropped one. Keeping them does not make a parent directory the owner cannot write writable.
2. No dependence on the image's tools, and availability once the instance runs.
3. "Missing" is an answer (`stat` returns None); a channel that cannot answer raises.
4. Trees: `put_tree` takes regular files and directories and keeps their permission bits; `get_tree` follows Harbor's rules (`unpack_dir`): links inside the tree are kept, links leaving it and special files are skipped one by one and returned, `exclude` globs are relative to the tree.
5. The largest file or archive one operation carries is `Capabilities.max_transfer_bytes` (None: no limit); the core does not assume one.

`make_dir`, `write_file` and `read_file` are the plain file interface below it: a directory with any missing parents, a file whose parent exists, both with numeric `uid`, `gid` and `mode`, and raw bytes back. None of them may run a command. An "exec + files" platform builds its `FileRoot` on them and on BusyBox commands with [`flotilla/platform/toolkit/`](../src/flotilla/platform/toolkit/) (`InstanceRoot`), as OpenSandbox and Docker do; those commands run with the instance's own capabilities and no more, so the ones they need are `Capabilities.file_owner_needs` (Docker: `CHOWN`, `DAC_OVERRIDE`, `FOWNER`); volume preparation still calls them directly until storage is its own layer.

**Storage.** `spec.mounts` is a tuple of `SharedVolume(key, mount_path, read_only, root, writers)`. `key` is a path relative to the storage root (`""` means the root itself, mounted by a storage sandbox). `root` is `"work"` (`[storage]`) or the name of an `[inputs.<name>]` root; input volumes are always read-only. `writers` is every `(uid, gid)` that writes the volume, across all the instances mounting it; read-only mounts have none. When an instance's main process starts, each writer must be able to read and write what the volume holds (content seeded before any instance existed, owned by the one writer or by root) and create entries in it: mount point owner, permissions and user-namespace mapping are yours. A volume's directory may already exist (seeded) or be created by the platform with the first instance that mounts it. Compile each volume against its root's settings and reject unknown names. Mount exactly these and nothing else: anything extra is a `no_auto_mount` security gap.

**Network.**

- `spec.external` is the instance's egress policy toward everything outside its environment: `none`, `allowlist` (hosts and CIDRs), or `any`. Apply it at creation.
- `connect(members, topology)` is called once per environment, after every instance is created and before any main process starts, with every service as a member. `topology.networks` maps each Compose network to its members and to the names it resolves (service name, aliases, `hostname`, `container_name`, each to the members it names); `topology.extra_hosts` holds each member's Compose `extra_hosts`. When it returns: members sharing a network reach each other on every TCP port (UDP when `Capabilities.link_udp`); each member resolves the names of its own networks to the members they name, and its `extra_hosts` as declared; members sharing no network cannot reach each other; a member on no network has no peer at all. How names resolve (`/etc/hosts`, DNS) is the backend's. A single-service environment needs no address: a backend with no internal address per instance must still run it.
- `set_egress(handle, policy)` replaces one instance's egress, narrower or wider, in effect when it returns, keeping what `connect` set up. The core decides the policy per phase: services only on `internal` networks or with `network_mode: none` always get `none`. How isolated `none` is (whether the cluster resolver stays reachable, for example) is the platform's.

**Other.** `caps` is the `Capabilities` passed to `build`. `forget_creates` drops local bookkeeping for unresolved creates and has no remote effect. `aclose` closes your HTTP clients; the runtime and each CLI command call it when they are done with the platform.

## Capabilities

`Backend.capabilities` describes what the deployment can be asked for. For task resource requests,
`storage_limit`, `gpus` (count), `gpu_types` (type selection) and `tpu` are opt-in; `supported_os`
defaults to Linux. Declare a capability only if `create` can honor it using
`InstanceSpec.requirements`. OpenSandbox uses these defaults. For the isolation and
filesystem capabilities the deployment supplies, narrow them according to the selected protocol.

Each other capability says whether `create` honors one Compose request the spec carries, and all are
opt-in: `privileged`; `devices`, each device on its own; `security`, the set of security options
(`cap_add`, `cap_drop`, `no_new_privileges`, `seccomp`, `group_add`, `ulimits`, `pids_limit`);
`readonly_rootfs`, `native_tmpfs`, `shm_size`; `hostname`, `tty`, `stdin_open`, `memswap_limit`,
`sysctls` (namespaced keys), `dns` (`dns`, `dns_search`, `dns_opt`); `static_ip` and `ipam` for the
topology's networks; `volume_driver` for a trial volume's `driver` and `driver_opts`. `restart`
requires honoring `InstanceSpec.main.restart`, including any retry count. `non_root_image_user` means
the backend works with a non-root image USER, even when the Compose process identity differs.

Requests a backend supports alone but not together are its `combination_errors`: a function from the
unit's `Sandbox` fields to one message per conflict (OpenSandbox: what its privileged runtime cannot
combine). Admission checks all of it, in one place shared with `flotilla inspect`, before any instance
is created.

## Testing

1. **Unit tests without a platform.** Test request mapping and error classification with a mock transport, as the OpenSandbox tests do with `httpx.MockTransport` ([`tests/unit/test_opensandbox_platform.py`](../tests/unit/test_opensandbox_platform.py)). Cover lost create responses, timeouts during exec, unconfirmable interrupts, and rejected deletes.
2. **Configuration.** Load a config with `backend = "<name>"` and check that table errors carry field paths and that `check` problems are reported. [`tests/unit/test_backends.py`](../tests/unit/test_backends.py) shows how to register a backend in a test the same way the real table is built.
3. **Reference behavior.** `flotilla.testing.platform.FakePlatform` is an in-memory `Platform` used by Flotilla's own runtime tests. Compare its behavior to yours when a contract is unclear.
4. **A real deployment.** Open a single-service and a multi-service task with the [library quick start](Quick_Start.md), and confirm that `cleanup_report.clean` is true and that an independent listing of the platform shows no labeled instances afterwards.

The opt-in real-platform contracts in `tests/contract/` construct OpenSandbox clients directly. `tests/docker/` is the Docker backend's opt-in suite against a real daemon: whole tasks through `Flotilla(config).run`, egress, isolation between environments, expiry and file operations, each test checking that nothing it labelled is left; it is a template for a suite of your own.

## Checklist

- [ ] Registered in `BACKENDS`, settings model rejects unknown keys, credential read only through `credential_env`.
- [ ] Every platform failure raised as `FlotillaError` with a deliberate category; create ambiguity reported as `TRANSIENT`.
- [ ] Labels are filterable by `list`, and the deployment's declared `[platform].list_visibility_s` holds.
- [ ] `exec` uses exact argv, identity, cwd, and environment; timeouts are confirmed stopped; `attempt` is updated.
- [ ] `spawn` redirects `stdin`, `stdout` and `stderr` as the process's identity.
- [ ] Only the requested volumes are mounted.
- [ ] Egress policies and links are enforced, checked from inside the sandboxes on the real platform.
- [ ] A real run ends with a clean cleanup report.

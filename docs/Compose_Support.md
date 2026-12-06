# Compose support

Flotilla reads a task's Compose project in-process and maps each service to its own sandbox. It does **not** run Docker Compose containers and promises no full Docker, PID 1, signal-delivery, process-tree, or container-inspection equivalence: it supports a subset of Compose and maintains that subset's agreement with Docker. There is no Compose executable and no Docker daemon, so a host that prepares or inspects a task needs neither.

Supported fields need no finding. Equivalent fields are accepted with no effect or a documented approximation. Some requests depend on backend capabilities: these are kept in the plan and checked before any sandbox is created. Findings use `note` for accepted approximations, `reject` for task errors, and `unimplemented` for missing Flotilla support. Both blocking kinds stop planning; `flow.run` attributes missing support to `flow`, unless the project also has a task error. Run `flotilla inspect` to see the findings for a task.

## Task layout

```text
task/
  task.toml
  environment/
    docker-compose.yaml    # optional; the only Compose file name that is read
    .env                   # optional; interpolation values, with CONTEXT_DIR and caller values
```

- The main (agent) service is always named `main`. A task without a `main` service is rejected.
- Without a Compose file, the task has a single `main` service running `[environment].docker_image`.
- With a Compose file, `main` gets `command: ["sh", "-c", "sleep infinity"]` unless the Compose file overrides it. The task's Compose file is merged on top, as with `docker compose -f base -f task`.
- Service names must match `[A-Za-z0-9][A-Za-z0-9_.-]*`.

### `task.toml`

| Key | Effect |
|---|---|
| `[task].name` | Task name (defaults to the directory name); used for `[resources.tasks.*]` |
| `[environment].docker_image` | Image for `main`; required, since `build` is rejected |
| `[environment].workdir` | `working_dir` of `main` |
| `[environment].cpus` | CPU of `main` |
| `[environment].memory` / `memory_mb` | Memory of `main` (set only one) |
| `[environment].network_mode` | `"public"` or `"no-network"`; the latter opens every service with no external access while preserving their Compose networks |
| `[environment].allow_internet` | `false` selects `no-network`, `true` selects `public`. Explicit `network_mode` takes precedence; otherwise ignored when `allowed_hosts` is present |

`OpenOptions(disable_internet=True)` and Harbor's `no-network` policy also remove external access at open. A caller or deployment default cannot relax it; only a phase policy can: `[agent].network_mode` or `[verifier].network_mode` set to `public` gives the services on non-internal networks the deployment's `[network].external` for that phase (`Environment.set_internet`). [Networking](#networking) describes the policy it sends.

## Reading a project

`flotilla.compose.parse.load_project` does YAML load, interpolation, `env_file` expansion, the ordered merge of several files, and Harbor's synthetic `main` service. The caller supplies an environment directory, ordered Compose files, and explicit interpolation values; the loader defaults to that directory's `docker-compose.yaml`. The ambient process environment is never read, so a task resolves to the same project on any host. `CONTEXT_DIR` is the environment directory; other Harbor variables are supplied explicitly by the caller.

Only three kinds of file are opened: the Compose files named in the arguments, a task-local `.env`, and the literal `env_file` paths a service declares. Each is confined to the environment directory, symlinks resolved. A dynamic `$` path in `env_file` is refused. `include` and `extends` name further files and are rejected by name rather than expanded.

Harbor's explicit `docker_image` supersedes the resulting main image, and its explicit working directory wins. Bind sources are rewritten to normalized task-relative paths, because attempt-owned storage is keyed by bind source and `conf`, `./conf` and `./x/../conf` must name one thing. A path outside the environment directory is refused. YAML anchors and `<<` merge keys are resolved while loading; Compose's `!reset` and `!override` tags stop the load with an `unimplemented` finding.

## Top-level keys

| Key | Status |
|---|---|
| `services` | Supported; must be a non-empty mapping |
| `name`, `version` | Equivalent (ignored) |
| `networks` | Supported with restrictions, see below |
| `volumes` | Named volumes without options only (`data: {}` or `data:`) |
| `secrets`, `configs` | The file form only (`name: {file: path}`), see [Secrets and configs](#secrets-and-configs) |
| `x-*` | Equivalent (recorded only). Anchors are resolved first, so a surviving `x-` key is leftover metadata; Compose strips the service-, network- and volume-level extension fields itself |
| `include`, others | Rejected |

Top-level networks support `internal: true`. `driver` must be `bridge`, `ipam` must be empty or `{driver: default}` (the platform assigns addresses), and only the bridge name, MTU, and `gateway_mode_ipv4/ipv6` driver options are accepted. `external` networks and volumes are rejected because trials never share resources. Unused networks are dropped; a `default` network is created implicitly.

## Why a field is rejected

Every rejection carries one of seven categories, which say what would have to change for the field to become supported. `normalize.py` holds the same category for every key and a test keeps the two in step.

| Category | Meaning | What would change it |
|---|---|---|
| `unimplemented` | Flotilla's own work; nothing outside it is missing | Implementing it here |
| `out-of-scope` | A different job from orchestration; flotilla turns published images into sandboxes | Doing that job elsewhere, before preparation |
| `platform-gap` | The task semantics are real, but the sandbox API has no request surface for them | The platform growing that surface |
| `no-model` | A sandbox is one container in one isolation domain, so the field has no subject | Nothing; the field would stay rejected on any platform |
| `unsafe` | Honoring it would remove the isolation the sandbox exists to provide | Nothing |
| `not-reproducible` | It shares state across trials, which training requires to stay independent | Nothing |
| `docker-internal` | A Docker mechanism with no meaning here; emulating it would invent a semantics | Nothing |

A field marked `mixed` spans categories: some of its values belong in one, some in another. The whole field is rejected and carries the strictest of them, which is coarse but never wrong.

## Service keys

| Key | Status |
|---|---|
| `image` | Supported |
| `build` | Rejected (out-of-scope): building an image is a different job from orchestrating one. Preparation consumes images that are already published, so it needs no builder, push target or registry write access. Publish the image first and name it in `image` or `[environment].docker_image` |
| `command`, `entrypoint` | Supported (string form is split like a shell word list, without a shell). Docker semantics: `entrypoint` drops the image `CMD` |
| `environment` | Supported, including names Docker accepts that are not shell identifiers (`discovery.type`). A key without a value (inherit from host) is rejected: there is no host environment |
| `env_file` | A path or list of paths inside `environment/`, in short or long (`path`, `required`) form. Paths must be literal and stay inside the task. `environment` entries win |
| `working_dir` | Supported as an absolute literal path. Relative paths, a leading `~`, and `$` are rejected: the exec channel would expand or resolve them for its own daemon, not the sandbox |
| `user` | Supported as a numeric `uid[:gid]`. A named user or group is rejected rather than looked up inside the image: a lookup would mean creating a container from it, which would make planning need a Docker daemon. An image with non-root `USER` requires the deployment's `non_root_image_user` capability, independently of the Compose `user` |
| `depends_on` | List or map. Conditions `service_started`, `service_healthy`, `service_completed_successfully`, and `required` are supported; the dependency’s `restart` is equivalent (no Compose update/recreate operation) |
| `healthcheck` | `test`, `interval`, `timeout`, `retries`, `start_period`, `start_interval`, `disable`. A declared healthcheck must give `test`: overriding timings while inheriting the image's test is unimplemented. A service that declares no healthcheck inherits the image's `HEALTHCHECK`; `["NONE"]` or `disable: true` turns it off |
| `volumes` | See [Volumes and bind mounts](#volumes-and-bind-mounts) |
| `secrets`, `configs` | See [Secrets and configs](#secrets-and-configs) |
| `tmpfs`, `type: tmpfs` | Native memory mounts; requires verified `native_tmpfs`. Short syntax supports size/mode/uid/gid; long syntax supports size/mode. No directory emulation |
| `shm_size` | `/dev/shm` capacity; requires the `sandbox-system-v1` filesystem dialect (rejected on upstream OpenSandbox). Counts against the same memory budget as tmpfs. Without it the platform default applies. See [OpenSandbox backend](backends/opensandbox.md#read-only-root-filesystems-tmpfs-and-shared-memory) |
| `networks` | List or map with `aliases`. `gw_priority`/`priority` are equivalent: egress follows the sandbox policy. Static `ipv4_address`/`ipv6_address` are rejected |
| `network_mode` | Only `none`. `host`, `bridge`, `service:*`, and `container:*` are rejected |
| `ports`, `expose` | Equivalent: nothing is published, and services on a shared network reach every port. Port ranges and protocols other than TCP/UDP are rejected; UDP requires the deployment's `link_udp` capability |
| `restart` | Platform-dependent. Any policy other than `no` requires `restart`; OpenSandbox refuses it before creation |
| `read_only` | Service root filesystem protection; `true` requires the `sandbox-system-v1` filesystem protocol. Independent of volume read-only flags |
| `privileged` | Runs the service on the privileged runtime (`opensandbox.privileged_extensions`, e.g. sysbox): root holds all capabilities inside its own user namespace, which is not Docker privileged mode on the host (warning). A platform without a privileged runtime refuses the create. Read-only rootfs, tmpfs and `shm_size` are not available; writable trial volumes are opened as for devices |
| `hostname`, `container_name` | Both are names peers resolve. `hostname` also sets the service hostname and requires the `hostname` capability |
| `extra_hosts` | Literal IPv4/IPv6 addresses only, in mapping or `name:address` list form. They resolve as declared, alongside the service names (on OpenSandbox, in the same `/etc/hosts` block); they are not filtered by network membership and do not go through the platform's address lookup. Reachability is still the egress policy's decision. `host-gateway` is rejected at the value level (`no-model`): a sandbox has no host to reach |
| `links` | `service` or `service:alias`. The alias is published on a network both services are on; when they share none both join `default`. Unlike Docker, the alias is visible to every member of that network, not only the service that declared the link |
| `volumes_from` | `service` or `service:ro`. The donor's declared mounts are added to this service, with `:ro` folded into each one's read-only flag. It does not follow the donor's own `volumes_from`, and a target this service already mounts is a conflict, rejected rather than silently replaced. `container:` is rejected: it names a Docker container outside the project |
| `cpus`, `mem_limit`, `deploy.resources.limits.{cpus,memory}` | Supported; if both forms are given they must agree. Memory units are binary (`g` = GiB) |
| `stop_signal`, `stop_grace_period` | Supported: stopping a service (separate-mode collect) sends the signal and waits out the grace period. A backend without `stop_signal` stops it its own way within the grace period (OpenSandbox: execd's interrupt) |
| `init`, `labels`, `logging`, `pull_policy` | Equivalent (recorded only) |
| `cap_drop`, `cap_add` | Capability names, with or without `CAP_`; `ALL` only in `cap_drop`. Sent per instance as `sandbox-system.io/cap-drop` and `cap-add` and echoed back for verification. Needs the `sandbox-system-v1` protocol: without it admission refuses the task, because ignoring a drop would let an exploit that should fail succeed and grade as solved. On the privileged runtime the only accepted `cap_add` is `NET_ADMIN` with `/dev/net/tun`; there the runtime, not the request, grants it. A drop that removes `SETUID` or `SETGID` leaves identity-routed requests for non-root users unavailable, so admission refuses a task that uploads files as a non-root user |
| `security_opt` | `no-new-privileges` (`:` or `=`, optional `true`/`false`) and `seccomp=unconfined` (warning: syscall filtering off inside the sandbox). Anything else (`apparmor=`, `label=`, seccomp profile files) is rejected. Same protocol requirement and privileged-runtime exclusion as `cap_drop` |
| `group_add` | Numeric gids, at most 32, from 1 to 2147483647. Group names resolve inside the image and are rejected |
| `ulimits` | `nofile` (1..1048576) and `nproc` (1..65536), one value or `soft` equal to `hard`; the platform applies a single value to both. Other limits are rejected |
| `pids_limit` | 1..65536; `0` and `-1` (unlimited) are the same as not declaring one |
| `sysctls` | Rejected (unsafe, mixed): namespaced sysctls (`net.*`, `kernel.shm*`, `fs.mqueue.*`) affect only this sandbox, but the rest reach the host and its neighbours; the whole field is rejected |
| `dns`, `dns_search`, `dns_opt` | Rejected (docker-internal): the sandbox's resolver is the platform's, the API exposes no resolver configuration, and a task-supplied resolver would fight the egress policy |
| `platform`, `domainname` | Equivalent: the digest fixes the image platform (the config reader does not check OS/architecture); the domain name is recorded only |
| `memswap_limit` | Platform-dependent memory-plus-swap limit in bytes, `-1` for unlimited or `0` for unset |
| `pid`, `ipc`, `userns_mode`, `runtime`, `cgroup` | Rejected (no-model): one sandbox runs exactly one container, so `pid`/`ipc` sharing has no peer and the sandbox is already the isolation domain. The runtime and cgroup placement are deployment properties |
| `tty`, `stdin_open` | Platform-dependent, independently: allocate a terminal or keep stdin open. `false` requests neither feature |
| `devices` | Only `/dev/fuse`, `/dev/kvm` and `/dev/net/tun`, at the same path with `rwm` (the default). The service runs on the privileged runtime with the matching platform extension, written per instance so one service can hold a device without every sandbox carrying it; a runtime that cannot host the device refuses the create request carrying its extension. Read-only rootfs, tmpfs and `shm_size` are not available on that runtime. Trial volumes such a service mounts writable are opened to every identity (`chmod -R a+rwX` on everything below the top level except execd's own `opensandbox-execd` directory), because its root, in the runtime's user namespace, does not own storage created outside it. Other devices are rejected (unsafe) |
| `cap_add` | Only `[NET_ADMIN]` together with `/dev/net/tun` (equivalent: root in the privileged runtime holds it in the sandbox network namespace). Other capabilities are rejected (unsafe) |
| `extends`, `profiles`, `scale` | Rejected (unimplemented): each would expand into something the model already has — merged documents, or several sandboxes. The parser never expands `extends`, so it is reported by name rather than acted on |
| Any other key, including `deploy` keys other than resource limits and `x-*` | Rejected |

A service can have dependents requiring health and others requiring successful completion. Both conditions are tracked independently; a service required only for successful completion does not need to pass its healthcheck.

## Volumes and bind mounts

Short syntax `source:target[:ro|rw]` is a bind mount when the source starts with `.`, `/`, or `~`, and a named volume otherwise. Long syntax supports `type` (`volume`, `bind`, `tmpfs`), `source`, `target`, `read_only`, `volume.nocopy` (equivalent), and `bind.create_host_path`. Anonymous volumes are unimplemented, the target must be absolute (and not `/` or under `/.flotilla`), and bind sources must be relative paths inside `environment/`.

A bind group referenced by one service, or read-only by every service, is uploaded into each sandbox that references it and needs no platform storage. Equal bind sources, and a mounted source together with its mounted descendants, share one backing root while each mount keeps its own read-only flag. A group with a writer and several referencing services becomes trial-owned storage, which requires the deployment's `shared_volume` capability. Parent target mounts precede nested target mounts.

- A read-only bind group is uploaded into each sandbox that references it, straight from the task directory on the client: the same bytes everywhere, with no live sharing to preserve.
- One writable reference makes that unit's copy its own, uploaded the same way, so a run cannot write into the task's files.
- A writable group referenced by several services keeps live sharing: it becomes trial-owned shared storage, seeded from the task directory, and mounted into each referencing sandbox.
- Every volume a read-only-root service references becomes trial-owned shared storage, because a read-only root filesystem cannot receive an upload: its own copy would have nowhere to land.
- A source that is a single file is uploaded per sandbox however many references it has — a trial volume is a directory and cannot back one file. A file bind on a read-only-root service is refused: it can neither receive the upload nor mount shared storage.
- An upload target may nest inside a writable volume or tmpfs mount on the same service, the way Docker mounts a bind over a volume: the mount is up when the upload stage runs, and the file lands in the live mount. Nesting under a read-only mount, and a mount below an upload target, are rejected.
- Symlinks and nonregular entries inside bind trees are rejected; a missing bind source is rejected rather than fabricated, since the platform would otherwise mount an empty directory over the target and a task whose files were never committed would grade as unsolvable. Hardlinks spanning independent bind roots are rejected. This is not a complete POSIX snapshot contract (extended attributes and ACL fidelity are not promised).
- `/tmp` must stay writable (framework file transfers and the exec daemon write there), so a read-only mount on it is rejected.
- A named volume always starts empty. Docker copies the image content under the mount target into a fresh volume; flotilla does not, because emulating that means reading every service image and shipping its content with the release. `volume.nocopy: true` is therefore recorded as equivalent — it asks for what already happens. A task that needs content in a volume should bind-mount it from the task directory, where it is visible and versioned.

A read-only-root sandbox gets Flotilla's own tmpfs at `/.flotilla` for BusyBox and transfer scratch, counted against its memory; `/.flotilla` is reserved on every service. See the [OpenSandbox backend](backends/opensandbox.md#read-only-root-filesystems-tmpfs-and-shared-memory) for deployment selection, supported syntax, limits and defaults.

## Secrets and configs

A top-level entry must be the file form: `name: {file: <path inside the task directory>}`. The Swarm-style absolute `target` is accepted. Everything else an entry could mean — `external` (engine-held, shared across trials), `environment`, `content`, driver-backed configs — is rejected, and a service entry must reference a declared name.

Each service-level entry is a read-only bind of one task file: `source` names the top-level entry, `target` is the mounted file's name and defaults to `source`, and the path is `/run/secrets/<target>` for secrets, `/<target>` for configs. Since a source that is a single file is always a per-sandbox upload, every service that references an entry gets its own copy, with no live sharing.

Differences from Docker, which mounts a secret as a root-owned file with mode 0444 by default: the file lands owned by the identity that runs the service and keeps the mode of its source file in the task directory. `uid`, `gid` and `mode` on a service entry are rejected rather than ignored; set the mode on the source file instead. Per-entry ownership cannot be expressed this way.

The upload path a secret takes follows the bind rules above: the target directory must be creatable by the service identity (a non-root service usually cannot create `/run/secrets`; target a writable location instead), a file on a read-only-root service is refused, and a target that duplicates another mount of the same service is a conflict.

## Networking

Services that share a Compose network can reach each other by service name, aliases, `hostname`, and `container_name`. Services on at least one non-`internal` network get the outbound policy from the deployment's `[network].external` while their phase is public; services only on internal networks, or with `network_mode: none`, never get outbound access. `OpenOptions.disable_internet=True` removes outbound access for every service. Multi-service tasks must stay within `[platform].link_max_members`.

An offline policy is compiled to `defaultAction = "deny"` with no rule for the platform's resolver, so whether DNS stays reachable under it is the platform's own behavior, which Flotilla does not measure. This applies to task-level `no-network`, internal networks, Compose `none`, and the runtime option.

Compose `network_mode: none` also excludes the service from peer links, so nothing is linked to it and its own policy admits no peer. It isolates service traffic while preserving platform management access; it does not remove the sandbox's network interface. See [OpenSandbox network configuration](backends/opensandbox.md#storage-and-network).

## Variable interpolation

Interpolation supports `${VAR}`, `${VAR:-default}`, `${VAR-default}`, `${VAR:+alt}`, `${VAR+alt}` and `$$` for a literal dollar, with references allowed inside a default. The host environment is never read: values come from `environment/.env`, from `CONTEXT_DIR` (the absolute environment directory), and from the values the caller supplies for the run — the deployment's `runtime_params` table and the caller's per-run parameters (the more specific wins). Interpolation happens once, at preparation or inspection; there is no deferred substitution at open time.

Three rules are stricter than Compose, each a case where Compose substitutes something the author did not write, so flotilla refuses the task rather than preparing a surprising one:

- A reference that nothing defines and has no default is **rejected**. Compose only warns and substitutes a blank string, which would bake an empty string into (for example) an image reference and fail much later. A reference with a default (`${VAR:-x}`) needs no value.
- A bare `$VAR` is rejected; `${VAR}` is required.
- A `$` in an env file value or variable name is rejected, quoted or not: Compose interpolates those values in turn against the shell environment, earlier keys, earlier files, and the service's own `environment`, so one value can depend on another's.

Each stricter rule is pinned by a test asserting Compose reads what flotilla refuses, so it stays a deliberate choice. `tests/contract/compose_differential.py` is the agreement evidence: with `FLOTILLA_TEST_COMPOSE` (an official Compose executable, driven by `tests/contract/official_compose.py`) and `FLOTILLA_TEST_CORPUS` (roots of task directories) it reads every task both ways and requires the resulting `Project`s to be equal field by field, findings included. Agreement over a corpus is evidence about that corpus; a field form no generator writes is covered by written cases instead.

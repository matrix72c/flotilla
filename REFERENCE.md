# Reference

[English](REFERENCE.md) | [中文](REFERENCE_zh.md)

Look-up material for Flotilla: task and Compose fields, the deployment file, the client and harness API, the command
line, each backend's mechanics, and what a deployment must provide. Design and rationale are in [DESIGN.md](DESIGN.md);
installation and a first run are in [README.md](README.md).

## Task directory

```text
<task>/
  task.toml                       # [environment] image and resources, [verifier] env and timeout
  instruction.md                  # what the agent is asked to do
  environment/
    docker-compose.yaml           # the services, or omitted for a single-service task
    .env                          # optional; interpolation values
    ...                           # bind sources, referenced relative to this directory
  tests/                          # hidden tests, staged only for verification
  solution/                       # optional reference solution, run by the Oracle harness
  trajectory.json                 # optional initial conversation for an Actor
```

- An `image:` may be `repo@sha256:...` or `repo:tag`. A tag is resolved when the task is planned and pinned to that
  digest: every service then runs the image the tag named at that moment, and the plan and the run record carry the
  digest. The plan, not the task, is what is reproducible.
- A task declaring `build:`, or a single-service task with only a `Dockerfile` and no `[environment].docker_image`,
  is refused. Publish the image first and name it.
- Every image's own `USER` must be root unless the backend declares `non_root_image_user` (OpenSandbox requires root:
  its execd is the sandbox entrypoint). Declare the application identity with Compose `user`, numerically as
  `uid[:gid]`.
- Multi-step Harbor tasks are refused: one run is one agent run plus one verification.
- A task may declare several Actors and replace setup, collect and verify with its own scripts without declaring a
  `schema_version`; [DESIGN](DESIGN.md#chapter-2-the-task-protocol) says what that takes.
- Task storage limits, accelerators and the target OS apply to `main` and must be supported by the backend; they do
  not configure training hardware.

A **dataset** is a directory of task directories. It is not a deployment concept: the run names the task directory (or
the dataset root), the client reads task files where they are, and nothing is staged between the directory and the
sandbox. Keep the directory readable by whatever process plans the run; a task being planned and uploaded must not
change while the run reads it. Do not place credentials, checkout paths or image archives in a dataset.

### How task files reach a sandbox

Bind sources under `environment/` — directories or single files — are written by the client into each sandbox that
references them, before that sandbox's services start. Each file is one request on the platform's file interface,
written as that sandbox's application identity with the permission bits it has in the task directory; links and
special files are refused.

- A bind group every reference reads, or exactly one service references, is uploaded per sandbox — the same bytes
  everywhere, owned by that sandbox's application identity. A single-file source always takes this shape. A target
  nested inside a writable volume mount is written into the live mount, as Docker mounts a bind over a volume.
- A bind group with a writer referenced by two or more services keeps live sharing: it becomes trial-owned shared
  storage, copied in from the task directory, and mounted into each referencing sandbox.
- A named volume referenced by one service is an empty directory inside that sandbox; referenced by several, it is
  trial-owned shared storage.

Only the last two shapes touch platform storage, under `launches/<launch>/<trial>/`. Seeded content is written before
any of the trial's sandboxes is created, as the volume's one writer or as root; an empty volume's directory is created
by the platform with the first sandbox that mounts it. Every identity that writes the volume can write it once its
service starts. The directory stays under the launch directory after the client closes; `flotilla gc` removes it.

## Compose support

Flotilla reads a task's Compose project in-process and maps each service to its own sandbox. It does **not** run
Docker Compose containers and promises no full Docker, PID 1, signal-delivery, process-tree or container-inspection
equivalence: it supports a subset of Compose and maintains that subset's agreement with Docker. There is no Compose
executable and no Docker daemon, so a host that prepares or statically validates a task needs neither.

Supported fields need no finding. Equivalent fields are accepted with no effect or a documented approximation. Some
requests depend on backend capabilities: these are kept in the plan and checked before any sandbox is created.
Findings use `note` for accepted approximations, `reject` for task errors, and `unimplemented` for missing Flotilla
support. Both blocking kinds stop planning; a run attributes missing support to `flow`, unless the project also has a
task error. Run `flotilla validate` to see the findings for a task.

### Task layout

```text
task/
  task.toml
  environment/
    docker-compose.yaml    # optional; the only Compose file name that is read
    .env                   # optional; interpolation values, with CONTEXT_DIR and caller values
```

- The main (agent) service is always named `main`. A task without a `main` service is rejected.
- Without a Compose file, the task has a single `main` service running `[environment].docker_image`.
- With a Compose file, `main` gets `command: ["sh", "-c", "sleep infinity"]` unless the Compose file overrides it. The
  task's Compose file is merged on top, as with `docker compose -f base -f task`.
- Service names must match `[A-Za-z0-9][A-Za-z0-9_.-]*`.

### `task.toml`

| Key | Effect |
|---|---|
| `[task].name` | Task name (defaults to the directory name) |
| `[environment].docker_image` | Image for `main`; required, since `build` is rejected |
| `[environment].workdir` | `working_dir` of `main` |
| `[environment].cpus` | CPU of `main` |
| `[environment].memory` / `memory_mb` | Memory of `main` (set only one) |
| `[environment].network_mode` | `"public"`, `"allowlist"` or `"no-network"`; `no-network` requests no external access while preserving Compose networks. The caller can still add `RunConfig.added_hosts` |
| `[environment].allowed_hosts` | With `network_mode = "allowlist"`: the hosts, wildcards (`*.example.com`) and CIDRs a service may reach |
| `[environment].allow_internet` | `false` selects `no-network`, `true` selects `public`. Explicit `network_mode` takes precedence; otherwise ignored when `allowed_hosts` is present |

`[environment]` is the policy a group opens with. A phase that needs another one declares it in `[agent].network_mode`
or `[verifier].network_mode` (with `allowed_hosts` for an allowlist), and the run gives the services on non-internal
networks that phase's policy when the phase begins. A service the task keeps off the external network stays off.

### Reading a project

`flotilla.compose.parse.load_project` does YAML load, interpolation, `env_file` expansion, the ordered merge of
several files, and Harbor's synthetic `main` service. The caller supplies an environment directory, ordered Compose
files, and explicit interpolation values; the loader defaults to that directory's `docker-compose.yaml`. The ambient
process environment is never read, so a task resolves to the same project on any host. `CONTEXT_DIR` is the
environment directory; other Harbor variables are supplied explicitly by the caller.

Only three kinds of file are opened: the Compose files named in the arguments, a task-local `.env`, and the literal
`env_file` paths a service declares. Each is confined to the environment directory, symlinks resolved. A dynamic `$`
path in `env_file` is refused. `include` and `extends` name further files and are rejected by name rather than
expanded.

Harbor's explicit `docker_image` supersedes the resulting main image, and its explicit working directory wins. Bind
sources are rewritten to normalized task-relative paths, because attempt-owned storage is keyed by bind source and
`conf`, `./conf` and `./x/../conf` must name one thing. A path outside the environment directory is refused. YAML
anchors and `<<` merge keys are resolved while loading; Compose's `!reset` and `!override` tags stop the load with an
`unimplemented` finding.

### Top-level keys

| Key | Status |
|---|---|
| `services` | Supported; must be a non-empty mapping |
| `name`, `version` | Equivalent (ignored) |
| `networks` | Supported with restrictions, see below |
| `volumes` | Named volumes without options only (`data: {}` or `data:`) |
| `secrets`, `configs` | The file form only (`name: {file: path}`), see [Secrets and configs](#secrets-and-configs) |
| `x-*` | Equivalent (recorded only). Anchors are resolved first, so a surviving `x-` key is leftover metadata; Compose strips the service-, network- and volume-level extension fields itself |
| `include`, others | Rejected |

Top-level networks support `internal: true`. `driver` must be `bridge`. An `ipam` other than empty or
`{driver: default}` is platform-dependent (capability `ipam`; OpenSandbox assigns addresses itself and refuses it), and
only the bridge name, MTU, and `gateway_mode_ipv4/ipv6` driver options are accepted. `external` networks and volumes
are rejected because trials never share resources. Unused networks are dropped; a `default` network is created
implicitly.

### Why a field is rejected

A field Flotilla does not support carries one of four categories. A field whose meaning a backend could honor is
never here: it is platform-dependent, kept in the plan, and checked before any sandbox is created.

| Category | Meaning | What would change it |
|---|---|---|
| `unimplemented` | Flotilla's own work, not done yet | Implementing it here |
| `out-of-scope` | A different job from orchestration; flotilla turns published images into sandboxes | Doing that job elsewhere, before preparation |
| `isolation` | Honoring it would break the isolation each sandbox has from the others and from the host | Nothing |
| `cross-run` | It shares state across runs, which every run keeps to itself | Nothing |

### Service keys

| Key | Status |
|---|---|
| `image` | Supported |
| `build` | Rejected (out-of-scope): building an image is a different job from orchestrating one |
| `command`, `entrypoint` | Supported (string form is split like a shell word list, without a shell). Docker semantics: `entrypoint` drops the image `CMD` |
| `environment` | Supported, including names Docker accepts that are not shell identifiers (`discovery.type`). A key without a value (inherit from host) is rejected: there is no host environment |
| `env_file` | A path or list of paths inside `environment/`, in short or long (`path`, `required`) form. Paths must be literal and stay inside the task. `environment` entries win |
| `working_dir` | Supported as an absolute literal path. Relative paths, a leading `~`, and `$` are rejected: the exec channel would expand or resolve them for its own daemon, not the sandbox |
| `user` | Supported as a numeric `uid[:gid]`. A named user or group is rejected rather than looked up inside the image: a lookup would mean creating a container from it, which would make planning need a Docker daemon. An image with non-root `USER` requires the deployment's `non_root_image_user` capability, independently of the Compose `user` |
| `depends_on` | List or map. Conditions `service_started`, `service_healthy`, `service_completed_successfully`, and `required` are supported; the dependency's `restart` is equivalent |
| `healthcheck` | `test`, `interval`, `timeout`, `retries`, `start_period`, `start_interval`, `disable`. A declared healthcheck must give `test`: overriding timings while inheriting the image's test is unimplemented. A service that declares no healthcheck inherits the image's `HEALTHCHECK`; `["NONE"]` or `disable: true` turns it off |
| `volumes` | See [Volumes and bind mounts](#volumes-and-bind-mounts) |
| `secrets`, `configs` | See [Secrets and configs](#secrets-and-configs) |
| `tmpfs`, `type: tmpfs` | Native memory mounts; requires verified `native_tmpfs`. Short syntax supports size/mode/uid/gid and accepts `rw` as the default; long syntax supports size/mode. No directory emulation |
| `shm_size` | `/dev/shm` capacity; requires the `sandbox-system-v1` filesystem dialect (rejected on upstream OpenSandbox). Counts against the same memory budget as tmpfs. Without it the platform default applies. See [OpenSandbox](#opensandbox) |
| `networks` | List or map with `aliases`. `gw_priority`/`priority` are equivalent. Static `ipv4_address`/`ipv6_address` are platform-dependent (capability `static_ip`; OpenSandbox refuses them) |
| `network_mode` | Only `none`. `host`, `bridge`, `service:*`, and `container:*` are rejected |
| `ports`, `expose` | Equivalent: nothing is published, and services on a shared network reach every port. Port ranges and protocols other than TCP/UDP are rejected; UDP requires the deployment's `link_udp` capability |
| `restart` | Supported on a backend that declares `restart`. Elsewhere (OpenSandbox) `always`, `unless-stopped`, `on-failure` and `on-failure:N` are accepted, services are not restarted, and the run is marked void if a service exits in a way Docker would have restarted |
| `read_only` | Service root filesystem protection; `true` requires the `sandbox-system-v1` filesystem protocol. Independent of volume read-only flags |
| `privileged` | Platform-dependent (capability `privileged`). OpenSandbox runs the service on its privileged runtime, which is not Docker privileged mode on the host. See [OpenSandbox](#opensandbox) for what that runtime cannot combine |
| `hostname`, `container_name` | Both are names peers resolve. `hostname` also sets the service hostname and requires the `hostname` capability |
| `extra_hosts` | Literal IPv4/IPv6 addresses only, in mapping or `name:address` list form. They resolve as declared, alongside the service names (on OpenSandbox, in the same `/etc/hosts` block); they are not filtered by network membership. `host-gateway` is rejected at the value level: a sandbox has no host to reach |
| `links` | `service` or `service:alias`. The alias is published on a network both services are on; when they share none both join `default`. Unlike Docker, the alias is visible to every member of that network, not only the service that declared the link |
| `volumes_from` | `service` or `service:ro`. The donor's declared mounts are added to this service, with `:ro` folded into each one's read-only flag. It does not follow the donor's own `volumes_from`, and a target this service already mounts is a conflict, rejected rather than silently replaced. `container:` is rejected |
| `cpus`, `mem_limit`, `deploy.resources.limits.{cpus,memory}` | Supported; if both forms are given they must agree. Memory units are binary (`g` = GiB) |
| `stop_signal`, `stop_grace_period` | Supported: stopping a service (separate-mode collect) sends the signal and waits out the grace period. A backend without `stop_signal` stops it its own way within the grace period (OpenSandbox: execd's interrupt) |
| `init`, `labels`, `logging`, `pull_policy` | Equivalent (recorded only) |
| `cap_drop`, `cap_add` | Capability names, with or without `CAP_`; `ALL` only in `cap_drop`. Each is platform-dependent (security capabilities `cap_drop`, `cap_add`): a deployment that cannot apply one refuses the task, because ignoring a drop would let an exploit that should fail succeed and grade as solved. A drop that removes a capability the backend's file operations need (OpenSandbox: `SETUID`/`SETGID`; Docker: `CHOWN`/`DAC_OVERRIDE`/`FOWNER`) makes admission refuse a task that uploads files as a non-root user |
| `security_opt` | `no-new-privileges` (`:` or `=`, optional `true`/`false`) and `seccomp=unconfined` (warning: syscall filtering off inside the sandbox). Anything else (`apparmor=`, `label=`, seccomp profile files) is rejected. Platform-dependent (security capabilities `no_new_privileges`, `seccomp`) |
| `group_add` | Numeric gids, at most 32, from 1 to 2147483647. Group names resolve inside the image and are rejected |
| `ulimits` | `nofile` (1..1048576) and `nproc` (1..65536), one value or `soft` equal to `hard`; the platform applies a single value to both. Other limits are rejected |
| `pids_limit` | 1..65536; `0` and `-1` (unlimited) are the same as not declaring one |
| `sysctls` | Namespaced keys (`net.*`, `fs.mqueue.*`, `kernel.shm*`, `kernel.msg*`, `kernel.sem`) are platform-dependent (capability `sysctls`; OpenSandbox refuses them). Any other key sets the host's kernel and is rejected at its path |
| `dns`, `dns_search`, `dns_opt` | Platform-dependent (capability `dns`; OpenSandbox refuses them: the resolver is the platform's). `dns` takes IP addresses |
| `platform`, `domainname` | Equivalent: the digest fixes the image platform; the domain name is recorded only |
| `memswap_limit` | Platform-dependent memory-plus-swap limit in bytes, `-1` for unlimited or `0` for unset |
| `pid`, `ipc`, `userns_mode`, `runtime`, `cgroup` | Rejected (isolation) |
| `tty`, `stdin_open` | Ignored. `true` adds a note because the sandbox has no attached terminal |
| `devices` | `/dev/fuse`, `/dev/kvm` and `/dev/net/tun`, at the same path with `rwm` (the default), each platform-dependent on its own (capability `devices`). Other host devices are rejected. On OpenSandbox a device puts the service on the privileged runtime |
| `extends`, `profiles`, `scale` | Rejected (unimplemented): each would expand into something the model already has |
| Any other key, including `deploy` keys other than resource limits and `x-*` | Rejected |

A service can have dependents requiring health and others requiring successful completion. Both conditions are
tracked independently; a service required only for successful completion does not need to pass its healthcheck.
A probe that exits with 126 or 127 without timing out fails immediately, even during `start_period`. This failure
and exhausted retries report the last 4096 bytes of probe output (stdout then stderr), the number of rounds skipped
because the exec channel was unavailable, if any, and the main process log tail.

### Volumes and bind mounts

Short syntax `source:target[:ro|rw]` is a bind mount when the source starts with `.`, `/`, or `~`, and a named
volume otherwise. Long syntax supports `type` (`volume`, `bind`, `tmpfs`), `source`, `target`, `read_only`,
`volume.nocopy` (equivalent), and `bind.create_host_path`. Anonymous volumes are unimplemented, the target must be
absolute (and not `/` or under `/.flotilla`), and bind sources must be relative paths inside `environment/`.

- A read-only bind group is uploaded into each sandbox that references it, straight from the task directory on the
  client: the same bytes everywhere, with no live sharing to preserve.
- One writable reference makes that unit's copy its own, uploaded the same way, so a run cannot write into the task's
  files.
- A writable group referenced by several services becomes trial-owned shared storage, seeded from the task directory
  and mounted into each referencing sandbox.
- Every volume a read-only-root service references becomes trial-owned shared storage, because a read-only root
  cannot receive an upload.
- A single-file source is uploaded per sandbox however many references it has. A file bind on a read-only-root service
  is refused: it can neither receive the upload nor mount shared storage.
- An upload target may nest inside a writable volume or tmpfs mount on the same service, the way Docker mounts a bind
  over a volume: the mount is up when the upload stage runs and the file lands in the live mount. Nesting under a
  read-only mount, and a mount below an upload target, are rejected.
- Symlinks and nonregular entries inside bind trees are rejected; a missing bind source is rejected rather than
  fabricated. Hardlinks spanning independent bind roots are rejected. This is not a complete POSIX snapshot contract.
- `/tmp` must stay writable (framework file transfers and the exec daemon write there), so a read-only mount on it is
  rejected.
- A top-level named volume may give `driver` and `driver_opts`; anything other than the default `local` driver without
  options is platform-dependent (capability `volume_driver`). Other top-level volume fields are rejected.
- A named volume always starts empty. Docker copies the image content under the mount target into a fresh volume;
  Flotilla does not. `volume.nocopy: true` is therefore recorded as equivalent. A task that needs content in a volume
  should bind-mount it from the task directory.

A read-only-root sandbox gets Flotilla's own tmpfs at `/.flotilla` for BusyBox and transfer scratch, counted against
its memory; `/.flotilla` is reserved on every service.

### Secrets and configs

A top-level entry must be the file form: `name: {file: <path inside the task directory>}`. The Swarm-style absolute
`target` is accepted. Everything else (`external`, `environment`, `content`, driver-backed configs) is rejected, and a
service entry must reference a declared name.

Each service-level entry is a read-only bind of one task file: `source` names the top-level entry, `target` is the
mounted file's name and defaults to `source`, and the path is `/run/secrets/<target>` for secrets, `/<target>` for
configs. Since a single-file source is always a per-sandbox upload, every service that references an entry gets its own
copy, with no live sharing.

Differences from Docker, which mounts a secret as a root-owned file with mode 0444 by default: the file lands owned by
the identity that runs the service and keeps the mode of its source file in the task directory. `uid`, `gid` and
`mode` on a service entry are rejected rather than ignored; set the mode on the source file instead.

The upload path a secret takes follows the bind rules above: the target directory must be creatable by the service
identity (a non-root service usually cannot create `/run/secrets`; target a writable location instead), a file on a
read-only-root service is refused, and a target that duplicates another mount of the same service is a conflict.

### Networking

Services that share a Compose network can reach each other by service name, aliases, `hostname`, and
`container_name`. Services on at least one non-`internal` network get their phase's egress policy; services only on
internal networks, or with `network_mode: none`, never get outbound access. Multi-service tasks must stay within
`[platform].link_max_members`.

An offline policy is compiled to `defaultAction = "deny"` with no rule for the platform's resolver, so whether DNS
stays reachable under it is the platform's own behavior, which Flotilla does not measure. This applies to task-level
`no-network`, internal networks and Compose `none`.

Compose `network_mode: none` also excludes the service from peer links, so nothing is linked to it and its own policy
admits no peer. It isolates service traffic while preserving platform management access; it does not remove the
sandbox's network interface.

### Variable interpolation

Interpolation supports `$VAR`, `${VAR}`, `${VAR:-default}`, `${VAR-default}`, `${VAR:+alt}`, `${VAR+alt}` and `$$` for a
literal dollar, with references allowed inside a default. The host environment is never read: values come from
`environment/.env`, from `CONTEXT_DIR` (the absolute environment directory), and from the values the caller supplies
for the run (`RunConfig.params`). Interpolation happens once, when the task is planned; there is no deferred
substitution at open time.

Unset variables without defaults become empty strings. One note per Compose file lists their names. Use `$$` to
pass a literal `$` to a shell in the sandbox.

A `$` in an env file value or variable name is rejected, quoted or not. Flotilla does not perform further
interpolation inside env files. `tests/contract/compose_differential.py` compares the parser with Compose.

## Deployment file

A deployment is one TOML file, loaded with `PlatformConfig.from_toml(path)`. Commands outside the calling process
(`flotilla validate`, `flotilla gc`) take `--config <path>` and load the same file. Field paths are written as TOML
tables (`[opensandbox.network]` is the `network` table of `[opensandbox]`). Durations are seconds. Validation errors
show field paths, not input values.

The file describes one platform. What a task or caller decides — a service's size, a phase's requested egress, how many
environments run at once — is not here.

### `backend` and `[backends.<name>]`

| Key | Default | Meaning |
|---|---|---|
| `backend` | `"opensandbox"` | Sandbox backend. `opensandbox` reads `[opensandbox]`; `docker` reads `[backends.docker]`; any other name must be registered in `BACKENDS` in `flotilla.config.backends` |
| `[backends.<name>]` | | The selected backend's own settings. `endpoint`/`credential_env` mean what they mean for OpenSandbox, for a backend that has them |

Exactly one backend table may be present.

### `[opensandbox]`

| Key | Default | Meaning |
|---|---|---|
| `endpoint` | required | Server root (`http(s)://...`); the backend appends `/v1` |
| `credential_env` | required | Environment variable holding the API credential. The credential itself never goes in the file |
| `filesystem_protocol` | `"upstream"` | `"upstream"` sends no lifecycle filesystem extensions and rejects tasks needing read-only rootfs, tmpfs or `shm_size`; `"sandbox-system-v1"` enables the internal dialect and those capabilities |
| `extensions` | `{}` | Extra `extensions` sent with every create |
| `privileged_extensions` | `{}` | Extra `extensions` sent only for privileged services (including those with `/dev/fuse`, `/dev/kvm`, `/dev/net/tun`). The device keys `fuse`, `kvm`, `tun` are written per instance and cannot be set here |
| `create_fields` | `{}` | Extra top-level create-request fields. Fields Flotilla manages (`image`, `entrypoint`, `metadata`, `timeout`, `resourceLimits`, `resourceRequests`, `volumes`, `networkPolicy`, `extensions`, `env`, `readOnlyRootFilesystem`, `tmpfsMounts`) are rejected |
| `group_extension` | unset | Extension key that places all sandboxes of one environment in one scheduling group; set only if the deployment implements it |
| `max_connections` | `100` | HTTP connections per pool. Three pools: control plane, internal commands, user commands. Requests beyond this wait in Flotilla; a command's timeout starts when it is sent |
| `volume_ownership` | `[]` | Instance classes whose create declares `uid`/`gid`/`mode "0755"` on writable volume entries: `"ordinary"` and/or `"privileged"`. A class left out sends no fields and the trial assigns ownership itself |

`[opensandbox.create]`:

| Key | Default | Meaning |
|---|---|---|
| `rate` | `5.0` | Create requests per second, process-wide |
| `concurrency` | `64` | Concurrent create requests |
| `request_timeout_s` | `60` | One create request, counted from when it is sent; waiting for `rate` is not counted. A lost response is reconciled by labels and the instance adopted |

`[opensandbox.reap]`:

| Key | Default | Meaning |
|---|---|---|
| `concurrency` | `16` | Concurrent deletions |

`[opensandbox.exec]`:

| Key | Default | Meaning |
|---|---|---|
| `rate` | `500.0` | Command requests per second |
| `concurrency` | `64` | Concurrent commands. A command waits for a slot within its own timeout and fails unsent (`CAPACITY`, retryable) when it passes |

`[opensandbox.network]`:

| Key | Default | Meaning |
|---|---|---|
| `link` | `"cidr"` | How services reach each other: `"cidr"` (peer policies use sandbox IP ranges) or `"sandbox"` (policies use `sandbox:<id>` targets) |
| `ingress` | `"deployment"` | Use the platform's own inbound isolation, or opt into sandbox-identity ingress rules (`"sandbox"`, requires `link = "sandbox"`) |
| `sandbox_cidrs` | `[]` | Sandbox address ranges; used when `link = "cidr"` |
| `platform_cidrs` | `[]` | Platform infrastructure ranges excluded from an `any` egress policy. `any` under `link = "cidr"` requires these |
| `egress_allowlist` | unset | Upper bound on task egress. Like `allowed_hosts`, an array of strings: domain names, wildcards (`*.example.com`), IP addresses or CIDRs |
| `max_rules` | `4096` | Maximum rules in one network policy |

Planning resolves each phase's request from the task and `RunConfig.default_network_mode`, then applies
`egress_allowlist` if set. `public` (including `allow_internet = true`) gets the platform list. `allowlist` gets the
intersection of `allowed_hosts` and the platform list. `no-network` stays closed. `[]` allows no task-selected destinations;
omitting the key leaves the request unchanged. Planning adds the trusted caller's `RunConfig.added_hosts` last,
so a model proxy listed there remains reachable even with `[]` or `no-network`.

### `[storage]` (required)

| Key | Default | Meaning |
|---|---|---|
| `volumes` | `"host"` | `"host"`: a host path backed by the same shared storage on every worker. `"pvc"`: an existing volume every worker can mount read-write |
| `host_path` | `""` | Shared root for `volumes = "host"`: an absolute host path or a platform-defined identifier, passed to the platform verbatim |
| `claim_name` | `""` | Volume claim for `volumes = "pvc"` |
| `root_subpath` | `""` | Subdirectory of the host path or claim used as the shared root; every mount stays inside it |

`[storage]` is the writable work root: `launches/<launch>/<trial>/` directories live there, and `flotilla gc`
collects launches that ended.

### `[storage.sandbox]`

The temporary instance the storage driver creates for one file operation (seeding a trial volume, a `gc` listing or
removal). Deleted as soon as the operation ends.

| Key | Default | Meaning |
|---|---|---|
| `image` | required for file operations | Storage image by remote digest (`repo@sha256:...`), built with `flotilla.storage_build.build_storage_image`. Without it the work storage still mounts; seeding a volume fails and `gc` collects sandboxes only |
| `ttl_s` | `600` | TTL requested for each storage sandbox (the bound on one whose deletion fails). Must not exceed `platform.max_ttl_s` when declared |

### `[inputs.<name>]` (optional)

Same keys as `[storage]`. Each declares a named read-only root for external payloads (for example an Agent runtime
shared read-only by an owner). Names match `[a-z][a-z0-9_-]{0,62}`; `work` is reserved. A harness names the root on
each `SharedVolume` it mounts (`root=`). Task instances mount files from an input root read-only. Nothing is written,
cleaned or garbage-collected there.

### `[platform]`

Facts a request cannot discover, where a wrong value refuses nothing and misbehaves later.

| Key | Default | Meaning |
|---|---|---|
| `list_visibility_s` | `30` | Worst-case delay before a created instance appears in listings. GC waits it out; must be less than `reaper.gc_window` |
| `max_ttl_s` | unset | Largest TTL the platform grants, if it caps them. A trial's TTL is clamped to it; `storage.sandbox.ttl_s` must not exceed it |
| `max_label_value_len` | `63` | Longest label value stored; longer values are truncated |
| `link_max_members` | `9` | Largest group the platform links; a task with more services is rejected before any create |

### `[reaper]`

| Key | Default | Meaning |
|---|---|---|
| `gc_window` | `180` | Time between GC's two observations; a launch is collected if neither observation lists a unit or storage sandbox belonging to it. Must exceed `platform.list_visibility_s` |
| `trial_ttl` | `1800` | Platform TTL of each service sandbox, renewed while the environment is alive |
| `renew_before_s` | `600` | Renew when this much TTL remains (capped at `trial_ttl / 2`) |
| `renew_margin_s` | `120` | Safety margin for renewal (capped at half of `renew_before_s`) |

### `[runtime]`

| Key | Default | Meaning |
|---|---|---|
| `run_timeout_s` | `21600` | How long an environment lives from readiness |
| `exec_default_timeout_s` | `300` | Command timeout when none is given |
| `cancel_confirm_timeout_s` | `15` | Budget for confirming a timed-out or cancelled command stopped |
| `check_timeout_s` | `60` | Timeout for health and ownership checks. An unanswered check leaves health unconfirmed (`TRANSIENT`, retryable) |
| `close_timeout_s` | `60` | Timeout for releasing one environment and for `client.close()` |
| `exec_output_limit_bytes` | `8388608` | Maximum captured stdout + stderr per command |

`[process].poll_interval` (default `2`) sets how often background process status is polled.

### `[transfer]` (optional)

| Key | Default | Meaning |
|---|---|---|
| `scratch_dir` | `"/tmp"` | Scratch directory inside a sandbox for directory transfers (`upload_dir`, `download_dir`), which pack a tar archive. A read-only-root sandbox uses its `/.flotilla` tmpfs instead |

## Client and harness API

Public names are imported from `flotilla`. A client is one launch: it plans and runs tasks on one deployment and owns
everything it creates until `close`. Environments are opened only inside a run.

### The client

| Operation | Behavior |
|---|---|
| `PlatformConfig.from_toml(path)` | Load the deployment file. `config.bind_credentials(env_file)` binds its platform credential from a literal `KEY=value` file; `config.registry.credential_envs` names the variables registry credentials are read from |
| `Flotilla(config, on_event=None)` | One launch: a configuration snapshot, the runtime and the image-config cache. Do not share across processes |
| `client.plan(task_dir, run_config) -> Plan` | The planning step of a run; creates nothing; raises `Refused` |
| `await client.run(task_dir, run_config) -> Verdict` | One run: plan, open, Setup, Actors, collect, verify, write `verdict.json`, release |
| `await client.close() -> CleanupReport` | Stops the launch's processes, deletes its instances and confirms each deletion; safe to call again |
| `async with Flotilla(config) as client:` | Closes on exit, raising `CleanupError` when the report is not clean |

Planning reads the task directory and each image's config (registry, by digest), nothing else remote. A client that
only planned never reached the platform. The runtime starts at the first run and runs renewal, monitoring and
cleanup on its own event-loop thread. How many runs are in flight is the caller's decision; there is no queue.

`RunConfig(run_id, output_dir, harnesses={}, params={}, default_resources=..., config={}, timeout_multiplier=None, default_network_mode=None, added_hosts=())`
is what one run decides. `config` is in `task.toml`'s shape and replaces the task's fields of the same name;
`harnesses` binds each Actor once. Planning alone may leave `harnesses` empty (this skips harness checks and mounts,
as in static `flotilla validate`); a run refuses unless every Actor is bound exactly once. Planning
reads neither `run_id` nor `output_dir`. At run time `output_dir` must be absent or an empty directory. Otherwise
`run` raises `Refused` with origin `flow` before creating any sandbox and leaves existing files untouched.

A `Plan` holds the task as the run config wrote it (`definition`), the group the Actors run in (`run`), and in
`separate` mode the group grading opens (`verifier`); `plan.groups` lists them in open order. Each `Group` reports
its `services` (name to the size it opens with), `build_timeout_sec` (the one budget for opening it) and `warnings`
(Compose fields kept with an approximation).

### Harnesses and the service handle

A `Harness` has `capabilities` (`HarnessCapabilities`), `mounts` (read-only `SharedVolume`s, `root=` naming an
`[inputs.<name>]` root) and `async run(actor, service, out) -> ActorReport`. `actor` is an `ActorSpec` with
placeholders substituted and `user` as `uid:gid`; `out` is the harness's own output directory. The flow enforces the
Actor's `timeout_sec`: at the limit it cancels `run` and stops every process started through `service`.

`service` is an `ActorService`: that one service's files and execution. Paths are absolute paths in the service;
`uid`/`gid` default to the service's own identity.

| Call | Behavior |
|---|---|
| `await service.exec(argv, timeout=None, cwd=None, env=None, uid=None, gid=None)` | `ExecResult(exit_code, stdout, stderr, timed_out)`; bytes. `argv` is an argument sequence, no implicit shell. `timeout` defaults to `runtime.exec_default_timeout_s` |
| `await service.start_process(argv, ..., stdin=None, stdout=None, stderr=None)` | Background `Process`. The named files are opened as the process's identity, like a shell's `<`, `>`, `2>`; a missing `stdin` ends it before it runs. `status()`, `wait(timeout=None, poll_interval=0.2)` (does not stop it), `stop()` (returns once termination is confirmed) |
| `await service.mkdir(path, mode=0o755, uid=None, gid=None)` | `mkdir -p` as that identity; an existing directory keeps its owner and mode |
| `read_file(path)` | Read bytes |
| `write_file(path, data, mode=0o644, uid=None, gid=None)` | Write bytes; omitted owner fields default to the service identity |
| `stat(path)` | What is at the path (`None` when nothing is) |
| `identity(user)` | Resolve `name[:group]` to `uid:gid` by Docker's rules against the image's `/etc/passwd` and `/etc/group` |
| `upload_file`, `download_file`, `upload_dir`, `download_dir` | Local paths. Path constraints and the backend's `max_transfer_bytes` are enforced; links and special files are refused in, kept inside or skipped out |

A harness returns `ActorReport` with `completed`, `max_turns` or `failed`; the flow records `timeout` at the Actor's
`timeout_sec` and `budget` once a harness's `budget_exhausted` event is set. A process that never started, a stop that
cannot be confirmed and any platform error are raised, and the verdict names the harness as the origin.
`flotilla.flow.oracle.OracleHarness(task_dir)` runs the task's reference solution.

### Cancellation and errors

Commands are non-idempotent and never automatically replayed. Execution tracks whether a request was sent and its
remote command ID, background starts included. While cancellation is being confirmed, a new command in the same
service is refused (`command cancellation is being confirmed`); other services keep serving.

One rejection is retried: a 429 that refused before any effect (nothing ran), with the transport's bounded backoff.
Persistent rate refusals surface as `rate_limited`; a 429 carrying `QUOTA_EXCEEDED` is a quota refusal, not retried,
surfaced as `capacity`. Both are known no-effect outcomes.

`timeout` is one budget for each of two phases: the wait for a slot/connection, then the command's own deadline once
sent. If it passes before sending, the call raises a retryable `CAPACITY` `FlotillaError` and nothing ran.
`timed_out=True` means the deadline expired after sending and remote stopping was confirmed. Missing IDs, missing
status records or unconfirmed termination produce `ExecOutcomeUnknown`; the environment is invalidated and released.
Never retry an unknown execution automatically.

An environment lives at most `runtime.run_timeout_s` from readiness. When it ends, or its service is released while
commands are in flight, a sent command gets `ExecOutcomeUnknown`, one still waiting gets `CAPACITY`; file transfers
and status reads get `LOST` (`INVALID` for a terminated service). These replace `CancelledError`, which only the
caller's own cancellation produces.

`CommandBusy` means the backend explicitly rejected the command before accepting it. Neither foreground nor
background calls replay it.

`FlotillaError` carries `stage`, `category` and `retryable`; a platform raises it without a stage and the core names
the stage. HTTP errors exclude raw response bodies. Do not add command output, credentials or full configuration
objects to diagnostics.

`CleanupReport.clean` requires no remaining instances and no uncertain creates. Each unclean `CleanupRecord` has a
`reason` (`create_in_flight`, `create_outcome_unknown`, `delete_unconfirmed`, `in_progress`) and, when one was seen,
the last related `error`. `CleanupError` exposes the report. A cleanup is about instances: once they are confirmed
deleted the record is clean, whatever remains under the launch directory on shared storage. An unconfirmed deletion
stays in the report and the client retries it in the background (1 s, doubling to 60 s).

`client.close()` retries each still-unconfirmed cleanup once within the same close timeout, using retained ownership
records. It does not touch `launches/<launch>`: `flotilla gc` collects the directory after two observations list
neither units nor storage sandboxes belonging to the launch.

Shared-storage `stat` metadata reads through a storage sandbox retry transient/rate-limited transport errors and
unknown command responses: at most five attempts with 0.5/1/2/4 s delays and a 30 s retry-admission window. Command
exit failures and malformed output are not retried. This is transient-read recovery, not a repair of the storage
service, and it does not unblock kernel-blocked reads on a hard NFS mount.

### Diagnostic events

`on_event` receives `RuntimeEvent` on a separate dispatcher thread; callbacks must be thread-safe. The queue holds
1024 events; when full, new ones are dropped and counted internally. Events are best-effort observations, never
lifecycle acknowledgements, and slow callbacks cannot delay renewal or cleanup. No argv, output, environment values
or credentials appear in event fields.

### Spans

A run's phases are OpenTelemetry spans on the global tracer (`opentelemetry-api` only). The host process installs a
tracer provider and decides where they go; without one they are no-ops. Each span starts when its phase starts and
nests under the span current at that point, so a caller that makes its own span current around `client.run` gets the
run beneath it; `sandbox.release` is always under the span current when the group was opened, whoever releases it.

| Span | What it covers | Attributes |
|---|---|---|
| `sandbox.queue` | From the open request to admission | `flotilla.environment_id`, `flotilla.task` |
| `sandbox.open` | From admission until the group is ready or the open fails. Its children are the stages the plan needs, `prepare`, `create`, `connect`, `upload`, `start`; `create` has a `recreate` event per recreation (`flotilla.service`, `error.type`, `flotilla.wait_s`) | `flotilla.environment_id`, `flotilla.task`, `flotilla.recreated` (the units recreated after a failed create) |
| `flow.setup`, `flow.collect`, `flow.verify` | One script phase, the built-in collect and verify included; the commands it runs are `sandbox.exec` spans beneath it | `flotilla.timed_out` (the phase ran out of its budget) |
| `actor.<name>` | One Actor, from its harness's start to its end | `flotilla.service`, `flotilla.end_reason` |
| `sandbox.exec` | One foreground command, from the wait for an execution slot to its result | `flotilla.environment_id`, `flotilla.service`, `flotilla.timeout_s`, `flotilla.slot_wait_s`, `flotilla.exit_code`, `flotilla.timed_out` |
| `sandbox.cancel` | Confirming that a cancelled or stopped command has stopped | `flotilla.environment_id`, `flotilla.service`, `flotilla.outcome` (`confirmed`, or `released` when the environment was reclaimed instead) |
| `sandbox.release` | Releasing a group until its cleanup is confirmed or left incomplete; a background retry is a span of its own | `flotilla.environment_id`, `flotilla.task`, `flotilla.outcome` (`clean`, `incomplete`) |

A span a failure ends has status `ERROR` and `error.type`, the `FlotillaError` category or the exception's class; the
message is not recorded. Cancellation is not a failure. Like events, spans carry no argv, output, environment values or
credentials.

The same measurements are in the events and the verdict: the `admitted` event's `elapsed_s` is the queue wait, each
stage has an event of its name, `execution_admitted` carries the slot wait and `cleanup_finished` the release;
`Verdict.durations` holds each script phase's seconds and `ActorReport.duration_sec` each Actor's.

## Verifier scripts

Without `tests/collect.py`, built-in collection records a confirmed missing artifact as `failed` in
`artifacts/manifest.json`. In `separate` mode or with `tests/verify.py`, a stat, download or manifest write error
stops collection with retryable `Infra`. Only `shared` grading by `test.sh` reads files in place, so its archive
copies are best effort.

A task's `tests/verify.py` (and, where the task declares them, `tests/setup.py`, `tests/collect.py`) imports from
`flotilla.verifier`:

| Name | Meaning |
|---|---|
| `Result(rewards, by_actor=None, evidence=None)` | What a verifier returns. `rewards` maps names to finite numbers; `by_actor` maps Actor names to their own reward maps; `evidence` must be JSON |
| `Infra(reason, retryable=False)` | This run cannot be graded: no score, not a zero. The verdict keeps `retryable` and attributes the error to the task unless the direct cause is `FlotillaError` or `OSError`, in which case the origin is `platform` |

A nonzero exit from a grading command is the task's own result. Raising `Infra` is infrastructure.

## SDK surface

The stable import surface is `flotilla`, `flotilla.verifier`, `flotilla.flow.oracle` and `flotilla.testing`.
Everything else is internal, the runtime included; there is no public way to open an environment outside a run. Deep
import paths may move; the import contracts pin the layer graph, not module layout.

### Imported from `flotilla`

| Symbol | What it is |
|---|---|
| `PlatformConfig` | Deployment configuration: `from_toml`, `bind_credentials`, `registry.credential_envs` |
| `Flotilla` | The client: one launch's `plan`, `run`, `close` |
| `RunConfig` | What one run decides |
| `EnvironmentResources` | The size a run gives every service whose task declares none |
| `Plan`, `Group` | A planned task; one container group of it |
| `Refused` | A planning error raised before anything is created; `origin` says whose |
| `Verdict` | The one result of a run, as written to `verdict.json` |
| `Harness`, `HarnessCapabilities`, `ActorSpec`, `ActorService`, `ActorReport`, `SharedVolume` | The harness contract and its handle |
| `Process`, `ProcessStatus`, `ExecResult` | Execution results |
| `ErrorCategory`, `FlotillaError`, `CommandBusy`, `ExecOutcomeUnknown` | Failure taxonomy |
| `CleanupError`, `CleanupReport` | Cleanup outcome |
| `RuntimeEvent` | One diagnostic event |

`flotilla.testing` (shipped behind the `testing` extra) holds contract-test doubles for downstreams: fake clocks, a
fake registry (`FakeConfigs`), task-tree planning fixtures, a fake platform (`FakePlatform`, `SharedTree`) and
`TaskHarness`/`prepared_source`, which drive a real task environment — transfers and grading included — on that
platform. The runtime never imports it.

`flotilla.storage_build` builds the storage image (`StorageBuildOptions`, `build_storage_image`). See
[Storage image](#storage-image).

### Stability

Before 1.0, minor versions may contain breaking changes; Git history records them. Within that:

- The tables above. Every table is checked against its package's `__all__` by a unit test, so doc and surface cannot
  drift silently.
- `Flotilla.run`'s result: a graded run is a `scored` verdict, any other end is an `infra` or `invalid` verdict
  naming its phase, and only `scored` carries rewards.
- The layer graph ([DESIGN](DESIGN.md#96-layers)): `models` at the bottom, `compose` offline, the runtime free of
  compose, the client above the flow. CI enforces it.

### Whose fault, what to do

| Situation | Raised | `category` | Retry |
|---|---|---|---|
| Sandbox create rejected: rate limit, capacity, transient transport | `FlotillaError` | `RATE_LIMITED` / `CAPACITY` / `TRANSIENT` | The core reconciles uncertain creates; the caller may reopen |
| The task's own services fail: start, health, one-shot exit | `FlotillaError` | `SERVICE` | No — the sample is discarded |
| Environment lost after readiness | `FlotillaError` | `LOST` | Yes |
| Command outcome unknown | `ExecOutcomeUnknown` | `TRANSIENT` | Never replay; never a result |
| A command's `timeout` passes before it is sent | `FlotillaError` | `CAPACITY` | Yes — nothing ran, environment still usable |
| Cleanup cannot confirm deletion | `CleanupError` | — | Close again or `flotilla gc` |
| Grading exceeds its timeout | `infra` verdict | — | Policy choice |
| Registry read fails in transit or returns HTTP 429 or 5xx | `Refused` at planning, `origin` `platform` | — | Check registry availability |
| Task data malformed, or the deployment cannot create it | `Refused` at planning, `origin` `task` or `platform` | — | Fix the input; the same task fails the same way |

`retryable` means the caller may try again, not that a command with side effects may be replayed. Nothing in the
runtime replays an exec.

## Command line

```sh
flotilla validate TASK... --config platform.toml [--run-config run.toml] [--param KEY=VALUE]... \
  [--default-network MODE] [--add-host HOST]... [--concurrency N] \
  [--runtime [--repeat N] [--startup SECONDS]] [--out report.json] [--json]
flotilla gc --config platform.toml [--launch ID]
```

- `validate` takes one or more directories. Each directory containing `task.toml` names one task; otherwise all
  tasks below it are checked. To check a subset, give just those task directories. `--run-config` applies a TOML
  table in `task.toml`'s shape to every task. Repeat `--param KEY=VALUE` to set `RunConfig.params`. `--default-network MODE` sets
  `RunConfig.default_network_mode` and each `--add-host HOST` adds to `RunConfig.added_hosts`. `--concurrency N`
  plans, or with `--runtime` runs, that many tasks at once (default 1).
  - By default, it plans each task without harnesses and scans service uploads, volume sources and any tests the
    built-in verifier uploads. It rejects links, special files and files over `max_transfer_bytes` in those inputs.
    It creates no sandbox and prints each distinct failure once, with how many tasks it failed and a few of them,
    then a summary.
  - `--runtime` consumes platform resources. Set the credential environment variable named by the platform file.
    Each Actor does nothing; the task still runs setup, collection and verification. An attempt passes if graded
    (`scored`), regardless of reward, which is expected to be 0. Progress shows elapsed time, opening stages,
    rewards, environment ID and any failure reason. Only with `--runtime`, `--repeat N` sets attempts per task
    (default 1). `--startup SECONDS` replaces
    `environment.build_timeout_sec`, including a value in `--run-config`.
  - `--out` writes the JSON report; `--json` prints it instead of text. Both modes report `passed` and `failed`
    counts, with `tasks` in static mode or `attempts` in task order and then zero-based attempt order at runtime.
    Any failure or incomplete cleanup gives exit status 1.
- `gc` observes the platform twice, `reaper.gc_window` apart. If either observation lists a unit or storage sandbox
  with the launch label, the launch is kept. GC's own storage sandbox carries no launch label. `--launch ID` skips
  the wait and sweeps that launch's storage sandboxes too, but refuses while a unit of it is listed; use it only after
  confirming the owner has exited.

## OpenSandbox backend

`opensandbox.endpoint` is the server root (the backend appends `/v1`); the credential comes from the variable named
by `opensandbox.credential_env`. The backend owns its HTTP clients and closes them explicitly. Error messages keep
the HTTP status and constrained error codes/request IDs, never raw response bodies.

### execd protocol

- execd release **1.1.1 or later**. Commands are `argv` requests with numeric identity fields; file operations use
  `/v1/filesystem/{uid}/{gid}/...`, where the route identity writes the file with the requested mode. No fallback to
  command-string or plain `/files/...` routes.
- Commands run through pinned BusyBox at `/.flotilla/bin/busybox`. The static binary ships inside the Flotilla
  package and is written there as root (mode 0755) via two file requests before the instance's first command, once per
  instance.
- The sandbox entrypoint is the placeholder `sleep infinity`, so every task image must provide `sleep`. The service's
  main process is an execd background `start`; `state` reads execd's record; `stop` is execd's interrupt, confirmed
  within `stop_grace_period` (execd takes no signal, so no `stop_signal` is declared).
- The daemon runs as root, so every task image must declare a root `USER` (empty, `0`, `0:0`, or `root`). Publish the
  image with `USER 0:0` and declare the application identity with Compose `user`.
- OpenSandbox cannot set the service hostname or apply a swap limit; these requests fail admission. It does not
  restart a main process: a service that exits the way Docker would restart voids the run.
- A foreground command that never started (missing binary, not executable, not in `PATH`) is a definite nonzero exit,
  not an unknown outcome. A `fork` that failed for lack of resources stays unknown. A 400 rejecting the request (for
  example a missing `cwd`) is a definite `INVALID` failure.
- Only the command stream treats HTTP 409 `CONFLICT` as the deployment's explicit busy rejection (`CommandBusy`). Bare
  409s, other codes and conflicts on other routes keep their classification. File routes answer 500 for definite
  refusals with the reason in the message (`permission denied`, `already exists`, `is a directory`, `unknown user`,
  `unknown group` → `INVALID`); anything else stays transient.
- The platform reports `Running` before the sandbox takes requests; first use of an instance waits up to 30 s for
  execd `GET /ready`, once per instance. Status reads, output reads and stop confirmation do not wait.
- Requests go through `/v1/sandboxes/{id}/proxy/{port}`. A deleted sandbox gets plain-text `404 sandbox route not
  found` (not_found), unlike execd's own JSON 404s.
- To investigate command conflicts, enable DEBUG on logger `flotilla.platform.opensandbox.http`: send/headers/init/end
  with a shared local `trace_id`, background flag, monotonic timestamps, status, constrained IDs and duration. No
  payloads, env values, output, credentials or raw error bodies.

### Storage and network

- Volumes use deployment-approved host paths or an existing shared PVC, with confined relative subpaths. `host_path`
  is sent verbatim as `host.path`, so a platform storage identifier (`@user`, `@user:<owner>`) works uninterpreted;
  `root_subpath` prefixes every `subPath`. A volume on a named input root uses `[inputs.<name>]`, everything else
  `[storage]`. A storage sandbox mounts the work root read-write and each input root read-only.
- Every writable mount names the identities that write it; the backend makes it writable for each before the main
  process starts. `volume_ownership` classes get declared `uid`/`gid`/`mode "0755"` on the volume entry; otherwise the
  backend runs as root through BusyBox at first `start`: one writer gets `chown`; several writers, or the privileged
  runtime (whose root does not own externally created storage), get the directory owned by the first writer and
  everything below it opened (`chmod a+rwX`, except execd's own `opensandbox-execd`).
- `link = "cidr"` requires accurate `sandbox_cidrs`. `link = "sandbox"` uses `sandbox:<id>` peer targets. Create uses
  the common top-level `networkPolicy`; replacement uses `PUT /v1/sandboxes/{id}/networkpolicy`. No
  provider-specific fallback.
- `connect` and `set_egress` both send one wholesale `networkPolicy` per sandbox (egress plus peers) with the sandbox's
  execd token. `connect` also writes a marked block into each sandbox's `/etc/hosts` and reads it back; a differing
  read-back fails the environment.
- With `link = "sandbox"` and `ingress = "sandbox"`, every instance starts with
  `ingress = {"defaultAction": "allow", "rules": [{"action": "deny", "from": "sandbox:any", "protocol": "ANY"}]}`;
  `connect` adds each service's exact peers to `except`. Services with `network_mode: none` stay unlinked.
- No-network policies are `defaultAction="deny"` with only linked peers allowed. `external="any"` does not make
  sandbox subnets reachable; unlinked sandbox and platform ranges remain excluded.

### Read-only root, tmpfs and shared memory

Selected by `opensandbox.filesystem_protocol`. `"upstream"` sends no extension fields and rejects tasks requiring
them; `"sandbox-system-v1"` maps Compose `read_only`, `tmpfs` and `shm_size` to the internal lifecycle API, checks the
effective configuration before startup, and treats unsupported requests as non-retryable.

- **tmpfs.** Short syntax: absolute dir plus optional `rw`, `size`, `mode`, `uid`, `gid`. Long syntax: `type: tmpfs`,
  `target`, `tmpfs: {size, mode}`. Unsupported options (`exec`, `noexec`, `nosuid`, read-only tmpfs) are rejected. `64m` →
  67108864. No `size` → half the service's requested memory, at least 64 MiB. At most eight mounts; total tmpfs plus
  `shm_size` no greater than requested memory; canonical absolute paths with no duplicate/parent-child/volume
  overlap; never at or under `/run`, `/var/run`, `/opt/opensandbox`, `/dev`, `/proc`, `/sys`, `/sandbox-data`,
  `/data`, `/var/lib/docker` or `/.flotilla`; not on the privileged runtime. tmpfs counts against sandbox memory.
- **Shared memory.** `shm_size` sets `/dev/shm` (`2gb` → 2147483648), sent as
  `extensions["sandbox-system.io/shm-size"]`. Without it the platform default applies (`min(8Gi, memory)` on the
  internal platform, usually 64 MiB upstream). It counts against the same memory budget; the privileged runtime
  refuses it. An instance that requested it must echo exactly that size or readiness fails.
- **Privileged runtime.** `privileged` services and services with a device run on `privileged_extensions`: root there
  holds every capability inside the runtime's user namespace. It refuses read-only rootfs, tmpfs and `shm_size`,
  `cap_drop`, `no-new-privileges`, seccomp, and any `cap_add` except `[NET_ADMIN]` with `/dev/net/tun` (that pair is
  not sent: root already holds it in the sandbox netns).
- **Container security.** With `"sandbox-system-v1"`, `cap_drop`, `cap_add`, `no-new-privileges`, `seccomp`,
  `group_add`, `ulimits` and `pids_limit` are sent as `sandbox-system.io/*` extensions. On `"upstream"` admission
  refuses a task declaring any of them. The platform echoes declared values; a differing echo fails readiness. The
  echo proves acceptance, not effect: on kata, `pids-limit` is skipped when a security option is also declared.
  A drop removing `SETUID`/`SETGID` from a service whose uploads are written as a non-root user is refused.
- **Read-only service storage.** A read-only service gets a framework mount at `/.flotilla-runtime` on shared storage
  (a private per-attempt subdirectory owned by the service UID/GID, holding transfer archives, removed after the
  instances are deleted). It does not consume a tmpfs slot or memory. The `/.flotilla` tools mount stays read-only.
- **Wire contract.** Every create sends explicit `readOnlyRootFilesystem` and `tmpfsMounts` (including false/empty for
  auxiliary instances). Before business startup, the running instance's effective configuration must match the
  request after normalization; a mismatch fails readiness. HTTP 400/501 are non-retryable configuration/capability
  failures; filesystem fields are never removed to make a create succeed, and a regular directory is never
  substituted for tmpfs.

### Compatibility verification

```sh
python -m tests.contract.foreground --config myproject/platform.toml \
  --image "$CONTRACT_IMAGE" --out artifacts/foreground-contract.json
```

The default contract requires three mutually reachable services; `--services 1` checks execution, cancellation,
timeout, binary transfer and cleanup alone (the skipped peer checks are recorded; passing the subset does not
satisfy multi-service acceptance). `--soak-seconds 120` adds a bounded concurrency and renewal check (with a private
test config `reaper.trial_ttl=120`, `renew_before_s=60`, `renew_margin_s=20`). A local mock contract is not evidence
for a real gateway.

## Docker backend

Runs each service as one container on a local Docker daemon, for local development and CPU-side tests that run real
tasks. It is not a sandbox for untrusted agents beyond what Docker itself isolates. Requires Docker Engine 25+ (API
1.44) over its unix socket; no Docker CLI, no Compose, no registry.

```toml
backend = "docker"

[backends.docker]
socket = "/var/run/docker.sock"   # the default

[storage]
volumes = "host"
host_path = "/srv/flotilla"

[storage.sandbox]
image = "python:3.12-slim"        # any local image with sh, mkdir, rm, ls, chown, chmod, sleep
```

- No `endpoint`, no `credential_env`: socket permissions are the access control. `[backends.docker.create|reap|exec]`
  take the same keys and defaults as the OpenSandbox tables.
- `[storage]` and every `[inputs.<name>]` must be `volumes = "host"` with an absolute `host_path`: a volume is a bind
  mount of `host_path/root_subpath/<key>` on the daemon's filesystem. When the client runs in a container, mount the
  directory at the same path in both.
- A task's images must already be in the daemon. Planning reads `GET /images/{name}/json` and pins the reference to
  the image ID (the digest of its config); nothing is pulled, and a missing image refuses the task at planning.
- A container's own process is the placeholder (pinned BusyBox copied into `/.flotilla/bin/busybox` with the archive
  API before start); `start` runs the main process as a background `docker exec`. `stop` sends the service's
  `stop_signal` to the command's whole session and `KILL` after `stop_grace_period`, as the command's own identity.
- Every command runs through BusyBox with `env -i` and an explicit `uid:gid`/`cwd`; its session is recorded in
  `/.flotilla/run`, and a timeout/cancel/stop signals it (`pkill -s`). A process that changed identity (`sudo`) cannot
  be signalled that way; its stop is unconfirmed and the environment is given up.
- Docker has no TTL: the placeholder exits once the time in `/.flotilla/expires` passes, and the container
  (`AutoRemove`) is removed with it. `create`/`renew` write that file; the placeholder reads it every 30 s.
- Files use the archive API (`PUT`/`GET /containers/{id}/archive`), owner and mode in tar headers. Commands that need
  to read other identities' files (`stat`, `list`, `remove`, fetching a tree, making a volume writable) run as root
  with the container's own capabilities: `CHOWN`, `DAC_OVERRIDE`, `FOWNER` (`Capabilities.file_owner_needs`).
  Admission refuses a non-root-upload service whose `cap_drop` removes one of them.
- Each Compose network is a Docker network of its own, `internal`, no host-side address, embedded DNS scoped to
  members. Egress `any` is membership of the environment's own bridge with `enable_icc=false`; `none` is not on it.
  `set_egress` joins or leaves while the container runs. Networks are deleted with the last container; leftovers are
  pruned by the next environment that connects once unused for ten minutes. Each network takes a subnet from the
  daemon's `default-address-pools` (about thirty by default: an environment with one Compose network and egress uses
  two).

### What it refuses

| Request | Why |
|---|---|
| Egress `allowlist` | Docker has no per-container destination filter; use `no-network` or `public` |
| `tmpfs`, `read_only` | The archive API writes beneath a tmpfs mount and refuses a read-only root |
| A `restart` Docker would apply | The main process is not restarted; the run is voided instead |
| GPUs, `storage_mb`, static addresses, network `ipam`, volume drivers | Not mapped |

Everything else Compose can ask of a container is passed through: `privileged`; `/dev/fuse`, `/dev/kvm`,
`/dev/net/tun`; `cap_add`/`cap_drop`; `no-new-privileges`; `seccomp:unconfined`; `group_add`; `ulimits`; `pids_limit`;
`shm_size`; `hostname`; `memswap_limit`; namespaced `sysctls`; `dns*`; CPU/memory as `NanoCpus`/`Memory`.

Errors: an unanswered request is `transient` (for `create`, the core looks the container up by labels); 404 is
`not_found` (a missing image at create is `image`), 429 `rate_limited`, 5xx `transient`, other refusals `invalid`.
Messages carry the daemon's short message, except exec, whose environment the daemon might quote.

`tests/docker` runs whole tasks plus network, expiry and file-operation contracts against a real daemon; it is
skipped unless the daemon answers.

## Operating a deployment

A deployment provides a sandbox endpoint, an image registry, shared storage and the storage image. Users receive the
TOML file and credentials through a separate channel. Enforcing isolation is the platform's own job: Flotilla sends
each instance's policy and mounts and does not measure what the platform does with them.

Required from the platform:

- **Lifecycle API.** Server root with `/v1`; create, get, list by label, delete, TTL renewal for single-container
  instances. Create accepts the top-level `networkPolicy` and the managed fields. `list(labels)` must find a created
  instance by its labels (lost responses are reconciled that way).
- **Exec daemon.** One per sandbox, reachable through the platform's sandbox proxy route (declare an explicit port in
  `opensandbox.create_fields` if needed). Runs as root to initialize and to apply each command's numeric identity;
  release 1.1.1+.
- **Shared storage.** One shared root visible consistently to every sandbox worker (host path backed by the same
  storage everywhere, or an RWX PVC with a subpath root). Instances receive only declared mounts; undeclared volumes
  must not be auto-mounted. The platform creates a declared mount's directory with the first instance that mounts it.
- **Image registry.** Reachable from workers, digest-pinned pulls, linux/amd64. Flotilla reads; client credentials
  need pull access only.
- **BusyBox and the storage image.** The pinned static BusyBox ships in the package and is written to each sandbox at
  `/.flotilla/bin/busybox`; nothing is needed on shared storage for it. Task images must provide `sleep`. The
  digest-pinned storage image (scratch + BusyBox) is the image of storage sandboxes.
- **Quotas and labels.** Bounded-length labels for ownership/reconciliation; instance and TTL quotas at least
  covering the caller's concurrency, the `[reaper]` budgets and the storage sandboxes. Concurrency is the caller's
  to keep inside the quota.

Never expose a host Docker socket or an unauthenticated build endpoint to task/verifier sandboxes.

### Storage image

Run the builder from a fixed commit (or a controlled wheel) on Python 3.12 Linux x86_64. Do not use the unrelated
public PyPI `flotilla`.

```python
from pathlib import Path

from flotilla.storage_build import StorageBuildOptions, build_storage_image

result = build_storage_image(
    StorageBuildOptions(
        image="registry.example.org/team/flotilla-storage:VERSION",
        push=True,
        authfile=Path("/private/registry-auth.json"),
    )
)
print(result.pin)   # None unless push succeeded
```

BusyBox is downloaded from a fixed source and verified against pinned hashes; a fresh container exercises the applets
with no network or source mounts. Publishing uses configurable Docker/Skopeo commands and manifest format (`v2s2` by
default). `pin` is the **remote manifest digest** for `storage.sandbox.image`; a local image ID is not something the
platform can pull. `docker=("sudo", "docker")` handles a host daemon that needs `sudo`.

### Feature enablement

A feature is available once the deployment provides it and the configuration selects it. Nothing is measured first: a
platform that cannot host it refuses the create; whether an isolation feature holds is the platform's own behavior.

| Feature | Platform must provide | Selected in |
|---|---|---|
| Service peer links | Exact pairwise allow between linked services (raw peer IP/CIDR or `sandbox:<id>`), behaviourally enforced | `opensandbox.network.link = "cidr"` (with `sandbox_cidrs`) or `"sandbox"` |
| Co-scheduling groups | Place all instances of one environment in one scheduling group | `opensandbox.group_extension` (only if implemented) |
| Inbound isolation | Platform-level default-deny between tenants, or identity-based sandbox ingress rules | `opensandbox.network.ingress = "deployment"` or `"sandbox"` |
| Offline tasks | Egress `defaultAction=deny` with only linked peers | task `network_mode = "no-network"` |
| Egress allowlist / any | Egress compilation to none, allowlist or `any` | `network_mode = "allowlist"` + `allowed_hosts`, or `"public"`; `platform_cidrs` for `any` with `link = "cidr"` |
| Read-only root / tmpfs / `shm_size` | The `sandbox-system-v1` dialect | `opensandbox.filesystem_protocol = "sandbox-system-v1"` |
| UDP between services | UDP enforcement between linked peers | Same selectors (`link_udp` capability) |
| Host devices | A privileged runtime exposing the device node; TUN needs `CAP_NET_ADMIN` in the sandbox netns | `opensandbox.privileged_extensions` |

`scripts/check_network.py` is a standalone diagnostic (standard library only) of peer policies and hosts setup; it
takes the endpoint and an image directly and nothing in Flotilla reads its result.

### Acceptance

Use real tasks covering multi-service networking, separate verifier roles, non-root applications, seeded private
state, real tmpfs/read-only root, hidden tests, artifact handoff and failure cleanup. Verify foreground/background
execution, timeout and repeated cancellation, binary transfer, service networking and cleanup with an independent
observer that confirms instances disappear; launch directories stay until `flotilla gc` collects them. Inspect
`CleanupError.report` — TTL is only a fallback. Configure `[platform]` from measured facts
(`list_visibility_s < reaper.gc_window`, `storage.sandbox.ttl_s <= max_ttl_s` are checked at load). Old jobs keep
their original code, images and evidence; native releases and historical runs are not migrated or deleted
automatically.

## Local OpenSandbox runbook

A single-machine setup for the OpenSandbox Docker runtime. It proves the protocol works end to end; it does not
provide or verify inbound isolation, exec authentication or egress isolation.

Prerequisites: Linux x86_64 with nf_tables, Docker with Docker Hub access, Python 3.12 with Flotilla installed,
`curl` and `openssl`.

```sh
export FLOTILLA_REPO=$PWD
export LOCAL=$HOME/flotilla-local
mkdir -p "$LOCAL/shared" "$LOCAL/opensandbox"
cd "$LOCAL"
```

1. **Registry** (so the storage image is pullable):

```sh
docker run -d --name flotilla-registry -p 127.0.0.1:5000:5000 registry:2
```

2. **OpenSandbox server** — `$LOCAL/opensandbox/sandbox.toml`:

```toml
[server]
host = "127.0.0.1"
port = 8080
max_sandbox_timeout_seconds = 86400

[proxy]
resolve_internal = true

[runtime]
type = "docker"
execd_image = "opensandbox/execd:release-1.1.1"

[docker]
network_mode = "bridge"
publish_host = "127.0.0.1"
port_range_min = 40000
port_range_max = 41000

[ingress]
mode = "direct"

[egress]
image = "opensandbox/egress:release-1.1.1"
mode = "dns+nft"

[storage]
allowed_host_paths = ["/path/to/flotilla-local/shared"]   # = $LOCAL/shared

[store]
type = "sqlite"
path = "/var/lib/opensandbox/opensandbox.db"
```

```sh
openssl rand -hex 32 > api_key && chmod 600 api_key
docker run -d --name flotilla-opensandbox --network host \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$LOCAL/opensandbox/sandbox.toml:/etc/opensandbox/config.toml:ro" \
  -v "$LOCAL/shared:$LOCAL/shared" \
  -v flotilla-opensandbox-state:/var/lib/opensandbox \
  -e OPENSANDBOX_SERVER_API_KEY="$(cat api_key)" \
  opensandbox/server:release-1.1.1
until curl -sf http://127.0.0.1:8080/health; do sleep 1; done
export FLOTILLA_OPENSANDBOX_CREDENTIAL="$(cat "$LOCAL/api_key")"
```

3. **Storage image**:

```sh
python -c 'from flotilla.storage_build import StorageBuildOptions, build_storage_image
build_storage_image(StorageBuildOptions(image="localhost:5000/flotilla/storage:local"))'
docker push localhost:5000/flotilla/storage:local
```

Record the pushed remote manifest digest, not a local image ID.

4. **Platform file** — find Docker's bridge subnet (`docker network inspect bridge --format '{{(index .IPAM.Config
   0).Subnet}} {{(index .IPAM.Config 0).Gateway}}'`, usually `172.17.0.0/16 172.17.0.1`) and write
   `$LOCAL/platform.toml`:

```toml
backend = "opensandbox"

[opensandbox]
endpoint = "http://127.0.0.1:8080"
credential_env = "FLOTILLA_OPENSANDBOX_CREDENTIAL"

[opensandbox.network]
link = "cidr"
sandbox_cidrs = ["172.17.0.0/16"]
platform_cidrs = ["172.17.0.1/32"]

[storage]
volumes = "host"
host_path = "/path/to/flotilla-local/shared"

[storage.sandbox]
image = "localhost:5000/flotilla/storage@sha256:REPLACE_WITH_STORAGE_DIGEST"

[platform]
list_visibility_s = 30.0
```

5. **Run** — create the [README](README.md#example) task, then:

```sh
flotilla validate --config "$LOCAL/platform.toml" ./task
python example.py   # PONG
```

Cleanup: a client deletes what it created on normal exit; `flotilla gc --config "$LOCAL/platform.toml"` collects a
crashed client's leftovers. To remove the deployment itself: `docker rm -f flotilla-opensandbox flotilla-registry`,
`docker volume rm flotilla-opensandbox-state`, then remove `$LOCAL` (sandboxes create root-owned files under
`shared/`).

What it does not provide: inbound isolation between containers on the Docker bridge; verified exec authentication
(execd ports are published on the host); verified egress isolation or UDP between services. For those, use a real
deployment.

Container `localhost` is not the host registry: a task image must be reachable from the sandbox network (the local
registry is published on `127.0.0.1:5000`, so pull from the host's bridge address or push to a registry the sandboxes
can reach).

## Testing an integration

Install the `testing` extra and use the public helpers in `flotilla.testing`. They run planning, the client, the
runtime and a whole run against an in-memory platform and a fake registry — no deployment, Docker or credentials:

```python
import pytest

from flotilla import Flotilla, HarnessCapabilities, PlatformConfig, RunConfig
from flotilla.testing.harness import ScriptedHarness, Write
from flotilla.testing.planning import APP
from flotilla.testing.platform import FakePlatform, SharedTree
from flotilla.testing.runtime import deployment as deployment  # pytest fixture


@pytest.mark.asyncio
async def test_episode_releases_its_environment(
    deployment: tuple[PlatformConfig, FakePlatform, SharedTree], tmp_path
) -> None:
    cfg, platform, _ = deployment
    task = tmp_path / "task"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "instruction.md").write_text("Say hello.\n")
    (task / "tests/test.sh").write_text("#!/bin/sh\nexit 0\n")
    (task / "task.toml").write_text(f'[environment]\ndocker_image = "{APP}"\n')
    harness = ScriptedHarness({"main": [Write("/tmp/hello", b"hi")]}, platform, capabilities=HarnessCapabilities())
    async with Flotilla(cfg) as client:
        verdict = await client.run(task, RunConfig("episode-1", tmp_path / "out", {"main": harness}))
    assert verdict.actors["main"].reason == "completed"
    assert platform.instances() == []
```

The `deployment` fixture plans with a fake registry, so it needs no network. `FakePlatform` lets tests inject faults
(`inject_fault`, `inject_create_then_fail`), add latency, replace the command handler (`set_exec_handler`) and lose
background processes. It is a test double, not a backend or an isolation boundary, and deliberately fails on
operations it does not model. `flotilla.testing.task` drives a real task environment — `write_task`, `prepared_source`,
`TaskHarness` install the in-sandbox file tree and the grading command — so an episode's open, transfer and grade run
end to end with no platform, registry or network.

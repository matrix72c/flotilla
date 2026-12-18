# Flotilla design

[English](DESIGN.md) | [中文](DESIGN_zh.md)

This document describes Flotilla's present design: what it solves, what contracts it works to, and why the trade-offs
are what they are. Field values, the behavior of each Compose field and each backend's mechanics are in
[REFERENCE.md](REFERENCE.md); installation and the smallest working usage are in [README.md](README.md). The document
describes the code as it is now; Git carries the history of changes.

| Chapter | Contents |
|---|---|
| 1 | Positioning and boundaries |
| 2 | The task protocol |
| 3 | The platform contract |
| 4 | Storage |
| 5 | Task parsing and planning |
| 6 | A trial |
| 7 | The runtime and the configuration layers |
| 8 | Platform facts and validation |
| 9 | The public interface, layers and integration |
| 10 | Testing and validation |
| 11 | Adding a backend |

## Terminology

| Term | Meaning |
|---|---|
| Task | One directory: `task.toml`, `environment/`, `instruction.md`, `tests/` |
| Service | One service in Compose; one service corresponds to one instance. An Actor runs in one service, and the other services are sidecars |
| Instance | One service's sandbox or container |
| Group | The set of instances opened from one plan, one per service; also called an environment |
| Trial | One task's whole course from planning to `Reward`, which Harbor calls a trial; it has one run group, and in `separate` mode also a grading group |
| Plan | A group's planning result: each service's image, resources, mounts, uploads, network and dependencies |
| Shared volume | A directory provided by storage within one group and mounted into instances |
| Upload | A file or directory tree the client writes straight into an instance (a single-file source, a read-only bind, a secret, a config) |
| launch | One Flotilla client from construction to close; every resource it creates carries its identity |
| Actor | The role that runs one agent process in a service |
| harness | The object the caller provides that drives one Actor's agent process |
| Storage sandbox | An instance the storage driver creates temporarily to perform one file operation on platform storage, deleted as soon as the operation is done |
| Placeholder process | The instance's own main process: when neither the image nor Compose gives a command it is an empty process that stays running; execution-and-file backends also carry the instance's lifetime with it |
| Toolkit | The BusyBox, command wrapper and `FileRoot` implementation shared by execution-and-file backends (`flotilla.platform.toolkit`) |
| Deployment file | The platform file, written by whoever operates the deployment (7.3) |
| Run config | The configuration a caller gives one trial, `task.toml`-shaped (2.5) |
| Dataset | A set of task directories; ordinary files, not a deployment concept |

## Chapter 1 Positioning and boundaries

### 1.1 What Flotilla is

Flotilla is an independent implementation of the Harbor task protocol, and also implements the extensions this
protocol adds on top of it.

- "Independent implementation" means: Flotilla implements the fields and semantics the Harbor protocol defines itself;
  the runner's internal model, code and dependencies do not come from Harbor. Harbor is protocol text, not a
  dependency.
- "Extensions" means: multiple Actors, Skills delivered with the task package, and the three host scripts
  `tests/setup.py` / `collect.py` / `verify.py` (Chapter 2).
- The target platforms include sandbox platforms that offer only single containers and no docker daemon: one Compose
  service is one independent instance, Flotilla wires up the connections between services itself, and nothing depends
  on DinD.

### 1.2 The relationship with Harbor

- **Format-compatible only, no code dependency.** Flotilla does not import the harbor package; Harbor's model is
  defined in Flotilla's own types, with field names, semantics and defaults aligned with Harbor.
- **Harbor's code may be copied.** Both are Apache-2.0. Keeping the copyright notice, the license and file headers,
  Harbor's implementation may be copied over and rewritten.
- **How far compatibility goes is expressed by the field enumeration.** Chapter 2 lists support field by field. If
  Harbor changes the protocol later, the enumeration table is what each change is assessed against; there is no promise
  to follow.
- **`schema_version` is not validated.** It will be introduced once a real breaking change appears.
- **No Harbor backend adapter.** Flotilla does not serve as Harbor's environment backend.

### 1.3 The relationship with voyager

- Flotilla owns one task's lifecycle from end to end: parsing, building the environment, running Actors, collecting
  evidence, grading, cleanup.
- Voyager owns task distribution: where tasks come from, when they run, which episode runs which task, and how results
  flow back.
- Platform dialect (for example `platform.toml`) belongs to Flotilla's deployment file, not to the task protocol.

### 1.4 Supported backends

Multiple backends are the goal. The fixed shape: **one Compose service corresponds to one instance** (a sandbox or a
container), and it does not change with the backend.

- **OpenSandbox family**: today's production backend; this version gets it into shape first.
- **Docker**: a local or single-machine Docker, one container per service. Implementation details are discussed later.
- **e2b**: a cloud sandbox. There is no networking between sandboxes, so a multi-service task is refused at admission
  as a platform gap.

core owns orchestration between services; the backend owns making the semantics of a single instance hold
(Chapter 3).

### 1.5 Input and output

Flotilla's interface for one trial is a single input and a single output:

- **Input**: a task directory plus a run config. The run config is `task.toml`-shaped (2.5) and carries run-level
  fields on top: the run identity, the output directory, the harness each Actor is bound to (a code object), and
  `params`. The deployment file is given when the client is constructed and is not part of the run config (7.3).
- **Output**: one `Reward` object.

```text
Reward
  status        scored | infra | invalid
  rewards       only when scored: the task's named rewards
  by_actor      only when scored: each Actor's rewards
  evidence      only when scored: the evidence grading cites
  failure       when not scored: phase, origin, reason, retryable
  actors        how each Actor ended and how long it took
  durations     how long each script phase that ran took (setup, collect, verify)
```

- **No score is not a zero.** `infra` / `invalid` have no `rewards`; the caller can only discard or rerun.
- `verdict.json` is the on-disk form of `Reward`, kept as a side effect in the output directory rather than being the
  primary interface. It carries `status`, every Actor that ended, `rewards`/`by_actor`/`evidence` when
  `scored`, `phase`/`origin`/`reason` when not (`infra` also has `retryable`), `durations`, and the `config` and
  `timeout_multiplier` the run config wrote; empty keys are omitted.
- The output directory's layout:

```text
<output_dir>/
  verdict.json
  actor/<Actor>/     # the harness's own files; it decides
  artifacts/         # evidence collected; manifest.json lists each entry
  verifier/          # built-in grading output (test-stdout.txt, reward.txt or reward.json)
```

### 1.6 What it does not do

- It does not build images. An image must already be published; `build:` and Dockerfile builds are not supported.
- It does not schedule or queue. A retry is only a `retryable` mark; whether to retry is the caller's decision.
- It does no cross-trial statistics (pass@k, Elo and the like) and no training.
- Multi-step tasks (`[[steps]]`, `steps/`, `multi_step_reward_strategy`) are not supported yet.
- It does not support Compose semantics that break isolation between services (a shared pid / ipc namespace,
  `network_mode: service:*` and the like), nor constructs that share state across trials (`external` networks and
  volumes) (Chapter 5).
- Beyond that, Harbor and Compose fields should in principle all be expressible; where the platform lacks something it
  is reported as a "platform capability gap", not treated as a task error.

## Chapter 2 The task protocol

### 2.1 The task package

On the basis of Harbor's task directory:

```text
task/
  task.toml
  instruction.md
  environment/        # docker-compose.yaml and the files it needs
  tests/              # test.sh etc.; Harbor's grading entry
  solution/           # reference solution
  trajectory.json     # optional: a replayed trajectory
```

The extensions do not change the shape of this tree; they only add optional files and fields (2.3).

### 2.2 Harbor field support enumeration

Categories: **Supported** = implemented and in effect; **Platform-dependent** = in effect if the platform can express
it, otherwise reported as a platform gap; **Unsupported** = explicitly refused.

#### Top-level `task.toml`

| Field | Support | Notes |
|---|---|---|
| `schema_version` | Supported (not validated) | Read; nothing is refused on its basis |
| `task` (name/version/description/authors/keywords) | Supported | Metadata |
| `metadata`, `source` | Supported | Passed through |
| `artifacts` | Supported | Mutually exclusive with `tests/collect.py` |
| `[[steps]]`, `multi_step_reward_strategy`, `steps/` | Unsupported | Multi-step tasks, not supported yet |
| `trajectory.json` | Supported | Trajectory replay: handed to the harness as an Actor's initial conversation context. The harness declares whether it accepts one; there is no planning-time check that it matches, and a mismatch fails naturally where the Actor is started |
| `solution/` | Supported | Run by the built-in Oracle harness (2.7) |

#### `[environment]`

| Field | Support | Notes |
|---|---|---|
| `docker_image` | Supported | A published image, pinned to its digest at planning |
| `build_timeout_sec` | Supported | The environment's startup budget |
| `cpus`, `memory_mb` | Supported | The main service's resources |
| `storage_mb` | Platform-dependent | |
| `gpus`, `gpu_types`, `tpu` | Platform-dependent | |
| `os` | Platform-dependent | |
| `env`, `workdir`, `healthcheck` | Supported | `env` supports `${VAR}` interpolation |
| `mcp_servers` | Supported | Delivered by the harness; planning refuses when the harness declares it does not support them |
| `skills_dir` | Supported | Works together with the extension field `skills` |
| `allow_internet`, `network_mode`, `allowed_hosts` | Platform-dependent | `allowlist` needs the platform's per-destination allow capability |

#### `[agent]`

| Field | Support | Notes |
|---|---|---|
| `timeout_sec` | Supported | Enforced by the flow; a timeout is graded as usual (6.8) |
| `user` | Supported | Resolved inside the service to uid:gid |
| `network_mode`, `allowed_hosts` | Platform-dependent | The network policy of the execution phase |

#### `[verifier]`

| Field | Support | Notes |
|---|---|---|
| `timeout_sec` | Supported | A phase without its own setting uses this budget |
| `env`, `user` | Supported | |
| `environment_mode` (`shared`/`separate`) | Supported | |
| `environment` | Supported | A separate grading environment |
| `collect` | Supported | Harbor's collect hook |
| `network_mode`, `allowed_hosts` | Platform-dependent | The network policy of the grading phase |

### 2.3 This protocol's extensions

| Extension | Contents |
|---|---|
| `[[actors]]` | Each Actor declares `name`, `service`, `instruction`, `env`, `user`, `workdir`, `mcp_servers`, `skills_dir`, `skills`, `timeout_sec`. At most one Actor per service |
| `skills` | Skill directories delivered with the task package, uploaded to the Actor's `skills_dir` before it starts |
| `[verifier].setup_timeout_sec`, `[verifier].collect_timeout_sec` | The budgets for `setup.py` and for collection respectively, each defaulting to `[verifier].timeout_sec`; grading itself still uses `[verifier].timeout_sec` |
| `[environment.services.<name>]` | Per-service resources; the fields have the same names as in `[environment]` (`cpus`, `memory_mb`, and the platform-dependent `storage_mb`, `gpus` and so on) |
| `tests/setup.py` | Runs on the host before the Actors start, preparing this trial's input |
| `tests/collect.py` | Runs on the host after every Actor has stopped, collecting evidence from each service into `artifacts/` |
| `tests/verify.py` | Runs on the host, reads the evidence and gives a reward; when present, `test.sh` does not run |

Extensions are written only when used: a task that uses nothing but Harbor fields is a valid task.

### 2.4 Normalization

A Harbor task that writes no `[[actors]]` is normalized at planning into one Actor named `main` in the `main`
service, and the Actor fields of `[agent]` and `[environment]` are folded into it. From then on there is only one
model internally.

### 2.5 The run config: one configuration interface

The run config and `task.toml` use **the same field shape**. A field the run config writes overrides the task's field
of the same name; a field it does not write leaves the task's in place. It is "another source of the same
configuration", not a set of one-off overrides.

- One purpose is a single fallback: when a task's configuration is unreliable, or the platform has special rules,
  the uniform configuration is written in this one place.
- Run-level fields (the task path, the run identity, the output directory, the harness bindings, `params`) sit
  alongside the task fields and are not part of `task.toml`'s shape.
- Per-service resources are overridden through `[environment.services.<name>]` (2.3).
- `${VAR}` interpolation and the timeout multiplier also enter through this interface; which fields they apply to is
  written in each field's description.

### 2.6 The scripts' trust boundary

`setup.py`, `collect.py` and `verify.py` execute as Python inside the caller's process, with the caller process's own
privileges. That is the accepted boundary: task packages are trusted, and the runner does not isolate them in a
process.

### 2.7 Oracle

`solution/` is run by a built-in Oracle harness: `solve.sh` is treated as a silent Actor and executed in the service it
corresponds to; collection and grading are then reused unchanged. No separate execution path is opened.

## Chapter 3 The platform contract

### 3.1 Principles

1. **The platform contract is defined by semantics and guaranteed by the backend.** core says "what is needed", not
   "how to do it on some platform". The criterion: a semantic that Docker can implement with a native facility
   should not be assembled by core out of lower-level primitives.
2. **core compensates for no specific platform's defects.** Retry windows, channel flakiness, privilege quirks and
   resource floors all live in the backend. A platform's name, path or number appearing in core is a leak.
3. **Implementation shared by like backends goes in the backend toolkit, not in core.** OpenSandbox and e2b are both
   execution-and-file platforms and can share one toolkit that implements file trees, owners and permissions with
   commands; the Docker backend does not use it.
4. **Capabilities are declared by the backend, not measured.** `Capabilities` only describes whether the backend's
   request surface can express a given construct (Chapter 8).
5. **One service, one instance.** The backend provides the semantics of a single instance; orchestration between
   services is in core.
6. **The failure domain is one trial.** There is no long-lived instance shared across trials (a management sandbox
   shared by a whole training run, say): an instance going wrong can at most fail the trial it belongs to.

### 3.2 How core and the backend divide the work

| core is responsible for | The backend is responsible for |
|---|---|
| The order and conditions of `depends_on`, and judging a healthcheck | Creating, starting, stopping and deleting one instance |
| Deciding from the plan who may write each mount | Making a mount writable for the declared identities |
| Deciding which files go into which instance | Putting a file tree into an instance with its owners, and taking it out |
| Deciding which services are on one network and what they are called | Making instances on one network reachable by name |
| Labels, reconciliation, when to renew, GC | The platform's own retries, rate limiting and flakiness absorption |
| The semantics of security options and resources | Translating them into platform fields |

### 3.3 Protocols

Four protocols: files, instance lifecycle, execution and network; mount descriptions go to the backend with
`create`. Shared conventions:

- **A `handle` must be reconstructible from the instance identity alone.** When a create response is lost, core gets
  the identity by `list`ing by label, and must afterwards still be able to address, interconnect and execute.
- **Labels are the only means of reconciliation**: launch, group, service, task, role.
- **The semantics of readiness are guaranteed by the backend.** The protocol has no separate "channel liveness
  probe": while an instance is `created` the file channel works, and while it is `running` the execution channel
  works too. An execution timeout must mean "the command did not finish within its budget", never "the channel is
  briefly unreachable".

#### 3.3.1 Files

An instance's filesystem and storage (Chapter 4) use **one interface**, `FileRoot`: the backend gives each instance a
`FileRoot` rooted at `/`, and a storage driver gives a `FileRoot` rooted at the storage root. core, flow and the
grading SDK use nothing else.

| Operation | Semantics |
|---|---|
| `stat(path)` | Kind (file/directory/link/absent), permission bits, owner, size |
| `read(path)` / `write(path, data, mode, owner)` | Read or write one file |
| `mkdir(path, mode, owner)` | Create a directory, with any missing parents |
| `put_tree(source, path, owner)` | Put one local file or directory tree at `path`, keeping permission bits, owned by `owner` |
| `get_tree(path, target, exclude)` | Fetch the tree under `path` to the local `target`; `exclude` is a glob over relative paths |
| `remove(path)`, `list(path)` | Remove; list the direct children |

The backend must guarantee:

1. **docker cp semantics.** Operations run with root privileges and what they produce is owned by the `owner` the
   caller gave; they do not depend on the instance process's identity or capabilities (`cap_drop` does not affect
   file operations).
2. **No dependency on tools in the image.** It holds on distroless images too.
3. **Available before the main process starts.** Files can be placed as soon as the instance exists, with the main
   process not yet started.
4. **The view is the instance's complete view.** Writing into a mount point writes into the volume.
5. **"Absent" and "unreachable" are distinguishable.** A path that does not exist is a definite result; a channel
   failure is a different error. The first can be graded 0; the second cannot be graded.
6. **Tree rules.** Putting in: only regular files and directories are accepted. Uploads and `flotilla validate` check
   the trees they transfer. Taking out: Harbor's rules apply — a symlink inside the tree stays a link,
   links pointing outside the tree and special files are skipped one by one and recorded, and setuid/setgid bits are
   cleared; one bad entry does not fail the whole tree.
7. **Size limits are a capability.** The limit on a single file and on one transfer is declared by the backend in
   `Capabilities`; core hard-codes none.
8. After a failed write the target's state is uncertain and the caller treats it as `infra`; a success is complete.

Identity resolution needs no protocol method: core `read`s the instance's `/etc/passwd` and `/etc/group` and
resolves `user` (a name or a number, optionally with a group) to `uid:gid` by Docker's rules. Both the Compose
`user` and the Actor `user` are resolved this way.

#### 3.3.2 Instance lifecycle

An instance is one service's container, with Docker's container lifecycle:

```text
create ──► created ──start──► running ──(main process exits)──► exited(code)
              │                  │                          │
              └──────────────────┴──────── delete ──────────┴──► gone
```

| Operation | Semantics |
|---|---|
| `create(spec) -> handle` | The instance exists and its filesystem is readable and writable, **with the main process not running**. `spec` holds the image, resources, mounts (with their writable identities), the network it is on, security options, devices, labels, TTL, and the main process's definition (argv, env, user, cwd, `stop_signal`, `stop_grace_period`, restart policy) |
| `start(handle)` | Start the main process |
| `state(handle)` / `list(labels)` | `created`, `running`, `exited(code)`, `gone`, with the reason the platform gives |
| `logs(handle, nbytes)` | The end of the main process's combined output |
| `stop(handle)` | Stop the main process with `stop_signal`, killing it after `stop_grace_period` |
| `delete(handle)` | Delete the instance |
| `renew(handle, until)` | Renew; a no-op on a backend without TTL |

The backend must guarantee:

1. **File operations work at `created`** (3.3.1, item 3). core's order is create → place files → interconnect →
   start in dependency order (3.5).
2. **The main process is the service's main process.** Its exit code, output and stop signals mean what they mean in
   Docker; how the backend implements it (a native container process, or a background process inside a sandbox) is
   the backend's internal business.
3. **`state` reflects the main process truthfully.** When the main process is lost (the platform's exec daemon
   restarts, say), report `gone` or an `exited` with a reason; do not leave core to infer it.
4. **The main process's env is not echoed back by the platform's query interface.** Where the platform's query
   interface echoes its create arguments verbatim, the backend itself decides when and how env is given to the
   platform.
5. **The restart policy is a capability.** A backend that declares it restarts the main process by Compose's rules;
   where it is not supported, core still accepts the task, and if the main process exits in a way Docker would
   restart, the trial is voided (`infra`, `origin = platform`).

Every instance has a main process: when neither the image nor Compose gives a command, the main process is an empty
process that stays running.

Executing other commands inside a running instance (a healthcheck, a task script, an Actor's agent process) belongs
to `Execution`, not to the lifecycle.

#### 3.3.3 Execution

Executing commands other than the main process inside a running instance: healthchecks, `collect` hooks, a task
script's commands, an Actor's agent process.

| Operation | Semantics |
|---|---|
| `exec(handle, spec) -> Result` | Foreground execution, waiting for it to end; `Result` is the exit code, stdout, stderr and whether it timed out |
| `spawn(handle, spec) -> pid` | Start in the background, returning at once |
| `status(handle, pid)` | `running`, `exited(code, reason)`, `lost` |
| `output(handle, pid, nbytes)` | The end of a background process's combined output, for diagnostics only |
| `stop(handle, pid, timeout)` | Stop it, returning only once the stop is confirmed |

`spec` is argv, the complete env, uid:gid and cwd, plus a timeout for foreground calls.

The backend must guarantee:

1. **env is exactly the one given.** core passes the complete env (the image's ENV, Compose's and this trial's
   variables merged), and the backend mixes in none of the platform's own variables.
2. **A timeout is the command's result.** When a foreground call passes its timeout, the backend kills it and returns
   `timed_out`; this is not a channel failure, and a healthcheck records it as one failed attempt.
3. **Every failure falls into exactly one of three classes:**
   - *refused before sending*: definitely nothing ran (busy, rate limited, quota), so core may send again;
   - *outcome unknown*: it may already have run. core does not replay it and does not grade from it; the environment
     is voided;
   - *outcome known*: a `Result` comes back.
4. **A stop is confirmed.** `stop` returning means the process has exited; when that cannot be confirmed it raises,
   and core voids the environment. Cancelling a foreground call likewise confirms the stop before returning.
5. **A stop covers the whole process tree.** Timeout, `stop` and cancellation act on the command and every process it
   forked. A background process that escaped the process group is not covered: `shared` grading already tolerates
   what an Actor's leftover processes do to the scene, and a task that needs a clean scene uses `separate`, where the
   Actor's services are deleted entirely before collection.
6. **A missing record reports `lost`.** When the backend has lost a process record it says so, and core declares the
   environment lost.
7. Platform limits on one command's length, on output size and the like are absorbed by the backend (chunking,
   truncating with a mark) or declared in `Capabilities`.

#### 3.3.4 Network

The network splits into two independent matters: how services reach each other (inside the group), and how an
instance reaches the outside (outside the group).

| Operation | Semantics |
|---|---|
| `connect(members, networks)` | `networks` are the Compose networks: each network's members, and the name-to-service mapping (service name, aliases, `hostname`, `container_name`), plus each member's `extra_hosts` |
| `set_egress(handle, policy)` | `policy` is `none`, `any`, or `allowlist(hosts, CIDRs)` |

After `connect`, the backend must guarantee:

1. **Members on one network reach each other**, on every TCP port; UDP by capability.
2. **Names resolve between them**: a member resolves the names declared on the network to the others, and only to
   services it shares a network with; `extra_hosts` take effect as declared. Whether `/etc/hosts`, DNS or something
   else is used is the backend's internal business.
3. **Different networks do not reach each other**; a member on no network (`network_mode: none`) has neither inbound
   nor outbound.
4. All of it is done before the main process starts (3.3.2's order).

The semantics of `set_egress`:

5. **It applies to one instance, and applies when it returns.**
6. **It switches both ways**: narrowing and widening must both be supported, because the agent phase's and the
   grading phase's policies can differ (5.6). A backend that can narrow but not widen declares it in `Capabilities`;
   a task that needs widening is refused at admission rather than silently taking no effect.
7. How strong `none` isolation is (whether the cluster DNS is still reachable, say) is the platform's responsibility;
   Flotilla does not verify it (Chapter 8).

core decides each instance's policy in each phase: a service only on `internal` networks, or with
`network_mode: none`, is always `none`; every other uses that phase's task policy.

#### 3.3.5 Mounts

A mount description (`MountSpec`) goes to the backend with `create`:

| Field | Meaning |
|---|---|
| `storage`, `key` | Which directory in which storage (Chapter 4) |
| `target` | The mount point in the instance |
| `read_only` | Read-only |
| `writers` | Every identity that writes this volume (a set of `uid:gid`), counted across all the services that mount it |

The backend must guarantee that when the main process starts, every identity in `writers` can read and write all the
content already in the volume and can create entries in it. The mount point's owner, the privileged runtime's
user-namespace mapping and the default owner of a directory the platform creates automatically are all the backend's
to handle.

The volume's content: a volume that must be seeded from the task directory is written by core through
`Storage.files.put_tree` before any instance is created; an empty volume is not seeded. core does not deal with
ownership: the guarantee above covers what was seeded in.

A tmpfs mount keeps its present shape (size, permission bits, owner), by capability.

### 3.4 The capability table

Planning and admission judge by `Capabilities` alone and never branch on a backend's name; the judgement sits in one
place, shared by `run` and `validate` (9.1's `plan`). A missing capability is a platform gap (`origin = platform`); a
break in isolation is a task error (`origin = task`). The numbers a request needs (label length, TTL cap, list
visibility delay, the member limit of one group) are not capabilities; they are in the deployment file (8.2).

Capabilities are grouped by semantics, and each one asks whether the backend can honor a given task construct:

| Group | Capabilities |
|---|---|
| Lifecycle | The restart policy |
| Files | The limits on a single file and on one transfer |
| Network | Interconnecting instances; UDP; per-network isolation; the egress forms (`none`/`any`/`allowlist`); whether egress can be widened |
| Mounts | Shared volumes; copying a named volume's initial content from the image; tmpfs; read-only root; `shm_size` |
| Security | `cap_add`/`cap_drop`; `no-new-privileges`, `seccomp`; `group_add`; `ulimits`; `pids_limit`; `privileged`; each device (`fuse`, `kvm`, `tun`) declared separately |
| Process and identity | A non-root image `USER`; `hostname` changing `gethostname()` |
| Resources | GPU; `storage_mb`; `os` |
| The rest of Compose | Namespaced `sysctls`; `dns*`; static IPs; `memswap_limit` |

Combination limits between capabilities (no read-only root on some backend's privileged runtime, say) are declared by
the backend too, not written into core. Capabilities serve only to refuse a construct the backend **definitely**
cannot express; anything uncertain is simply tried (Chapter 8).

### 3.5 The order in which one group of services is built

| Step | What it does | Call |
|---|---|---|
| 0 Admission | Check the whole plan against `Capabilities` (part of planning) | none |
| 1 Seeding | Shared volumes that need content are written from the task directory into storage | `Storage.files.put_tree` |
| 2 Create instances | Every service is `create`d in parallel, with mounts (including `writers`), the initial egress policy and the main process's definition | `create` |
| 3 Place files | Task files are uploaded into each instance | The instance's `FileRoot.put_tree` / `write` |
| 4 Interconnect | With several instances, networks and name resolution are established | `connect` |
| 5 Start | `start` one by one under `depends_on`'s conditions; a healthcheck is judged with `exec`; `service_completed_successfully` looks at `state` | `start`, `exec`, `state` |
| 6 Running | Renew; monitor the main process with `state`; change egress at a phase switch | `renew`, `state`, `set_egress` |

Steps 1–5 share one budget, the task's `build_timeout_sec` (6.5); exceeding it is `infra`, `origin = platform`,
retryable. The policy for recreating after a failed create is the backend's.

### 3.6 Teardown and collection

- **release**: stop processes first, then delete instances, confirming each deletion by label; an unconfirmed
  deletion is a `CleanupError`.
- **GC**: two observations `gc_window` apart. A unit or storage sandbox labelled with the launch in either
  observation keeps it alive. GC's own storage sandbox has no launch label. A failed list abandons the round;
  only two empty observations allow collection of the directory.
- **Reconciliation**: a timed-out create response is not a failed create; the instance is found again by its labels.

## Chapter 4 Storage

### 4.1 The problem

Storage may be local, may be shared storage only the platform can mount and the host cannot reach, and may someday be
object storage. The framework does two kinds of thing with it:

- **Mounting**: mounting a directory in storage into an instance (a shared volume, a read-only input).
- **File operations**: creating directories, writing with an owner, reading, listing, removing (seeding a shared
  volume, GC collecting a launch directory).

"Whether the host can reach it directly" is a fact about one kind of storage, not a concept in the framework.

### 4.2 The abstraction

```text
Storage
  name
  mountable: bool            # whether it can be mounted into an instance
  files: FileRoot            # file operations; keys relative to the storage root
  mount(key, target, read_only, writers) -> MountSpec
```

- `FileRoot` is the same interface instances use (3.3.1). A key is relative to the storage's root, and `""` is the
  root itself.
- `MountSpec` is the mount description handed to the platform's `create`; the backend translates it into the
  platform's mount fields.
- How file operations are carried out is the driver's internal implementation, invisible to core.
- "Whether the host can reach it" is not exposed to callers. collect fetches evidence through the instance's file
  channel.

This version does filesystem kinds only:

| driver | Mount | File operations |
|---|---|---|
| A local directory | Mountable when the backend supports binds | The host reads and writes directly |
| Platform shared storage (OpenSandbox's host path / PVC) | Mountable | The driver's internal implementation (the host cannot reach it) |

Object storage has a place reserved in `mountable` only; it is not implemented in this version.

### 4.3 Configuration

- One writable **work storage**: one directory per launch, with shared volumes under it; GC collects only here.
- Some number of **read-only input storages**: read-only content someone else provides (an Agent runtime layer,
  say); mounted only, never written, cleaned or collected.
- Each storage's configuration describes itself only; what a driver needs to perform file operations (image,
  resources, TTL) belongs to that driver's configuration.

### 4.4 Shared volumes

- A volume that needs content is seeded through `Storage.files` before any instance is created (3.3.5); core works
  each volume's `writers` out from the plan and writes them into the mount description, and the backend and the
  storage driver guarantee they can all read and write it.

### 4.5 Who performs storage operations

| Operation | When | Through |
|---|---|---|
| A volume mount point's owner and writability | When each group's instances are created | The backend (3.3.5) |
| Seeding a volume's content | Before instances are created | The storage driver |
| GC's file operations | Infrequent, off the run path | The storage driver |

How the driver completes these operations (reading and writing from the host directly, or borrowing a platform
instance) is its implementation choice, bound by 3.1 item 6: it may not depend on a long-lived instance shared
across trials.

## Chapter 5 Task parsing and planning

### 5.1 Principles

- **Offline, stateless, deterministic.** Planning reads only the task directory, the run config and each image's
  config in the registry. It creates no instance, writes nothing and reads no host process environment. One input
  yields one plan on any host.
- **Semantics aligned with Docker Compose.** Each field either behaves as Docker does, or is explicitly refused, or
  is recorded as "equivalent" with the difference written down; nothing is approximated quietly.
- **Platform-agnostic.** Parsing does not know which backend there is. Backend limits are judged only through
  `Capabilities`, at admission.

### 5.2 Field categories

| Category | Meaning | Reported when | origin |
|---|---|---|---|
| Supported | Agrees with Docker | — | — |
| Equivalent | Accepted; no effect, or a written-down approximation | Records a note | — |
| Platform-dependent | The semantics hold; it depends on whether the platform has the capability | Admission | `platform` |
| Unimplemented | Flotilla's own work, not done yet; a to-do, not a design refusal | Parsing | `flow` |
| Unsupported | Out of scope (building images), breaking isolation (shared pid/ipc and the like), or sharing state across trials (`external` networks/volumes) | Parsing | `task` |

Those three are the only reasons for "unsupported". Every other field's end state is
"supported / equivalent / platform-dependent".

### 5.3 Reading a task

- Read `task.toml`, `environment/docker-compose.yaml`, `environment/.env` and the `env_file`s a service declares;
  only these kinds, and all confined to the task directory.
- Without a Compose file, a project with only `main` is synthesized, its image taken from `[environment].docker_image`.
  With one, `main` stays running by default and the task's Compose is merged on top.
- Interpolation: `$VAR`, `${VAR}`, `${VAR:-d}`, `${VAR-d}`, `${VAR:+a}`, `${VAR+a}` and `$$`. Values come from
  `.env`, `CONTEXT_DIR` and the run config's `params`. Unset variables without defaults become empty strings;
  one note per Compose file lists their names. A `$` in an env file value is refused.
- An image tag is pinned to its digest through the registry, and entrypoint, cmd, workdir, healthcheck and user are
  read from the image config.

### 5.4 Service fields

The table below is the summary of categories; each field's actual behavior, accepted forms and known differences from
Docker are in [REFERENCE](REFERENCE.md#compose-support).

| Field | Category | Notes |
|---|---|---|
| `image`, `command`, `entrypoint`, `environment`, `env_file`, `working_dir`, `user`, `stop_signal`, `stop_grace_period`, `depends_on`, `healthcheck`, `volumes`, `secrets`, `configs`, `networks`, `links`, `volumes_from`, `extra_hosts`, `cpus`/`mem_limit`/`deploy.resources.limits` | Supported | |
| `ports`, `expose`, `init`, `labels`, `logging`, `pull_policy`, `domainname` | Equivalent | Services on one network reach each other on every port |
| `platform` | Equivalent | Only checked for platform agreement with the image digest |
| `tty`, `stdin_open` | Ignored | `true` adds a note because no terminal is attached |
| `tmpfs`, `shm_size`, `read_only`, `cap_*`, `security_opt`, `group_add`, `ulimits`, `pids_limit`, `devices`, `privileged`, UDP ports, `restart`, `hostname`, `dns`, `dns_search`, `dns_opt`, `memswap_limit`, static IPs, a top-level volume's driver options, a non-default `ipam`, copying a named volume's initial content from the image | Platform-dependent | |
| The namespaced keys among `sysctls` (`net.*`, `kernel.shm*`, `fs.mqueue.*`) | Platform-dependent | |
| The remaining `sysctls` keys | Unsupported | Breaks isolation: they affect the host |
| `scale`, `profiles`, `extends`, top-level `include`, `!reset`/`!override`, changing only a healthcheck's timing parameters while keeping the image's test | Unimplemented | To do |
| `build` | Unsupported | Out of scope |
| `pid`, `ipc`, `userns_mode`, `cgroup`, `network_mode: service:*/container:*/host` | Unsupported | Breaks isolation |
| Top-level `external` networks and volumes, `volumes_from: container:` | Unsupported | Shared across trials |

### 5.5 Files: upload or shared storage

Files in a task are read on the client; wherever an upload will do, upload, and use a shared volume only when live
sharing is needed:

| Case | Route |
|---|---|
| A single-file source (secrets and configs included) | One upload into each instance that references it |
| A bind with exactly one reference, or whose references are all read-only | One upload per instance |
| A writable bind referenced by several services | A shared volume, seeded from the task directory and mounted into each referencing service |
| A volume referenced by a read-only-root service | A shared volume (the root cannot be written, so it cannot take an upload) |
| A named volume with a single writable-root reference | An empty directory inside the instance; no shared volume |
| A named volume with several references, or a read-only-root reference | A shared volume, empty |

Hidden tests do not enter the agent environment; they are brought into the grading environment only at the grading
phase.

### 5.6 Network

- A Compose network goes to `connect` as it is (3.3.4): services on one network reach each other by service name,
  aliases, `hostname` and `container_name`.
- Egress: a service on any non-`internal` network egresses under its phase's policy; a service only on `internal`
  networks, or with `network_mode: none`, does not egress.
- The phase policy: the agent phase uses `[agent].network_mode` (defaulting to `[environment]`), the grading phase
  `[verifier].network_mode`; the values `public`, `no-network` and `allowlist` correspond to `set_egress`'s `any`,
  `none` and `allowlist` before platform limits and run-specific additions (7.3). The flow switches between phases.
- When the backend cannot express `allowlist`, the task is refused at admission as a platform gap.

### 5.7 The shape of a plan

```text
Plan
  task, task_dir
  units: service name -> Unit
    image(digest), resources, mounts (with the writable identities), tmpfs, security, devices, privileged, readonly_rootfs
    context(env, uid, gid, cwd), command, healthcheck, restart
    uploads, udp_ports, extra_hosts
  agent_service
  networks: name -> (internal, members, aliases)
  depends_on: service -> dependency -> (condition, required)
  volumes: shared volumes (key, seed source, writers)
  external_units          services with egress
  external_mounts         read-only input mounts a harness asks for
```

A task graded `separate` has two plans, opened one after the other and never existing at the same time.

## Chapter 6 A trial

### 6.1 What a trial does

`run(task_dir, run_config) -> Reward`. Four phases, in a fixed order:

| Phase | Steps |
|---|---|
| Preparation | Plan → open the run group → upload Skills → `setup.py` |
| Solving | Start every Actor → wait for all of them to end |
| Grading | Collect (`collect`) → grade (`verify`); in `separate` mode the group is swapped between the two |
| Winding up | Write the `Reward` (to disk as `verdict.json`) → release |

The **run group** is the group of instances holding the task's services; in `separate` mode grading happens in the
**grading group**, which opens only after the run group has been released.

| Phase | Step | What happens | Constrained by |
|---|---|---|---|
| Preparation | 1 Plan | 6.3 | — |
| | 2 Open the run group | The runtime builds it as 3.5 says; `request_id` is this trial's identity | Opening it all shares one budget: the task's `build_timeout_sec` |
| | 3 Upload Skills | Each Actor's Skills are unpacked as root into its `skills_dir`, before the agent starts | Each command's own timeout |
| | 4 setup | The task's `tests/setup.py(ctx)` | `[verifier].setup_timeout_sec`, defaulting to `[verifier].timeout_sec` |
| Solving | 5 Start the Actors | Bind each Actor (`user` resolved to `uid:gid`, `${VAR}` filled into env and MCP), switch egress to the agent phase where needed, and start each harness | Each command's own timeout |
| | 6 Wait for the Actors to end | The harnesses run in parallel; the first to raise cancels the rest. At an Actor's `timeout_sec` the flow cancels it and confirms that the processes it started in the service are stopped, records the ending as `timeout`, and grading proceeds as usual | The Actor's `timeout_sec`, enforced by the flow |
| Grading | 7 Collect | Switch egress to the grading phase; `tests/collect.py(ctx)`, or the built-in collection's hooks and artifacts | `[verifier].collect_timeout_sec`, defaulting to `[verifier].timeout_sec` |
| | 8 Grade | In `separate` mode, release the run group first and open the grading group under the grading policy; `tests/verify.py(ctx)`, or built-in grading (in `separate` mode, first put `artifacts/` back where collection left it) | `[verifier].timeout_sec`; the grading group's `build_timeout_sec` |
| | 9 Write the result and release | Write `verdict.json`, then release each group | `runtime.close_timeout_s` |

### 6.2 Three guarantees

1. **Stop first, then collect.** Collection begins only after every Actor is confirmed stopped; if a stop cannot be
   confirmed, this trial is not graded.
2. **No score is not a zero.** An ungradable result has no `rewards`, only a status and a reason.
3. **The two groups never exist at once.** Only `artifacts/` passes between the run group and the grading group.
   Built-in collection records a missing source as `failed`. Stat, download or manifest write errors stop grading
   with retryable `Infra`, except for `shared` grading by `test.sh`, where copies are for archival only.

### 6.3 Planning

Planning is synchronous and creates no instance. It checks referenced paths without walking the task directory.
Planning errors are raised to the caller as exceptions, with no `Reward`:

- An error in the task itself (reading, fields, interpolation, Compose parsing, the plan): `origin = task`.
- A harness binding: exactly one harness per Actor, and the Skills, MCP transports and MCP headers an Actor needs are
  within the harness's capabilities: `origin = harness`.
- A run config that is itself invalid: `origin = flow`.
- A missing platform capability (admission): `origin = platform`.

Planning reads these inputs:

| Input | Shape | Role |
|---|---|---|
| The task directory | `task.toml`, `instruction.md`, `environment/`, `tests/` | The task itself |
| `params` | name → string | Fill `${VAR}`/`${VAR:-default}` in the Compose files and `env` tables, and each Actor's env and MCP |
| `config` | A `task.toml`-shaped table | Overrides the task: the fields it writes replace the fields of the same name, the fields it does not write leave the task's. Tables merge by key (`environment.services` service by service, field by field), lists of named tables merge by name, everything else is replaced whole; `actors` merge by Actor name and add or remove no Actor |
| `timeout_multiplier` | A positive number | Multiplies `[agent].timeout_sec`, each Actor's, `[verifier].timeout_sec`/`setup_timeout_sec`/`collect_timeout_sec`, each collection hook's timeout and `build_timeout_sec`; what had no cap still has none |
| `default_resources` | `cpus`, `memory_mb` | The size of a service that neither the task nor Compose sized |
| `default_network_mode` | `public`, `allowlist` or `no-network` | The network mode of a task whose `[environment]` names none (unset: Harbor's `public`) |
| `added_hosts` | Hosts | Hosts the run itself needs (a reverse proxy), added to every phase that does not reach the public network; a `no-network` phase becomes an allowlist of just these. A phase that names no mode keeps the environment's |
| `harnesses` | Actor name → harness | One per Actor; its `mounts` are mounted into the Actor's service (and into the service of the same name in the `separate` grading group) |

Planning refuses (over and above task errors such as `[[steps]]`): unknown fields; `network_mode = "allowlist"` while
the deployment cannot express it; multi-step tasks; a task with neither `tests/verify.py`, nor `tests/test.sh`, nor a
separate grading environment carrying tests; building a grading image from `tests/Dockerfile`; `tests/collect.py`
together with `artifacts` or `verifier.collect`; an Actor with no `main` service that relies on the built-in
collection/grading (they know only `main`); a harness lacking a Skill, an MCP transport or an MCP header capability
an Actor needs.

Planning's result is a `TaskDefinition`: Harbor's `TaskConfig` plus the run config and the timeout multiplier, each
Actor's `ActorSpec`, `environment_mode`, and the three script paths (`None` meaning built-in).

### 6.4 The harness contract

A harness is the caller's object and is responsible for one Actor's agent process.

```text
Harness
  capabilities     skills, mcp_transports, mcp_headers, trajectory
  mounts           read-only input storage dirs to mount into its service (such as the agent runtime layer)
  run(actor, service, out) -> ActorReport
```

- The flow gives it: the bound Actor (its instruction, env, user resolved to `uid:gid`, workdir, MCP, `skills_dir`,
  trajectory), the handle of the service it is in (execution and files, Chapter 3), and its own output directory
  `out`.
- It returns an `ActorReport`: the ending (`completed`, `max_turns`, `failed`) and the duration; `timeout` and
  `budget` are recorded by the flow.
- A harness that measures a budget of its own exposes `budget_exhausted`, an `asyncio.Event` it sets once that
  budget is spent; the flow then ends the Actor as `budget` by the `timeout` path (6.4), and the run is graded.
- An agent process that never started, a stop that cannot be confirmed, a platform error: raise; do not report it as
  `failed`.
- Oracle (2.7) is a built-in harness.

### 6.5 Budgets

| Budget | What it bounds | Source |
|---|---|---|
| Opening one group | Steps 1–5 of 3.5 | The task's `build_timeout_sec` |
| Actor | Each Actor's process, enforced by the flow | The Actor's `timeout_sec` |
| setup | `setup.py` | `[verifier].setup_timeout_sec`, defaulting to `[verifier].timeout_sec` |
| collect | `collect.py`, or every hook and artifact of the built-in collection | `[verifier].collect_timeout_sec`, defaulting to `[verifier].timeout_sec` |
| verify | `verify.py`, or `test.sh` | `[verifier].timeout_sec` |

The last three are `task.toml` fields, and the run config overrides them by the same names (2.5).

### 6.6 Outcomes and attribution

| status | Meaning | Carries |
|---|---|---|
| `scored` | Grading finished; the score may be 0 | `rewards`, `by_actor`, `evidence` |
| `infra` | This trial could not be graded | `phase`, `origin`, `reason`, `retryable` |
| `invalid` | A task error that only surfaces inside an instance (a script that fails to import, a service name that does not exist, an Actor user that cannot be resolved, a `verify.py` that returns the wrong thing) | `phase`, `origin`, `reason` |

`origin` is whose code went wrong: `task` (the task's definition, scripts, tests, services), `harness`, `platform`
(the runtime and the sandbox platform), `flow` (the flow itself and the run configs it refuses).

| Situation | status | origin | retryable |
|---|---|---|---|
| A task script, or built-in collection/grading, exceeds its budget | `infra` | `task` | Yes |
| An Actor exceeds its limit, or spends the budget its harness measures | Not a failure: the ending is recorded as `timeout` or `budget` and grading proceeds as usual | | |
| A group does not open within its limit | `infra` | `platform` | Yes |
| The execution or file channel fails (as the grading SDK sees it) | `infra` | `platform` | Yes |
| A service does not come up (`SERVICE`): a failed healthcheck, a one-shot service exiting nonzero, the main process exiting after it started | `infra` | `task` | No |
| The main process exits in a way Docker would restart, and the backend does not support restart | `infra` | `platform` | Yes |
| The platform explicitly refuses the request as "unsupported" (8.3) | `infra` | `platform` | No |
| The platform is out of quota, or rate limits (7.2) | `infra` | `platform` | Yes |
| Any other runtime error | `infra` | `platform` | Yes |
| A task script raises `Infra` without a `FlotillaError` or `OSError` as its direct cause | `infra` | `task` | As set by the script |
| Any other unexpected exception | `infra` | Whichever code was running at the time | No |

### 6.7 Cancellation

Cancelling `run` releases every group still open and raises the cancellation once that is confirmed. A trial
cancelled during solving or grading writes no `Reward`; a trial deletes a stale `verdict.json` in the same output
directory when it starts.

### 6.8 How an Actor ends

- **The limit is enforced by the flow.** At an Actor's `timeout_sec` the flow cancels its harness, confirms that the
  processes the harness started in the service are stopped (3.3.3), records the ending as `timeout`, and collects and
  grades as usual. As in Harbor, an agent that times out, exits nonzero or overruns its context is graded as usual.
  The harness does not implement the limit.
- **A harness's own budget ends the Actor the same way.** A harness that measures a budget the flow cannot see
  exposes `budget_exhausted`, an event it sets once that budget is spent; the flow then takes the `timeout` path and
  records the ending as `budget`.
- **One harness raising cancels the other Actors.** A raise means this trial cannot be trusted; the whole trial is
  recorded `infra`, `origin = harness`.
- If a stop cannot be confirmed, this trial is not graded (6.2, item 1).

## Chapter 7 The runtime and the configuration layers

### 7.1 What the runtime manages

The runtime holds the currently open environment (every instance of one group) and is responsible for:

- opening: built as 3.5 says;
- maintaining: renewing, and watching each main process with `state`;
- losing: if any instance is `gone`, or renewal still fails at the critical point, the whole environment is declared
  lost, every later operation on it fails, and the flow records `infra`, `origin = platform`;
- releasing: 3.6.

### 7.2 No queue, no scheduling

How many environments are open at once, and when one opens, is the caller's business (1.3, 1.6). The runtime has no
admission queue and does not wait for a slot on the caller's behalf:

- being out of platform quota (creates refused, rate limited) is the outcome of this opening: `infra`,
  `origin = platform`, retryable;
- the caller controls concurrency itself.

Pacing the platform API (the create rate, concurrency, the list rate limit, execution concurrency) is the backend's
implementation and configuration (3.1, item 2). A create waits in that pacing with no deadline from the core;
the request timeout starts when the request is sent.

### 7.3 Two layers of configuration

| Layer | Contents | Written by |
|---|---|---|
| The deployment file (the platform file) | Which backend and its settings, storage (Chapter 4), the numbers a request needs (8.2) | Whoever operates the deployment |
| The run config | `task.toml`-shaped fields plus the run-level ones (2.5) | The caller (a recipe, in training) |

The deployment file's fields and defaults are in [REFERENCE](REFERENCE.md#deployment-file). The deployment file
contains no task semantics. The caller sets a service's default resources and any extra environment variables for
the agent service in the run config. For egress, `default_network_mode` supplies a missing task mode. OpenSandbox's
optional `egress_allowlist` limits what each phase can reach, even when the task explicitly requests `public`.
Planning adds the trusted caller's `added_hosts` after applying that limit.

## Chapter 8 Platform facts and validation

### 8.1 The principle

Flotilla does not probe the platform, and does not refuse tasks on the basis of a probe. Every platform has its own
particularities; a judgment made in advance that "the platform cannot do this" is usually Flotilla's own code failing
to consider it, and ends up blocking what the platform could do.

### 8.2 Three kinds of platform information

| Kind | Example | Where it comes from | How it is used |
|---|---|---|---|
| Request-surface capabilities | Whether the backend has request fields for interconnection, tmpfs, devices | Backend code; site switches are written in the deployment file | Admission refuses a construct the backend definitely cannot express |
| The numbers a request needs | Label length limit, TTL cap, list visibility delay, the member limit of one group | The deployment file | Building requests and setting the GC window |
| Whether the platform honors it | Whether `none` really cuts the network, whether inbound is isolated, whether the execution channel is authenticated | The platform's own responsibility | Flotilla does not verify it |

### 8.3 When unsure, try it

- Anything the backend can express is sent. If the platform refuses it, that is this trial's outcome: a refusal
  explicitly "unsupported" gives `infra`, `origin = platform`, not retryable; other failures are classified as 3.3
  says.
- There is no step that tests the platform first and then decides which tasks to admit, and no waiver switch such as
  "accept unsafe".

### 8.4 No platform verification tools

Confirming whether a deployment honors its promises about isolation, networking and the rest is the deployer's job;
neither Flotilla nor voyager provides tools for it.

## Chapter 9 The public interface and the layers

### 9.1 The public interface

| Interface | For whom | Contents |
|---|---|---|
| `Flotilla(config, on_event)` | The caller | One client is one launch and holds the connections and the runtime |
| `client.run(task_dir, run_config) -> Reward` | The caller | One trial (Chapter 6) |
| `client.plan(task_dir, run_config)` | The caller, `flotilla validate` | The planning step of `run` on its own (6.3); creates nothing, and `run` uses exactly this |
| `client.close() -> CleanupReport` | The caller | Stops processes, deletes instances, confirms each deletion |
| The runtime event stream | The caller | Structured events received by `on_event`, for observation |
| `Harness`, `ActorReport` | Harness authors | 6.4; the service handle a harness gets is only that service's `FileRoot` and execution (Chapter 3) |
| `flotilla.verifier`: `Context`, `Infra`, `Result` | Task authors | The SDK that `setup.py`, `collect.py` and `verify.py` use |
| `Backend`, `Storage` | Backend authors | The protocols of Chapters 3 and 4 |
| `flotilla.testing` | Downstream tests | A fake backend and fake storage that implement the protocol faithfully |
| `flotilla validate`, `flotilla gc` | Operators | Check a dataset statically or run its tasks; collect the directories of launches that ended |

`validate` plans with the same `--run-config` table and `--param KEY=VALUE` inputs in both modes. By default it
scans the planned uploads without creating anything. `--runtime` instead uses the plan's Actor names to bind idle
harnesses and calls `client.run`, consuming platform resources. Each Actor does nothing: success means the task
was graded, not that it earned a positive reward (0 is expected). `--repeat` sets attempts per task, `--concurrency`
bounds tasks planned, or run, at once on one client and `--startup` overrides the environment's opening budget. Each attempt has
its own temporary output directory and run ID, which ties the opening events to its report.

Everything not in the table is internal and may change at any time. There is no public way to open an environment on
its own, apart from `run`.

### 9.2 The client contract

- `Flotilla(config, on_event=None)`: one client is one launch and holds a configuration snapshot, the runtime and the
  image-config cache; do not share it between processes, and do not construct one per episode.
- `PlatformConfig.from_toml(path)` loads the platform file; `bind_credentials(env_file)` binds only the platform
  credential; the environment variable names for registry credentials are given by `config.registry.credential_envs`,
  and the caller binds them itself.
- `RunConfig(run_id, output_dir, harnesses={}, params={}, default_resources=…, config={}, timeout_multiplier=None, default_network_mode=None, added_hosts=())`.
  Planning may go without harnesses (skipping the harness checks and mounts, which is how `flotilla validate` checks
  a dataset); `run` requires every Actor bound exactly once. Planning reads neither `run_id` nor `output_dir`.
  Before opening a group, `run` requires `output_dir` to be absent or an empty directory so evidence belongs to one run.
- `Plan` and `Group`: `plan.groups` gives the groups in the order they are opened; `Group.services` reports each
  service's size, `Group.build_timeout_sec` is the one budget for opening it, and `Group.warnings` holds the notes the
  dialect recorded. Planning creates no instance, touches no platform, and reads only the task directory and image
  configs.
- `close()` stops processes, deletes instances and confirms each deletion, and may be called again; `async with`
  calls it on exit and raises `CleanupError` when the report is not clean. `CleanupReport.clean` requires no
  remaining instances and no create of unknown outcome; an unclean record carries its reason (`create_in_flight`,
  `create_outcome_unknown`, `delete_unconfirmed`, `in_progress`).
- `on_event` receives structured diagnostic events, called back on a separate thread (callbacks must be thread-safe).
  Events are best-effort observations, never lifecycle acknowledgements, and contain no argv, output, environment
  values or credentials.
- A run's phases are also OpenTelemetry spans, through the API's global tracer: the host process installs the tracer
  provider, and without one the spans are no-ops. They nest under the span current when `run` is called; the spans
  and their attributes are listed in [REFERENCE.md](REFERENCE.md#spans).

### 9.3 The handle a harness gets

A harness gets its own service (`ActorService`), with only that service's files and execution:

| Operation | Semantics |
|---|---|
| `exec(argv, timeout=None, cwd=None, env=None, uid=None, gid=None)` | Foreground execution, returning `ExecResult(exit_code, stdout, stderr, timed_out)`; no implicit shell |
| `start_process(argv, …, stdin=None, stdout=None, stderr=None)` | Starts in the background; the three paths are opened as the process's own identity, like a shell's `<`, `>` and `2>`; with no `stdin` the process ends before it starts |
| `mkdir(path, mode=0o755, uid=None, gid=None)` | Equivalent to `mkdir -p`; a new directory belongs to that identity; an existing one keeps its owner and mode |
| `stat`, `read_file` | What is at a path; reading one file |
| `write_file(path, data, mode=0o644, uid=None, gid=None)` | Write one file, defaulting to the service identity |
| `identity(user)` | Resolves to `uid:gid` by Docker's rules, reading the instance's `/etc/passwd` and `/etc/group` |
| `upload_file`, `download_file`, `upload_dir`, `download_dir` | Transfer files between the local machine and the instance; a tree put in may name its owner; a tree taken out has its links and special files handled by Harbor's rules |

Identity and timeout: `uid`/`gid` default to the service's own identity; `timeout` defaults to the deployment file's
`runtime.exec_default_timeout_s`. Commands are not replayed: `timed_out=True` means the deadline passed and the stop
was confirmed; where it cannot be confirmed the result is `ExecOutcomeUnknown` and the environment is voided. A
backend that explicitly rejects a command before accepting it (busy) gives `CommandBusy`, and it may be sent again.
A command in flight during cancellation, environment expiry or release is handled as one of those three classes and
never becomes a result.

### 9.4 What an integrator must keep to

- One client per process, used to the end; the runtime starts at the first `run` and runs renewal and cleanup on its
  own thread.
- Concurrency is the caller's to control: no queue, no reservation; being out of quota is this trial's `infra`,
  `origin = platform`, retryable. Count the instances one episode occupies as "one per service + the storage sandboxes
  the trial built + the second group in `separate` mode".
- A trial's outcome is a `Reward` (written as `verdict.json`); only `Refused` (before any instance is created) and an
  unconfirmed release (`CleanupError`, after the verdict is written) raise.
- An unclean cleanup is an infrastructure problem and cannot be offset by a score: check `CleanupReport.clean`
  separately.
- After a process crash, `flotilla gc` finishes up (3.6); which tasks run and how many times is the caller's choice,
  and a repeat is a repeat attempt.

### 9.5 The stable surface

Stable for callers, harness authors and downstream extensions: `flotilla`'s top-level exports,
`Context`/`Infra`/`Result` from `flotilla.verifier`, `flotilla.flow.oracle.OracleHarness`, `flotilla.testing`'s test
doubles, and the interface semantics of this section. The rest of the module layout may change at any time; the
import contracts guarantee the layer graph, not module paths. Before 1.0, minor versions may contain breaking
changes; Git history carries them.

### 9.6 Layers

Bottom to top, each layer may import only the layers below it:

`pyproject.toml` carries an exhaustive `layers` contract (CI runs `lint-imports`) that places every top-level module
in a layer and enforces the order; four narrower contracts constrain what the order cannot express.

| Layer | Contents |
|---|---|
| `models`, `_io` | Value objects and errors shared by every layer; thread management for local file I/O |
| `platform`, `backends`, `registry`, `share` | Chapter 3's protocols, capability table and backends; the `Backend` protocol that constructs a backend; the image registry client; the toolkit shared by execution-and-file backends and the BusyBox it carries |
| `storage` | Chapter 4's `Storage`, `FileRoot` and drivers |
| `compose` | Reading a task, parsing Compose and producing the plan (Chapter 5); offline, touching no platform |
| `core` | Building, maintaining and releasing one group of services, and GC (3.5, 3.6, 7.1) |
| `config` | The deployment file (`PlatformConfig`): constructs the selected backend and the work storage and gives core the settings it needs |
| `runtime` | One launch's runtime (`runtime.client.Fleet`): opening environments, service handles, monitoring, the maintenance loop |
| `verifier` | The SDK for task scripts; depends only on the service handle |
| `flow` | One trial, planning, the harness boundary, `Reward` |
| `client` | The public client `Flotilla`: `plan`, `run`, `close` |
| `validate` | Dataset reports: check planned uploads or run tasks with idle Actors and record opening events |
| `cli`, `testing`, `storage_build` | Outermost: the command line, the downstream test doubles, building the storage image; nothing internal imports them |

Two concessions to the ideal picture of "each layer depends only on the one below" are both forced by the code's
structure: `config` is a layer of its own, sitting between `core` and `runtime`, because the deployment file
constructs the backend and the storage and gives core its settings; and the public client sits above `flow`, because
it calls the flow, while the runtime keeps its own internal client.

The four narrow contracts: only backends and storage drivers use the toolkit; only `config` constructs a concrete
backend and reads the registry; `compose` is offline; no module imports `cli`/`testing`.

## Chapter 10 Testing and validation

Tests are layered by what they prove; a pass at one layer never proves another:

| Layer | Where | Proves | Does not prove |
|---|---|---|---|
| Unit tests | `tests/unit`, CI's `fast` | That planning, protocol mapping, error classification, the run flow and the cleanup logic work as their contracts say | Any real platform's behavior |
| End to end on a fake platform | `flotilla.testing`'s `FakePlatform`, `FakeConfigs` and `deployment` fixture | That planning, the client, the runtime and a whole trial (open, transfer, grade) connect; `tests/unit/test_documentation.py` uses it to execute the examples marked runnable in README and REFERENCE | That the platform accepts requests, or that isolation is honored |
| Real-platform contracts | `tests/contract` (opt-in, against a real deployment) | Foreground and background execution, timeouts and confirmed cancellation, binary transfer, backoff, collection | Long-running load; quota behavior under concurrency |
| Compose differential | `tests/contract/compose_differential.py` (opt-in) | That on a given corpus Flotilla's parsing agrees with official Compose field by field | Constructs the corpus does not cover |
| Docker backend integration | `tests/docker` (opt-in, skipped when no daemon answers) | Whole trials of single- and multi-service tasks, egress switching, isolation between environments, TTL renewal, file operations, storage sandboxes | OpenSandbox's behavior |
| Acceptance on a real deployment | The platform operator's own task set | That this deployment honors the isolation and capabilities it promises | Any other deployment |

- Every new behavior gets a unit test; changing a protocol changes `FakePlatform` with it, since it must implement
  the protocol faithfully or downstream tests' conclusions mean nothing.
- `flotilla.testing` is a public test double for downstreams, shipped with the wheel; the runtime never imports it.
- The usual gate: `ruff check`, `ruff format --check`, `mypy src tests`, `lint-imports`, `pytest`. Everything has to
  be green after a change.
- The documents' runnable examples are actually run by `test_documentation.py`, and links are checked in the same
  test; edit it together with any change to a document.
- Offline tests are not deployment acceptance: whether a platform honors `none`, inbound isolation and
  execution-channel authentication can only be observed with real tasks on that deployment (Chapter 8).

## Chapter 11 Adding a backend

### 11.1 What a backend is

A backend connects Flotilla to one sandbox platform. It implements Chapter 3's four protocol groups (`Lifecycle`,
`Execution`, `Files`, `Network`, composed into a `Platform` by `platform.base`), and provides a `Backend` object for
`config` to construct. The code lives in `flotilla/platform/<backend>/` and is registered in the `backends` module's
`BACKENDS` table; its settings table is under the platform file's `[backends.<name>]`, validated by the backend's
pydantic model, where an unknown key is an error and the error carries the field path without echoing the value.

### 11.2 `Backend`'s hooks

| Hook | What it does |
|---|---|
| `settings_model` | The model of this backend's settings table |
| `check(settings, cfg)` | Cross-field checks at load time; returns messages, raised together |
| `capabilities(settings, cfg)` | Narrows the capabilities for this configuration; a configuration selects a protocol but cannot grant a capability out of nowhere |
| `pacing(settings)` | The rates and concurrency for create, delete and execution; the runtime and core add no further limit |
| `image_configs(settings, cfg)` | Where each image's entrypoint/cmd/workdir/user is read from: the registry or a local daemon |
| `build(settings, cfg, *, clock, credential, caps, pacing)` | Returns a `Platform`; the caller is responsible for `aclose()` |

### 11.3 Protocol essentials (where implementations most often go wrong)

Each protocol file's docstring is authoritative; these are the shared requirements:

- **Error classification.** Every platform failure raises `FlotillaError(message, category=…, retryable=…)` without
  a stage (core adds it). `TRANSIENT` means "the platform may already have done it" (5xx, a dropped connection, a
  timeout), and for create only this class triggers reconciliation by label; `RATE_LIMITED` and `CAPACITY` are
  "definitely not done"; `IMAGE`, `INVALID` and `NOT_FOUND` are definite refusals. Messages carry no response body,
  credential, environment value or command output.
- **create is not idempotent and is not retried.** `list` must be able to filter by `spec.labels`, and a lost create
  response is recovered through them. A handle stores only the instance identity; everything else must be
  reconstructible from that identity.
- **State normalization.** `PENDING` (not yet executable), `RUNNING`, `TERMINAL`, `UNKNOWN`; the native state goes
  into `reason`.
- **The file channel works at `created`**, and only `start` starts the main process; `state` reflects the main
  process truthfully (a loss reports `gone`); `stop` uses `stop_signal`, kills after `stop_grace_s`, and returning
  means the stop is confirmed.
- **Execution semantics.** Exact argv, uid:gid, cwd and the complete env; a timeout is the command's result
  (`timed_out=True` after the stop is confirmed), and one that cannot be confirmed raises `ExecOutcomeUnknown`; a
  command once sent is never replayed; `attempt` records `sent` and `command_id` truthfully.
- **File semantics.** The instance's `FileRoot`, rooted at `/`, is the only file interface for core, flow and the
  grading SDK; what is written is owned by the `uid:gid` the caller gave (docker cp semantics), does not depend on
  tools in the image, and works before the main process starts. Where that cannot be done, `file_owner_needs`
  declares the capabilities the instance must keep, and admission refuses tasks that drop them.
- **Network.** After `connect`: members of one network reach each other (all TCP ports, UDP by capability), names
  resolve as declared, different networks do not reach each other, and all of it is done before the main process
  starts. `set_egress` applies to one instance, applies when it returns, and supports narrowing and widening; a
  backend that cannot widen declares it in its capabilities.
- **Readiness.** The backend guarantees that "reporting Running means commands are accepted", waiting on the channel
  internally where needed; core does no liveness probing.
- **Do not probe the platform.** Capabilities serve only to refuse a construct the backend definitely cannot express;
  when unsure, send it and let the platform refuse (Chapter 8).

### 11.4 The toolkit

An execution-and-file platform (a sandbox that can only execute commands and transfer files) need not implement file
trees itself: `flotilla.platform.toolkit` provides

- a static BusyBox packed into the wheel (`share`), which the backend writes into the instance and then uses before
  every command;
- an `env -i` command wrapper: it clears the platform-injected environment and restores the caller's env by name;
- `SandboxRoot`/`InstanceRoot`: `stat`, `list`, `remove`, owners and permissions, and tar send/receive implemented
  with commands, composed into a `FileRoot`;
- `confirm_stopped`: for a backend that can only send signals and read state, to confirm a stop.

A backend's own commands must hold no more privilege than the instance: they are a file inside the instance, and a
task's processes can change them. OpenSandbox avoids this with execd's identity routing; Docker uses "signal as the
command's own identity plus declared `file_owner_needs`".

### 11.5 Steps to add a backend

1. Write the settings model and the `Backend`, and register it in `BACKENDS`; `check` covers its combination limits
   with storage and networking.
2. Implement the four protocols and declare the capabilities item by item (declare only what `create` really
   honors); combination limits go in `combination_errors`.
3. Unit tests use a mock transport such as `httpx.MockTransport` to cover request mapping and error classification (a
   lost create, a confirmed execution timeout, an interruption that cannot be confirmed, a refused delete).
4. An opt-in real test: at least one whole trial each of a single-service and a multi-service task,
   `CleanupReport.clean` true, and a separate listing of the platform confirming nothing labeled is left behind.
5. Add a section to REFERENCE (following the shape of the [Docker backend](REFERENCE.md#docker-backend) section):
   configuration, mechanics, refusals, known limits.

# Docker backend

The Docker backend runs each service of a task as one container on a local Docker daemon. It is for local development and for CPU-side tests that run real tasks; it is not a sandbox for untrusted agents beyond what Docker itself isolates. It needs Docker Engine 25 or later (API 1.44), reached over its unix socket, and no other dependency: no Docker CLI, no Compose, no registry access.

## Configuration

```toml
backend = "docker"

[backends.docker]
socket = "/var/run/docker.sock"   # the default

[storage]
volumes = "host"
host_path = "/srv/flotilla"       # a directory on the Docker host

[storage.sandbox]
image = "python:3.12-slim"        # any local image with sh, mkdir, rm, ls, chown, chmod and sleep
```

The table has no `endpoint` and no `credential_env`: the socket's permissions are the access control, and `bind_credentials` binds nothing. `[backends.docker.create]`, `[backends.docker.reap]` and `[backends.docker.exec]` pace the backend's own requests with the same keys and defaults as [`[opensandbox.create]`, `[opensandbox.reap]` and `[opensandbox.exec]`](../Configuration.md#opensandbox-required-for-the-built-in-backend).

`[storage]` and every `[inputs.<name>]` must be `volumes = "host"` with an absolute `host_path`: a volume is a bind mount of `host_path/root_subpath/<key>`, so the path is the daemon's, not the client's. When the client itself runs in a container, mount the directory at the same path in both. The daemon creates a volume's directory with the first container that mounts it. Seeding a volume and `flotilla gc` run in storage sandboxes, as on every backend; on Docker the storage image can be any local image with the listed tools, because the backend copies its own BusyBox into every container it creates.

A task's images must already be in the daemon (pulled or built). Planning reads each image's config with `GET /images/{name}/json` and pins the reference to the image ID, the digest of its config; nothing is pulled, and an image the daemon does not have refuses the task at planning. The plan and the run record carry that ID.

## How an instance runs

A container's own process is Docker's init with Flotilla's placeholder under it: the pinned BusyBox, copied into `/.flotilla/bin/busybox` with the archive API before the container starts. The container therefore takes commands and files from `create` on, and `start` runs the service's main process as a background `docker exec`. `state`, `logs` and `stop` are that command's: `stop` sends the service's `stop_signal` to its whole session and `KILL` after `stop_grace_period`, and returns once nothing of it runs. An image's non-root `USER` is fine; every command runs as the identity it asks for.

Every command runs through BusyBox: `env -i` clears the environment Docker exec merges in, so the process gets exactly the environment it was given, as `uid:gid`, in its `cwd`. A command records its session in `/.flotilla/run`; a timeout, a cancellation or `stop_process` signals that whole session (`pkill -s`) and is confirmed when none of it is left and Docker reports the exec ended. The signal is sent as the command's own identity, which needs no capability; a process that has since changed identity (through `sudo`, say) cannot be signalled that way, so its stop is unconfirmed and the environment is given up. A background command's combined output is `/.flotilla/run/<token>.out`. A command's ID names its exec and its session, so any client can query or stop a command another started.

Docker has no TTL. The placeholder is one: it exits once the time in `/.flotilla/expires` has passed, and the container, created with `AutoRemove`, is removed with it. `create` writes `spec.timeout_seconds` there and `renew` rewrites it; the placeholder reads it every 30 seconds. A client that crashes therefore leaves nothing running past the trial TTL, and `flotilla gc` finds the launch empty.

Files go in and out through the archive API (`PUT`/`GET /containers/{id}/archive`), with owner and mode in the tar headers: no command runs and no capability of the container is needed. What does need a command -- `stat`, `list`, `remove`, fetching a tree, making a volume writable -- runs as root through BusyBox with the container's own capabilities, never more: the container's BusyBox is a file a root process in it can replace, so no command of the backend's has a privilege the container lacks. On files of other identities those commands need `CHOWN`, `DAC_OVERRIDE` and `FOWNER`, which the backend declares as `Capabilities.file_owner_needs`: admission refuses a service whose uploads belong to a non-root identity and whose `cap_drop` removes one of them. A service that drops only other capabilities is unaffected.

## Network

Each Compose network of an environment is a Docker network of its own, `internal` (no route out) and without an address on the host side (`com.docker.network.bridge.inhibit_ipv4`), so a member reaches nothing on it but the other members. Each member joins it under the names the network declares for it (service name, aliases, `hostname`, `container_name`), and Docker's embedded DNS resolves those names for members of that network only. `extra_hosts` are written into the container's `/etc/hosts`.

Egress `any` is membership of the environment's own egress network, an ordinary bridge with inter-container traffic disabled (`com.docker.network.bridge.enable_icc = false`): it leads out of the host without letting members that share no Compose network reach each other over it, and no two environments share one. Egress `none` is not being on it; a container never keeps the default bridge. `set_egress` joins or leaves the egress network while the container runs.

A network is deleted with the last container on it. Networks a crashed client left behind are pruned by the next environment that connects, once they have been unused for ten minutes. Every network takes a subnet from the daemon's `default-address-pools`; Docker's default pools hold about thirty, which bounds how many environments can be open at once (an environment with one Compose network and egress uses two). Configure smaller subnets in the daemon for more.

## What it refuses

Admission refuses, before anything is created, what this backend cannot do:

| Request | Why |
|---|---|
| Egress `allowlist` | Docker has no per-container destination filter; use `no-network` or `public` |
| `tmpfs`, `read_only` | The archive API writes beneath a tmpfs mount and refuses a read-only root, so files could not be put into either |
| `tty`, `stdin_open` | The main process is a background exec whose output goes to a file |
| `restart` that Docker would apply | The main process is not restarted; a service that exits that way voids the run, as on OpenSandbox |
| GPUs, `storage_mb`, static addresses, network `ipam`, volume drivers | Not mapped |

Everything else Compose can ask of a container is passed to Docker as is: `privileged`; `/dev/fuse`, `/dev/kvm` and `/dev/net/tun` (the host must have them); `cap_add`, `cap_drop`, `no-new-privileges`, `seccomp:unconfined`, `group_add`, `ulimits`, `pids_limit`; `shm_size`, `hostname`, `memswap_limit`, namespaced `sysctls`, `dns`, `dns_search` and `dns_opt`; CPU and memory as `NanoCpus` and `Memory`.

## Errors

A request the daemon may have acted on without answering is `transient`; for `create` that is what makes the core look the container up by its labels. A container found that way was never started by the create that lost its answer, so it is reported terminal and the core makes a new one. An answer is classified by its status: 404 is `not_found` (an image `create` cannot find is `image`), 429 `rate_limited`, 5xx `transient`, any other refusal `invalid`. Messages carry the daemon's own short message, except for an exec, whose environment the daemon might quote.

## Testing against a daemon

`tests/docker` runs whole tasks and the network, expiry and file-operation contracts against a real daemon; it is skipped unless the daemon answers. See the module docstring for the variables it reads.

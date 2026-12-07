# Deployment guide

This page is for whoever operates the sandbox platform: what a deployment must provide, how to build the storage image, and how each optional feature is enabled and verified. Field details are in [Configuration](Configuration.md).

A deployment provides a sandbox endpoint, an image registry, shared storage and the storage image. Users receive the platform's TOML file and its credentials through a separate channel. Enforcing isolation is the platform's own job: Flotilla sends each instance's network policy and mounts, and does not measure what the platform does with them.

## What the deployment has to provide

Flotilla resolves a task where it runs it: it reads the published task directory and each image's config from the registry, over HTTP and by digest. A client needs registry **read** access and nothing else — no builder, no Compose executable, no Docker. The storage image is a scratch image with one pinned BusyBox: no Python, Docker/BuildKit or registry-push credentials. Never expose a host Docker socket or unauthenticated build endpoint to task/verifier sandboxes.

Required on every deployment:

- **Lifecycle API.** Server root with `/v1`; create, get, list by label, delete, and TTL renewal for single-container instances. Create must accept the common top-level `networkPolicy` field and the managed create fields (image digest, entrypoint, metadata, timeout, resource limits, volumes, env). A lost create response is reconciled by labels, so `list(labels)` must find an instance by them.
- **Exec daemon.** One exec daemon per sandbox, reachable through the platform's sandbox proxy route (declare an explicit port in `opensandbox.create_fields` when required). It runs as root to initialize the sandbox and apply each command's numeric identity, and must be release 1.1.1 or later (argv requests and identity file routes). See [OpenSandbox backend](backends/opensandbox.md).
- **Shared storage.** One shared root visible consistently to every sandbox worker: a host path backed by the same storage on each worker, or an existing RWX PVC with a subpath root. Instances receive only their declared mounts; undeclared volumes must not be auto-mounted. The platform creates a declared mount's directory with the first instance that mounts it; Flotilla never creates a volume's directory any other way.
- **Image registry.** Reachable from the sandbox workers, with digest-pinned pulls and linux/amd64 selection. Flotilla reads registries and never writes to them, so client credentials need pull access only.
- **BusyBox and the storage image.** The pinned static BusyBox ships inside the Flotilla package; Flotilla writes it into each sandbox at `/.flotilla/bin/busybox` through the exec daemon's file routes once the sandbox runs, so it needs nothing on shared storage. Sandboxes start with the placeholder entrypoint `tail -f /dev/null`, so every service image must provide `tail`. The digest-pinned storage image ships its own BusyBox: it is the image of the storage sandboxes, the temporary instances that act on shared storage directly (arranging a trial volume, collecting launch directories).
- **Quotas and labels.** Bounded-length sandbox labels for ownership and reconciliation; instance/TTL quotas at least matching what the caller runs at once and the `[reaper]` budgets, plus the storage sandboxes trials create. Concurrency is the caller's to keep inside the quota; the backend's `[opensandbox.create]`, `[opensandbox.reap]` and `[opensandbox.exec]` tables only pace its own requests.

## 1. Build the storage image

Run the builder from this repository's fixed commit or a controlled wheel in a Python 3.12 Linux x86_64 environment. Do not use the unrelated public PyPI `flotilla` package. The image is a scratch filesystem with one hash-verified static BusyBox plus its license and identity files; it contains no Python, package index access, or source checkout.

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

BusyBox is downloaded from a fixed source and verified against pinned hashes, and a fresh container exercises the applets without network or source mounts. Publishing uses configurable Docker/Skopeo commands and manifest format (`v2s2` by default for the current internal registry); no `latest` tag is changed. `pin` is the **remote manifest digest** to put in `storage.sandbox.image`, and is `None` when nothing was published — a local Docker image ID is not something the platform can pull.

## 2. Provision storage

Copy the [platform template](../deployments/examples/opensandbox.toml) into your project, replacing endpoint, image, network and storage values; keep credentials outside Git. The variable named by `opensandbox.credential_env` supplies runtime API credentials.

Use one shared root visible consistently to all workers.

## 3. Declare `[platform]`

Most platform behavior is discovered by request: a platform that cannot host a device, a TTL or a tmpfs refuses the create, and that refusal is a better answer than a stored report. A few facts cannot work that way, because getting one wrong refuses nothing and misbehaves later, so they are declared in `[platform]`: how long a listing may lag (`list_visibility_s`), any TTL cap (`max_ttl_s`), and the label and link limits. `platform.list_visibility_s < reaper.gc_window` and `storage.sandbox.ttl_s <= platform.max_ttl_s` are checked when the config loads.

Isolation is not discovered by request: a deployment that ignores an egress policy, mounts storage a sandbox never asked for, or serves the exec channel without checking the token returns success anyway. Flotilla sends what the task and the deployment declare and does not measure what the platform enforces, so confirm that on the deployment itself. `scripts/check_network.py` is a standalone diagnostic of the platform's peer policies and hosts setup: it takes the endpoint and an image directly, uses only the Python standard library, and nothing in Flotilla reads its result.

## 4. Task directories and input roots

Every service image must already be published where the platform can pull from, by digest or by tag — a tag is pinned when the task is planned. Task directories are not deployed at all: a run names them directly, and the client reads and uploads them (see [Running tasks](Native_Tasks.md)); a dataset must only stay unchanged while jobs are reading it.

What a deployment does declare is the storage roots. Keep `storage` on storage this deployment owns, and declare other owners' read-only shares as named input roots:

```python
storage=Storage(host_path="@user", root_subpath="flotilla-work"),  # this team's writable root
inputs={
    "runtimes": Storage(host_path="@user:owner", root_subpath="runtimes"),
},
```

Read-only enforcement for other consumers is the platform's sharing permission; Flotilla only ever mounts input roots read-only. Before anything is created, check the tasks a run will use:

```sh
flotilla inspect --config myproject/platform.toml /srv/datasets/example
```

Each task is planned exactly as `open` would plan it, so a task that passes here is one that opens there. A nonzero exit means at least one task would not open. Making that a submit gate is the submitter's policy — Flotilla provides the check and the exit code. The caller sizes its own concurrency from measured quotas; the backend paces its create, delete and command requests.

## Feature enablement

A feature below is available once the deployment provides it and the configuration selects it. Nothing is measured first: a platform that cannot host a functional feature refuses the create, and whether an isolation feature holds is the platform's own behavior.

| Feature | Platform must provide | Selected in |
|---|---|---|
| Service peer links | Exact pairwise allow between linked services, via raw peer-IP/CIDR or `sandbox:<id>` identity targets, behaviorally enforced | `opensandbox.network.link = "cidr"` (needs `sandbox_cidrs`) or `"sandbox"` |
| Co-scheduling groups | Place all instances of one environment in one scheduling group | `opensandbox.group_extension` (only if the deployment implements it) |
| Inbound isolation | Platform-level default-deny between tenants, or identity-based sandbox ingress rules | `opensandbox.network.ingress = "deployment"` or `"sandbox"` (the latter requires `link = "sandbox"`) |
| Offline (`no-network`) tasks | Egress `defaultAction=deny` whose only rules allow the linked peers | The task's `[environment]` (or `[agent]`, `[verifier]`) `network_mode = "no-network"` |
| External egress allowlist / any | Egress compilation to none, an allowlist, or `any` | The task's `network_mode = "allowlist"` with `allowed_hosts`, or `"public"` (the default); `platform_cidrs` required for `any` with `link = "cidr"` |
| Read-only rootfs / native tmpfs / `shm_size` | The `sandbox-system-v1` lifecycle dialect: create-time `readOnlyRootFilesystem`, `tmpfsMounts`, shm extension, effective-configuration checks | `opensandbox.filesystem_protocol = "sandbox-system-v1"` (default `"upstream"` rejects such tasks) |
| UDP between services | UDP policy enforcement between linked peers, in addition to TCP | Same selectors as peer links (`link_udp` capability) |
| Host devices (`/dev/fuse`, `/dev/kvm`, `/dev/net/tun`) | A privileged runtime that exposes the device node when the create carries the device extension; TUN also needs `CAP_NET_ADMIN` in the sandbox netns | `opensandbox.privileged_extensions` selects the runtime; Flotilla adds the device key per instance |

A task exceeding `platform.link_max_members` is rejected before any create. A task declaring a device or `privileged: true` is planned onto the privileged runtime; whether that runtime exists is the platform's answer to the create. To verify that an isolation, filesystem or device feature holds, open a task that uses it on the real deployment and observe from inside the sandbox.

## Acceptance and maintenance

Use real native tasks covering multi-service networking, separate verifier roles, non-root applications, seeded private state, real tmpfs/readonly rootfs, hidden tests, artifact handoff and failure cleanup. They must pass foreground/background execution, timeout and repeated cancellation, binary transfer, service networking, and cleanup, verified with an independent observer that confirms the instances disappear; launch directories stay on shared storage until `flotilla gc` collects them. Agent evaluation and GPU training are separate checks, not consequences of a storage image build.

A run's release and `client.close()` wait for confirmation; inspect `CleanupError.report`, since TTL is only a fallback. Independently confirm acceptance runs leave no owned instances, and that `flotilla gc` then collects their launch directories.

```sh
flotilla gc --config myproject/platform.toml
```

GC is explicit, not a background schedule: it observes twice, `reaper.gc_window` apart, and collects a launch only when neither observation lists a unit of it. Use `gc --launch ID` only after confirming that owner has exited; it skips the wait and refuses while a unit of the launch is still listed. Native releases and historical runs are not automatically migrated or deleted; old jobs retain their original code, images and evidence. See [RELEASING.md](../RELEASING.md) for the release gates.

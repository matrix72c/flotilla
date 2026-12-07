# Architecture

## Terminology

| Term | Meaning |
|---|---|
| Task | A directory the run names: `task.toml`, an `environment/` Compose project, `instruction.md`, and `tests/` |
| Trial plan | What a task resolves to: one unit per service, with its image, resources, mounts, uploads, network and dependencies |
| Environment | One running instance of a task: a group of sandboxes, one per service |
| Service | One Compose service: the one an Actor runs in, or a sidecar |
| Trial | Flotilla's internal unit for one environment's sandboxes, labels, and lifecycle |
| Launch | One running Flotilla client process; every resource it creates carries its launch ID |
| Storage sandbox | A temporary sandbox of the storage image, mounting a directory of shared storage for the moments a process has to act on it directly: a trial creates one on its own trial directory to arrange a volume no unit's root can; `flotilla gc` creates one on the work root. Deleted as soon as its caller is done with it |
| BusyBox | The pinned static binary shipped in the package; an "exec + files" backend (OpenSandbox, Docker) writes it into every unit at `/.flotilla/bin/busybox` once it runs, runs every command through it and builds the unit's `FileRoot` on it (`flotilla.platform.toolkit`) |
| Dataset | A directory of task directories; ordinary files, named by the run rather than declared in a spec |
| Upload | A file or directory the client writes into a sandbox itself: a single-file source, a bind source with one reference or all references read-only, and Compose secrets and configs |
| Actor | A role that runs one agent process in one service; a task without `[[actors]]` has one, `main` |
| Harness | The consumer's object that starts and stops an Actor's process; the flow calls it once per Actor |
| Verdict | The one result of a run (`verdict.json`): `scored` with its rewards, or `infra` or `invalid` with the phase, the origin and the reason |
| Grading | The phase after the Actors: evidence is collected, then the task's tests run in the environment the task's declaration picks -- the agent environment, or a separate verifier environment -- and write rewards |
| execd | The OpenSandbox daemon inside each sandbox that runs commands and transfers files |
| GC | Explicit collection of resources left by crashed launches (`flotilla gc`) |

## Layers

Bottom up; each layer may import only the layers below it. The `layers` contract in `pyproject.toml`
(CI runs `lint-imports`) enforces the order and places every top-level module, and four narrower
contracts keep the rules the order alone does not:

| Layer | What it owns |
|---|---|
| `models`, `_io` | The vocabulary every layer passes around (plans, verification shapes, errors), and the owned thread work for local file I/O |
| `platform`, `backends`, `registry`, `share` | The sandbox contract: the `Lifecycle`, `Execution`, `Files` and `Network` protocols, composed into `Platform` by `platform.base`; the backends behind it and the `Backend` protocol that builds one (`backends`); the registry client the built-in backend reads image configs with (`registry`); and the toolkit "exec + files" backends share (`platform.toolkit`: BusyBox, the `env -i` command wrapper, `SandboxRoot`) with the BusyBox binary it ships (`share`) |
| `storage` | Where shared volumes live: the `Storage` protocol (a `FileRoot` keyed from the storage root, and mount descriptions) and its drivers; the work storage on OpenSandbox runs each file operation in a storage sandbox (`storage.sandbox`) |
| `compose` | Task resolution: the task directory in, `TrialPlan` out; offline and stateless (contract `compose is offline`) |
| `core` | Trial lifecycle: labels, renewal, reconciliation, cleanup, transfers, admission |
| `config` | The deployment configuration (`PlatformConfig`): it builds the selected backend and the work storage, and states the settings `core` runs with |
| `runtime` | The internal runtime of one launch (`runtime.client.Fleet`): open environments, their service handles, monitoring, the maintenance loop (contract `runtime does not plan tasks`) |
| `verifier` | The grading SDK: what `tests/setup.py`, `collect.py` and `verify.py` import; it uses only the runtime's service handles |
| `flow` | One task's run: planning (`flow.run.plan`), the nine steps, the harness boundary (`ActorService`), the verdict |
| `client` | The public client `Flotilla`: one launch's `plan`, `run` and `close` |
| `inspect` | `flotilla inspect`'s report: `client.plan` over a dataset |
| `cli`, `testing`, `storage_build` | The outermost consumers: the commands, the downstream test doubles, and building the storage image; nothing internal imports them |

Two places sit off the order of design 9.2. `config` is a layer of its own between `core` and `runtime`,
because the deployment configuration builds backends and storage and states `core`'s settings
(`core.trial`, `core.runtime`, `core.labels`). The public client is a layer above `flow`, because it calls
the flow, while the runtime keeps the internal client its environments belong to.

Only `config` reaches a concrete backend or the registry client (contract `only config builds a backend`),
and only backends and storage drivers use the exec + files toolkit (contract `only backends and storage
drivers use the exec + files toolkit`).

## Components

```mermaid
flowchart LR
    Tasks[Task directory] --> Plan[Flotilla.plan: flow.run.plan]
    Registry[(Registry image configs)] --> Plan
    Plan --> Run[Flotilla.run: flow.run.run]
    Run --> Open[Fleet.open]
    Open --> Upload[Client uploads task files]
    Upload --> Platform[Platform protocol]
    Open --> API[Environment]
    API --> Manager[Runtime manager]
    Manager --> Core[Lifecycle core]
    Core --> Platform
    Platform --> Backend[OpenSandbox]
    Platform --> Plugin[Backend plugins]
    Run --> Verifier[verifier: grading SDK]
    Harness[Consumer's harness] --> Run
```

`compose` reads a task directory and resolves it into a `TrialPlan`: it loads the Compose project itself, normalizes it into Flotilla's supported subset with a finding per rejected field, checks the task's own files (`compose.scan`), and reads each image's config from the registry, pinning a tag to the digest it names. `compose/definition.py` reads the task's `task.toml` into a `TaskDefinition` — its Actors, its grading scripts and the checks that need no platform. `flow.run.plan` is the single planning entry point: it reads the definition with the run config, binds the harnesses, plans each group and admits it against the deployment, and `Flotilla.plan` and `Flotilla.run` both call it. This is a local computation, so it writes nothing and can be run over a whole dataset before any sandbox exists (`flotilla inspect`). A task graded in a separate verifier environment is two groups, opened one after the other. `flow.run.run` drives the rest of one run over the runtime -- opening, the Actors, collect, verify, the verdict ([Task flow](Task_Flow.md)). See [Running tasks](Native_Tasks.md) for the task-file trust boundary.

`runtime` owns environments, their service handles, monitoring, and cleanup, and opens environments only inside a run; how many environments are open at once is the caller's decision, and the backend paces its own requests. Each client has one maintenance loop in a separate thread. Diagnostic callbacks use a bounded dispatcher thread; local file reads use owned thread work that is joined when the client closes.

`backends` defines the settings table and the `Backend` protocol; `BACKENDS` in the `flotilla/config` package selects the platform: the built-in OpenSandbox backend, the Docker backend for a local daemon ([Docker backend](backends/docker.md)), or another in-tree backend, and every caller (runtime, GC) constructs it through `PlatformConfig.build_platform`. The OpenSandbox backend runs few listings at a time and pauses for a growing interval after repeated failures, so a listing the platform keeps failing cannot hold the connections that create, get and renew need. See [Writing a backend](Writing_a_Backend.md).

`core` depends on the Platform protocol and the injected Clock, and keeps no sandbox of its own: every instance it creates is a trial's unit. Launch and trial labels allow reconciliation after uncertain creates; a create response timeout does not imply that creation failed. A unit whose create failed is deleted and recreated after growing waits (30 s doubling to 240 s); the trial fails when the waits run out or the failure is not retryable. Startup gates on the dependencies' actual state. Cleanup completes only after deletion is confirmed.

A ready environment has a finite lifetime. Operations verify ownership and service health. Cancellation tracks remote execution attempts and has the backend stop identified commands and confirm they stopped. If stopping cannot be proved, the environment becomes unusable and deletion takes over. Background-result delivery has the same responsibility. Commands are never replayed automatically.

Shared storage separates read-only input roots and launch-owned trial directories at `launches/<launch>/<trial>`. `launches/` is Flotilla's own. Task files live on the client, not on shared storage: a bind source that is a single file, a bind group with one reference or with every reference read-only, and a named volume with one writable-root reference (an empty directory, nothing copied) are uploads into each sandbox that references them, each file one request on the platform's file interface. What becomes trial-owned storage is a writable bind group with several references, any bind reference on a service with a read-only root (its filesystem cannot receive an upload), and a named volume with several references or a read-only-root reference. Hidden tests never enter the agent environment; grading carries them to the environment it runs in, and the agent sandbox receives only the declared task inputs, public instruction and writable state. The grading loop carries the agent's artifacts to a separately declared verifier role the same way; otherwise grading uses the agent environment.

A volume that starts with content is seeded before the trial creates any instance, all such volumes at once, through the work storage's `FileRoot` (`flotilla.storage`): the content is written as the volume's one writer, or as root when it has several or none. Each mount the core asks for names every identity that writes the volume (`SharedVolume.writers`); making the volume writable for each of them before its service starts is the backend's. A storage driver decides how it reaches its storage; the OpenSandbox work storage runs each file operation in a storage sandbox, an ordinary instance of the storage image labeled with the launch and the `storage` role, mounting the work root and deleted when the operation ends. A storage that cannot be reached is an infrastructure error of the `prepare` stage; a source the client cannot copy is the task's own error.

Launch directories stay on shared storage after a run. `Flotilla.close()` stops the processes, deletes the sandboxes and confirms the deletions by label; it does not touch `launches/`. `flotilla gc` collects `launches/<launch>`, with every trial directory below it, once two observations `gc_window` apart both list no unit of the launch — a client that crashed and one that closed are collected the same way.

The storage image is a scratch image with one pinned BusyBox, not a Compose executable, a builder or push credentials: Flotilla reads images, it does not write them. No automatic DinD, protocol fallback or credential baking is performed. Offline tests do not establish real platform acceptance or a compatible published image.

GC uses two observations and list-visibility bounds to avoid collecting a live owner: a launch with a unit at either observation is alive and never a candidate, a failed listing abandons the round, and a live launch with no unit at both observations loses only its directory, which its next trial's mount creates again. Explicit GC handles abandoned resources after crashes; it is not a scheduler inside the runtime.

Reading entry points: `client.py`, `flow/run.py`, `compose/definition.py`, `runtime/client.py`, `compose/plan_task.py`, `core/trial.py`, `core/reaper.py`, the protocol files `platform/lifecycle.py`, `platform/execution.py`, `platform/files.py`, `platform/network.py` and `platform/base.py`, and `platform/fileroot.py`. The public `flotilla.testing` package provides clocks, fake registries, a fake platform that models the shared tree but not a unit's own filesystem, and a task harness that drives a real environment through open, transfer and grading, for downstream contract tests; it ships in the wheel, and runtime packages never import it. See [the SDK surface](SDK.md) for what may be imported and the stability commitments, [the API](API.md) for user contracts, [OpenSandbox](backends/opensandbox.md) for protocol details, and [integration guide](Integration_Guide.md) for the testing surface.

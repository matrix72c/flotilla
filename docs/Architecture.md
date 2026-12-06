# Architecture

## Terminology

| Term | Meaning |
|---|---|
| Task | A directory the run names: `task.toml`, an `environment/` Compose project, `instruction.md`, and `tests/` |
| Trial plan | What a task resolves to: one unit per service, with its image, resources, mounts, uploads, network and dependencies |
| Environment | One running instance of a task: a group of sandboxes, one per service |
| Service | One Compose service; the main service is `env.agent`, others are sidecars |
| Trial | Flotilla's internal unit for one environment's sandboxes, labels, and lifecycle |
| Launch | One running Flotilla client process; every resource it creates carries its launch ID |
| Storage sandbox | A temporary sandbox of the storage image, mounting a directory of shared storage for the moments a process has to act on it directly: a trial creates one on its own trial directory to arrange a volume no unit's root can; `flotilla gc` and `flotilla probe` create one on the work root. Deleted as soon as its caller is done with it |
| BusyBox | The pinned static binary shipped in the package and written into every unit at `/.flotilla/bin/busybox` once it runs; every command goes through it |
| Dataset | A directory of task directories; ordinary files, named by the run rather than declared in a spec |
| Upload | A file or directory the client writes into a sandbox itself: a single-file source, a bind source with one reference or all references read-only, and Compose secrets and configs |
| Actor | A role that runs one agent process in one service; a task without `[[actors]]` has one, `main` |
| Harness | The consumer's object that starts and stops an Actor's process; the flow calls it once per Actor |
| Verdict | The one result of a run (`verdict.json`): `scored` with its rewards, or `infra` or `invalid` with the phase, the origin and the reason |
| Grading | The phase after the Actors: evidence is collected, then the task's tests run in the environment the task's declaration picks -- the agent environment, or a separate verifier environment -- and write rewards |
| Isolation evidence | What `flotilla probe` measured, in memory for the length of the run: seven properties a deployment can lack silently, plus what was observed for each |
| Waiver | An isolation property the operator accepts running without, named in `security.accept_insecure`; the probe exits nonzero on any gap not named there |
| execd | The OpenSandbox daemon inside each sandbox that runs commands and transfers files |
| GC | Explicit collection of resources left by crashed launches (`flotilla gc`) |

## Layers

Bottom up; each layer may import the layers below it, and the import contracts in
`pyproject.toml` (CI runs `lint-imports`) refuse the rest:

| Layer | What it owns | Enforced by |
|---|---|---|
| `models` | The vocabulary every layer passes around: plans, verification shapes, errors | `models is the bottom of the graph` |
| `platform` | The sandbox contract: the `Lifecycle`, `Execution`, `Files` and `Network` protocols, composed into `Platform` by `platform.base`, and the backends behind it | `platform does not depend on core` |
| `core` | Trial lifecycle: labels, renewal, reconciliation, cleanup, capacity, transfers | `core depends only on platform.base` |
| `compose` | Task resolution: Compose project in, `TrialPlan` out; offline and stateless | `compose resolves tasks and nothing else`, `offline path (compose) does not call the platform` |
| `runtime` | Admission, environment handles, monitoring, the maintenance loop | `runtime does not plan or grade tasks`, `runtime does not import adapters`, `runtime does not inspect` |
| `config` | The platform spec; plans tasks lazily through `plan_for` | the `compose` and `runtime` contracts above, read from below |
| `deployment` | The consumer entry point; wraps `config` in `plan`, `plan_environment`, clients, validation | `integrations, probe, cli, and testing are outermost` |
| `verifier` | The grading SDK: what `tests/setup.py`, `collect.py` and `verify.py` import | `verifier does not depend on flow` |
| `flow` | One task's run end to end: planning with the consumer's harnesses, the nine steps, the verdict | listed by the `core`, `models`, `compose` and `runtime` contracts |
| integrations, probe, cli, testing | Consumers of the whole stack; nothing internal imports them | same contract |

Two edges are deliberately lazy rather than forbidden: `config` imports `compose` and
`deployment` imports `compose.task` only inside the functions that need them, so importing a
spec (for `flotilla gc`, a probe, or metadata use) does not pull the Compose parser in.

## Components

```mermaid
flowchart LR
    Tasks[Task directory] --> Plan[PlatformConfig.plan_for: TrialPlan]
    Registry[(Registry image configs)] --> Plan
    Plan --> Open[fleet.open]
    Open --> Upload[Client uploads task files]
    Upload --> Platform[Platform protocol]
    Open --> API[Environment]
    API --> Manager[Runtime manager]
    Manager --> Core[Lifecycle core]
    Core --> Platform
    Platform --> Backend[OpenSandbox]
    Platform --> Plugin[Backend plugins]
    Flow[flow.run: one task's run] --> Plan
    Flow --> Open
    Flow --> API
    Flow --> Verifier[verifier: grading SDK]
    Harness[Consumer's harness] --> Flow
    Harbor[Harbor adapter] --> Open
```

`compose` reads a task directory and resolves it into a `TrialPlan`: it loads the Compose project itself, normalizes it into Flotilla's supported subset with a finding per rejected field, and reads each image's config from the registry, pinning a tag to the digest it names. `compose/definition.py` reads the task's `task.toml` into a `TaskDefinition` — its Actors, its grading scripts and the checks that need no platform — which `flow` then plans per environment. `PlatformConfig.plan_for` is the single planning entry point — it binds a task to the platform's shape and resources — and `Deployment.plan` wraps it for consumers. This is a local computation, so it writes nothing and can be run over a whole dataset before any sandbox exists. A task graded in a separate verifier environment is two plans, opened one after the other. `flotilla.flow.run` drives the whole of one run over this stack -- planning with the consumer's harnesses, opening, the Actors, collect, verify, the verdict ([Task flow](Task_Flow.md)); the harbor adapter drives the same runtime in harbor's own loop. See [Running tasks](Native_Tasks.md) for the task-file trust boundary.

`runtime` owns admission, environment handles, monitoring, and cleanup. Each client has one maintenance loop in a separate thread. Diagnostic callbacks use a bounded dispatcher thread; local file reads use owned thread work that is joined when the client closes.

`backends` defines the settings table and the `Backend` protocol; `BACKENDS` in the `flotilla/config` package selects the platform: the built-in OpenSandbox backend or another in-tree backend, and every caller (runtime, probe, GC) constructs it through `PlatformConfig.build_platform`. The OpenSandbox backend runs few listings at a time and pauses for a growing interval after repeated failures, so a listing the platform keeps failing cannot hold the connections that create, get and renew need. See [Writing a backend](Writing_a_Backend.md).

`core` depends on the Platform protocol and the injected Clock, and keeps no sandbox of its own: every instance it creates is a trial's unit or a storage sandbox. Launch and trial labels allow reconciliation after uncertain creates; a create response timeout does not imply that creation failed. A unit whose create failed is deleted and recreated after growing waits (30 s doubling to 240 s); the trial fails when the waits run out or the failure is not retryable. Startup gates on the dependencies' actual state. Cleanup releases capacity only after deletion is confirmed.

A ready environment has a finite lifetime. Operations verify ownership and service health. Cancellation tracks remote execution attempts, interrupts identified commands, and confirms their status. If stopping cannot be proved, the environment becomes unusable and deletion takes over. Background-result delivery has the same responsibility. Commands are never replayed automatically.

Shared storage separates read-only input roots and launch-owned trial directories at `launches/<launch>/<trial>`. `launches/` is Flotilla's own. Task files live on the client, not on shared storage: a bind source that is a single file, a bind group with one reference or with every reference read-only, and a named volume with one writable-root reference (an empty directory, nothing copied) are uploads into each sandbox that references them, each file one request on the platform's file interface. What becomes trial-owned storage is a writable bind group with several references, any bind reference on a service with a read-only root (its filesystem cannot receive an upload), and a named volume with several references or a read-only-root reference. Hidden tests never enter the agent environment; grading carries them to the environment it runs in, and the agent sandbox receives only the declared task inputs, public instruction and writable state. The grading loop carries the agent's artifacts to a separately declared verifier role the same way; otherwise grading uses the agent environment.

The platform creates a trial directory with the first instance that mounts it; a volume nothing mounts is never created. Prepare then works per volume, all volumes at once, and runs no command when the platform declared the mount point's ownership for every writer, the writers share one identity and none runs on the privileged runtime. Otherwise the first writer in plan order owns the directory: a writer changes the owner as root through its own mount of the volume (ordinary units are tried before privileged ones, and the next unit whose root can is tried when one's cannot), and a storage sandbox — an ordinary instance of the storage image, labeled with the launch, the trial and the `storage` role, mounting the trial directory — does it when none can or when no unit mounts the volume writable. A unit's content is written as that first writer's identity, as root when there is no writer, and is opened to every identity (`chmod a+rwX` on the volume itself and `chmod -R a+rwX` on each entry below it except execd's own `opensandbox-execd` directory, which a unit mounting the volume at `/tmp` has at its top level) when the writers' identities differ or one of them runs on the privileged runtime, whose root does not own storage created outside it. A storage sandbox that cannot be created is an infrastructure error of the `prepare` stage; a source the client cannot copy is the task's own error.

Launch directories stay on shared storage after a run. `Flotilla.close()` stops the processes, deletes the sandboxes and confirms the deletions by label; it does not touch `launches/`. `flotilla gc` collects `launches/<launch>`, with every trial directory below it, once two observations `gc_window` apart both list no unit of the launch — a client that crashed and one that closed are collected the same way.

The storage image is a scratch image with one pinned BusyBox, not a Compose executable, a builder or push credentials: Flotilla reads images, it does not write them. No automatic DinD, protocol fallback or credential baking is performed. Offline tests do not establish real platform acceptance or a compatible published image.

GC uses two observations and list-visibility bounds to avoid collecting a live owner: a launch with a unit at either observation is alive and never a candidate, a failed listing abandons the round, and a live launch with no unit at both observations loses only its directory, which its next trial's mount creates again. Explicit GC handles abandoned resources after crashes; it is not a scheduler inside the runtime.

Reading entry points: `flow/run.py`, `compose/definition.py`, `runtime/client.py`, `compose/plan_task.py`, `core/trial.py`, `core/reaper.py`, the protocol files `platform/lifecycle.py`, `platform/execution.py`, `platform/files.py`, `platform/network.py` and `platform/base.py`, and `platform/fileroot.py`. The public `flotilla.testing` package provides clocks, fake registries, a fake platform that models the shared tree but not a unit's own filesystem, and a task harness that drives a real environment through open, transfer and grading, for downstream contract tests; it ships in the wheel, and runtime packages never import it. See [the SDK surface](SDK.md) for what may be imported and the stability commitments, [the API](Runtime_API.md) for user contracts, [OpenSandbox](backends/opensandbox.md) for protocol details, and [integration guide](Integration_Guide.md) for the testing surface.

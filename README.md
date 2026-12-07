# Flotilla

[![CI](https://github.com/matrix72c/flotilla/actions/workflows/ci.yml/badge.svg)](https://github.com/matrix72c/flotilla/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)

**Run a multi-service Compose task as isolated attempts on a sandbox platform.**

Flotilla reads a task directory, resolves it into one sandbox per service, uploads the task's files
into them, connects them under an explicit network policy, and cleans up its private state
afterwards. Resolving a task is a local computation: it reads the task's own files plus each
image's config from the registry, and writes nothing it later reads back. There is no build step,
no intermediate artifact to publish, and no dataset staging area.

```mermaid
flowchart LR
    subgraph task["<task>/environment/docker-compose.yaml"]
        m[main]
        c[cache]
    end
    task --> F["plan()<br/>parse Compose · read image configs"]
    F --> P
    subgraph P["Sandbox platform"]
        direction LR
        sm["sandbox: main"] <--> sc["sandbox: cache"]
    end
```

## Example

A task is a directory with a `task.toml` and an `environment/` directory. A multi-service task has a Compose file there; a single-service task can
instead name its image in `task.toml` as `[environment].docker_image`. Images are published and named
by digest, and nothing is built:

```text
task/
  instruction.md
  tests/test.sh            # required Harbor verifier script
  task.toml               # Harbor task configuration
  environment/
    docker-compose.yaml
```

```yaml
services:
  main:
    image: alpine@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc   # alpine:3.20
    depends_on:
      cache:
        condition: service_healthy
  cache:
    image: redis@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe    # redis:7-alpine
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 2s
      retries: 15
```

The run names that directory, wherever it is: Flotilla reads it on the client and uploads what each
service needs. Nothing is generated in between, so what runs is the tree you have.

A deployment is a platform's TOML file. Whoever runs your sandbox platform gives you its values; put
the file next to the rest of your configuration, and the schema tells you what is missing:

```toml
# platform.toml
backend = "opensandbox"

[opensandbox]
endpoint = "https://sandbox.example.com"
credential_env = "SANDBOX_CREDENTIAL"

[opensandbox.network]
sandbox_cidrs = ["10.42.0.0/16"]

[storage]
host_path = "/shared"

[storage.sandbox]
image = "registry.example.com/team/flotilla-storage@sha256:..."
```

See [Running tasks](docs/Native_Tasks.md) for path binding and [Deployment](docs/Deployment.md) for credentials and the storage image.

```python
import asyncio
import time
from pathlib import Path

from flotilla import ActorReport, Flotilla, HarnessCapabilities, PlatformConfig, RunConfig


class Ping:
    """A harness: the Actor's process, here one command in the Actor's service."""

    capabilities = HarnessCapabilities()
    mounts = ()

    async def run(self, actor, service, out):
        started = time.monotonic()
        pong = await service.exec(["redis-cli", "-h", "cache", "ping"], timeout=30)
        print(pong.stdout.decode().strip())
        return ActorReport("completed" if pong.exit_code == 0 else "failed", time.monotonic() - started)


async def main():
    config = PlatformConfig.from_toml("platform.toml")
    async with Flotilla(config) as client:
        run = RunConfig(run_id="demo-1", output_dir=Path("runs/demo-1"), harnesses={"main": Ping()})
        verdict = await client.run(Path("tasks/demo/redis"), run)
    print(verdict.status, verdict.rewards)


asyncio.run(main())
```

`client.run` plans the task directory, opens one sandbox per service, uploads the task's own files
before its services start, runs each Actor through the harness you supply, then collects, verifies,
writes `verdict.json` and releases everything. `client.plan(task_dir, run_config)` is the planning
step alone: a local computation, so a caller can check a whole set of tasks before spending a sandbox
on any of it. See [task flow](docs/Task_Flow.md).

## Features

- **Compose semantics, checked up front.** `depends_on` with health conditions, healthchecks, multiple and internal networks, aliases, named volumes, bind mounts, `env_file`, `.env` interpolation, resource limits, and `user`. Every key is classified as equivalent, warned, or rejected, and a rejected key fails the task with its field path before anything is created. The Compose subset is parsed by Flotilla itself, with no `docker compose` binary; `flotilla inspect` shows the result locally. See [Compose support](docs/Compose_Support.md).
- **Explicit isolation.** Network policies are compiled from the Compose networks and the deployment's egress policy: none, an allowlist, or any. A task can turn off internet access entirely. Enforcing the result is the sandbox platform's job: Flotilla sends the policy and does not measure whether it holds.
- **Confirmed cleanup.** Every sandbox and directory is labeled with its owner. A lost create response is reconciled, a cleanup is clean only once every deletion it owns is confirmed, and `flotilla gc` collects what a crashed process left behind.
- **No silent replays.** A command is never sent twice. `timed_out=True` means the remote process was confirmed stopped; if that cannot be confirmed, you get `ExecOutcomeUnknown` and the environment is retired.
- **Built for many concurrent environments.** The caller decides how many environments are open at once; the backend paces its own create, delete and command requests, and the client renews sandboxes and applies per-service resource defaults for every environment it opens.
- **Pluggable backends.** OpenSandbox is built in, and a Docker backend runs tasks on a local Docker daemon for development and tests. Another backend lives in the source tree and is added to the `BACKENDS` table in the `flotilla/config` package; see [Writing a backend](docs/Writing_a_Backend.md).

## Get started

Flotilla runs on **Linux x86_64 with Python 3.12**. A task's `task.toml` is Harbor's format, which
Flotilla reads itself; nothing needs Harbor, Docker, a Compose binary or a GPU stack. A
deployment's one-time setup is in the [deployment guide](docs/Deployment.md).

```sh
git clone https://github.com/matrix72c/flotilla.git
cd flotilla
python -m pip install .
```

The distribution, import name and CLI are `flotilla`. Install from this repository or a wheel built from a fixed commit; **do not run bare `pip install flotilla`**, which selects an unrelated public PyPI project. Use a fresh environment when migrating from `flotilla-compose`; the two distributions must not share an environment because they own the same Python module.

Then pick a path:

| You have | Start with |
|---|---|
| One Linux machine with Docker, and want to try it | [Local quick start](docs/Local_Quick_Start.md): run OpenSandbox and Flotilla on one machine |
| Deployment values from whoever runs your sandbox platform | [Quick start](docs/Quick_Start.md): write a task and run it from Python |
| Harbor tasks such as Terminal-Bench | [Running tasks](docs/Native_Tasks.md): run Harbor-format tasks from Python |
| A sandbox platform to set up for your team | [Deployment guide](docs/Deployment.md) |

## Documentation

**Using Flotilla**

- [Quick start](docs/Quick_Start.md): write a multi-service task and run it.
- [Running tasks](docs/Native_Tasks.md): task layout, task files, and `flotilla inspect`.
- [Task flow](docs/Task_Flow.md): one run end to end -- the modules, the nine steps, verdicts and the grading SDK.
- [Client and harness API](docs/API.md): the client, the service handle a harness gets, timeouts, cancellation, and errors.
- [Compose support](docs/Compose_Support.md): which Compose keys are supported, approximated, or rejected.

**Operating a deployment**

- [Deployment guide](docs/Deployment.md): one-time setup of the storage image and feature enablement.
- [Configuration reference](docs/Configuration.md): every field of a deployment spec.
- [OpenSandbox backend](docs/backends/opensandbox.md): the execd protocol, storage/network mapping, and read-only rootfs, tmpfs and shared memory.
- [Docker backend](docs/backends/docker.md): one container per service on a local daemon; what it maps and what it refuses.

**Extending Flotilla**

- [SDK surface](docs/SDK.md): what may be imported from `flotilla`, `flotilla.verifier` and `flotilla.testing`, and the stability commitments.
- [Integration guide](docs/Integration_Guide.md): use Flotilla from an evaluation runner or RL framework.
- [Writing a backend](docs/Writing_a_Backend.md): support another sandbox platform.
- [Architecture](docs/Architecture.md): internals and terminology.

## Status

Flotilla is alpha software. The supported targets are Linux x86_64, Python 3.12 and the OpenSandbox backend with execd release 1.1.1 or later. APIs and configuration may change between minor versions before 1.0; the commit history records each change.

## Contributing

Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md). This project follows a [code of conduct](CODE_OF_CONDUCT.md).

## License

Flotilla is licensed under the [Apache License 2.0](LICENSE). The storage image includes BusyBox, which is licensed under GPLv2; see [third-party components](THIRD_PARTY.md).

# Flotilla

[![CI](https://github.com/matrix72c/flotilla/actions/workflows/ci.yml/badge.svg)](https://github.com/matrix72c/flotilla/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)

[English](README.md) | [中文](README_zh.md)

**Run a multi-service Compose task as one isolated attempt on a sandbox platform.**

Flotilla reads a task directory, resolves it into one sandbox per service, uploads the task's files into them,
connects them under an explicit network policy, runs the task's agent through a harness you supply, grades it, writes
`verdict.json`, and deletes what it created. Planning is a local computation: it reads the task's own files plus each
image's config from the registry and writes nothing it later reads back. There is no build step, no Compose or Docker
executable, and no dataset staging area.

![One trial: the task directory, the deployment file and the run config go through a local plan, then
four phases act on one sandbox per service, and the trial ends in a Reward](docs/overview.svg)

## Example

A task is a directory with a `task.toml` and an `environment/` directory. A multi-service task has a Compose file
there; a single-service task can name its image in `task.toml` as `[environment].docker_image`. Images are published
and named by digest, and nothing is built:

```text
task/
  instruction.md
  tests/test.sh            # the Harbor verifier script
  task.toml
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

A deployment is a platform's TOML file. Whoever runs your sandbox platform gives you its values; put the file next to
the rest of your configuration, and the schema tells you what is missing:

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

A harness drives the Actor: it is your agent's process, and it gets that one service's files and execution.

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

`client.run` plans the task directory, opens one sandbox per service, uploads the task's files before its services
start, runs each Actor through its harness, then collects, verifies, writes `verdict.json` and releases everything.
`client.plan(task_dir, run_config)` is the planning step alone, so a whole dataset can be checked before spending a
sandbox on any of it.

## Features

- **Compose semantics, checked up front.** `depends_on` with health conditions, healthchecks, networks, aliases,
  volumes, bind mounts, `env_file`, `.env` interpolation, resource limits and `user`. Every key is classified as
  supported, approximated or rejected; a rejected key fails the task with its field path before anything is created.
  Compose is parsed by Flotilla itself — no `docker compose` binary — and `flotilla inspect` shows the result
  locally.
- **Explicit isolation.** Network policies are compiled from the task's networks and phases: none, an allowlist, or
  any. Enforcing them is the sandbox platform's job; Flotilla sends the policy and does not measure whether it holds.
- **Confirmed cleanup.** Every sandbox and directory carries its owner's labels. A lost create response is reconciled,
  a cleanup is clean only once every deletion it owns is confirmed, and `flotilla gc` collects what a crashed process
  left behind.
- **No silent replays.** A command is never sent twice. `timed_out=True` means the remote process was confirmed
  stopped; when that cannot be confirmed you get `ExecOutcomeUnknown` and the environment is retired.
- **Built for many concurrent environments.** The caller decides how many run at once; the backend paces its own
  create, delete and command requests, and the client renews sandboxes and applies per-service resource defaults for
  every environment it opens.
- **Pluggable backends.** OpenSandbox is built in; a Docker backend runs tasks on a local daemon for development and
  tests. A new backend implements one protocol and is registered in the `BACKENDS` table.

## Get started

Flotilla runs on **Linux x86_64 with Python 3.12**. It reads Harbor's `task.toml` itself; nothing needs Harbor, Docker,
a Compose binary or a GPU stack.

```sh
git clone https://github.com/matrix72c/flotilla.git
cd flotilla
python -m pip install .
```

The distribution, import name and CLI are `flotilla`. Install from this repository or a wheel built from a fixed
commit; **do not run bare `pip install flotilla`**, which selects an unrelated public PyPI project.

A task's images must be published where the platform can pull them, by digest or by tag (a tag is pinned when the
task is planned). `flotilla inspect --config platform.toml TASK...` plans a whole dataset the way a run would and
exits nonzero if any task would not open. `flotilla gc --config platform.toml` collects launches a crashed client
left behind.

## Documentation

- [DESIGN.md](DESIGN.md) / [DESIGN_zh.md](DESIGN_zh.md) — the design: task protocol, platform contract, storage,
  planning, one run, the interface and layers, how to add a backend.
- [REFERENCE.md](REFERENCE.md) / [REFERENCE_zh.md](REFERENCE_zh.md) — look-up material: Compose keys and task layout,
  deployment fields, the client and harness API, the CLI, backend mechanics, and what a deployment must provide.

## Status

Flotilla is alpha software. Supported targets are Linux x86_64, Python 3.12 and the OpenSandbox backend with execd
release 1.1.1 or later. APIs and configuration may change between minor versions before 1.0; the commit history
records each change.

## Contributing

Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Report vulnerabilities privately as described in
[SECURITY.md](SECURITY.md). This project follows a [code of conduct](CODE_OF_CONDUCT.md).

## License

Flotilla is licensed under the [Apache License 2.0](LICENSE). The storage image includes BusyBox, which is licensed
under GPLv2; see [third-party components](THIRD_PARTY.md).

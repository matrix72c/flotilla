# Flotilla

[![CI](https://github.com/pjlab-model-safety/flotilla/actions/workflows/ci.yml/badge.svg)](https://github.com/pjlab-model-safety/flotilla/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)

[English](README.md) | [中文](README_zh.md)

**Run multi-agent, multi-service Harbor tasks on sandbox platforms that only give you single containers: one sandbox
per service, no Docker-in-Docker.**

Flotilla reads Harbor task directories as they are. It gives every Compose service its own sandbox, wires them
together under the task's network policy, and runs one agent per Actor, so a developer and a reviewer, or a picker
and an inspector, work in the same environment at the same time and are scored separately.

![One trial: the task directory, the deployment file and the run config go through a local plan, then
four phases act on one sandbox per service, and the trial ends in a Reward](docs/overview.svg)

## Why Flotilla

If you run Harbor tasks on a cloud sandbox platform, you have probably hit these:

| | Harbor on E2B, Modal, Daytona, GKE | Flotilla |
|---|---|---|
| A multi-service task | `docker compose` inside one sandbox (Docker-in-Docker) | One sandbox per service, connected by Flotilla |
| What the platform must allow | A Docker daemon inside the sandbox | Plain containers with command and file APIs |
| Services' resources and network | All services share one sandbox's CPU and memory; in Modal's DinD mode, one host network | Each service has its own size; services reach each other by name on the task's networks, as in Compose |
| Agents per trial | One | Several Actors, one per service, each with its own instruction, Skills, MCP servers and time limit |
| Rewards | Per trial | Per trial and per Actor |

Flotilla is not a fork of Harbor and does not import it. It implements the task format itself, field by field
([DESIGN.md](DESIGN.md#22-harbor-field-support-enumeration) lists what is supported and what is refused). A Harbor
task that names published images runs here without edits. Keep using Harbor for its agents and dataset registry;
use Flotilla where the tasks have to run.

## Several agents in one task

Add `[[actors]]` to `task.toml`. Each Actor runs in one service; the other services are sidecars.

```toml
# task.toml
[task]
name = "demo/review-a-fix"

[verifier]
timeout_sec = 600

[[actors]]
name = "developer"
service = "dev"
instruction = "instructions/develop.md"
workdir = "/repo"
timeout_sec = 1800

[[actors]]
name = "reviewer"
service = "review"
instruction = "instructions/review.md"
workdir = "/repo"
timeout_sec = 1800
skills_dir = "/skills"
skills = ["skills/code-review"]     # uploaded into /skills before the reviewer starts
```

```yaml
# environment/docker-compose.yaml
services:
  dev:                                   # the developer's sandbox
    image: registry.example.com/demo/app:1.4
    volumes: [repo:/repo]
    depends_on:
      db: {condition: service_healthy}
  review:                                # the reviewer's sandbox, same repository
    image: registry.example.com/demo/app:1.4
    volumes: [repo:/repo]
  db:                                    # a sidecar both reach as `db`
    image: postgres:16
    environment: {POSTGRES_PASSWORD: demo}
    healthcheck:
      test: ["CMD", "pg_isready", "-U", "postgres"]
      interval: 2s
      retries: 30
volumes:
  repo: {}
```

This is three sandboxes, a volume shared by two of them, and one network. Once both Actors have stopped,
`tests/collect.py` saves the evidence and `tests/verify.py` scores it; both can reach every service, so each Actor
gets its own reward:

```python
# tests/collect.py
async def collect(ctx):
    await ctx.actor("reviewer").save("/repo/REVIEW", "review.txt")
```

```python
# tests/verify.py
async def verify(ctx):
    tests = await ctx.service("dev").run(["make", "-C", "/repo", "test"], timeout=300)
    fixed = int(tests.exit_code == 0)
    review = ctx.artifact("review.txt")
    approved = review is not None and review.read_text().strip() == "approve"
    right = int(approved == bool(fixed))
    return ctx.result(
        {"fixed": fixed},
        by_actor={"developer": {"reward": fixed}, "reviewer": {"reward": right}},
    )
```

You bring the agent. A harness is an object that starts your agent's process in its Actor's service; bind one per
Actor and run:

```python
import asyncio
import time
from pathlib import Path

from flotilla import ActorReport, Flotilla, HarnessCapabilities, PlatformConfig, RunConfig


class MyAgent:
    capabilities = HarnessCapabilities(skills=True)  # planning refuses an Actor that needs more
    mounts = ()

    async def run(self, actor, service, out):
        started = time.monotonic()
        done = await service.exec(["my-agent", "--prompt", actor.instruction], cwd=actor.workdir, env=dict(actor.env))
        return ActorReport("completed" if done.exit_code == 0 else "failed", time.monotonic() - started)


async def main():
    async with Flotilla(PlatformConfig.from_toml("platform.toml")) as client:
        run = RunConfig(
            run_id="review-1",
            output_dir=Path("runs/review-1"),
            harnesses={"developer": MyAgent(), "reviewer": MyAgent()},
        )
        verdict = await client.run(Path("tasks/review-a-fix"), run)
    print(verdict.status, verdict.rewards, verdict.by_actor)


asyncio.run(main())
```

A Harbor task without `[[actors]]` is one Actor named `main`; bind `harnesses={"main": ...}` and nothing else changes.

## What you get

- **No zero rewards from broken infrastructure.** A trial ends `scored`, `infra` or `invalid`. Only `scored` has
  rewards, and every failure names its phase, whose code failed (`task`, `harness`, `platform`, `flow`) and whether a
  rerun can help. A dead sandbox never enters your training data as a 0.
- **Check a whole dataset before spending a sandbox.** Planning is local: it reads the task files and each image's
  config from the registry. `flotilla validate --config platform.toml TASK...` plans every task the way a run would
  and scans its uploads. Supply parameters with repeated `--param KEY=VALUE`. Add `--runtime` to spend platform
  resources on real runs: each Actor does nothing, and a run passes if graded, even with the expected reward of 0.
  Set parallel tasks with `--concurrency N`, attempts per task with `--repeat N` and the startup budget with
  `--startup SECONDS`. Either mode exits nonzero on failure.
- **Compose, parsed by Flotilla.** `depends_on` with health conditions, healthchecks, networks and aliases, volumes,
  bind mounts, `env_file`, `.env` interpolation, resource limits, `user`. Every key is supported, approximated or
  rejected up front. No `docker compose` binary.
- **Reproducible by construction.** Nothing is built. A tag is pinned to its digest at planning, and the verdict
  records a hash of the task as it was graded.
- **Nothing leaks, nothing runs twice.** Every sandbox carries its owner's labels, cleanup counts as done only when
  each deletion is confirmed, and `flotilla gc` collects what a crashed process left. A command is never resent; when
  its outcome cannot be confirmed, the environment is retired.
- **Made for RL rollouts.** The caller decides how many trials run at once. The backend paces its create, delete and
  command requests, the client renews sandboxes, and an Actor's time limit is enforced by Flotilla, not by the agent.
- **Pluggable backends.** OpenSandbox for production, Docker for a laptop and for tests. A new backend implements one
  protocol ([DESIGN.md](DESIGN.md#chapter-11-adding-a-backend)).

## Get started

Flotilla runs on **Linux x86_64 with Python 3.12**. It needs no Harbor, Docker, Compose binary or GPU stack.

```sh
git clone https://github.com/pjlab-model-safety/flotilla.git
cd flotilla
python -m pip install .
```

Install from this repository or a wheel built from a fixed commit. **Do not run bare `pip install flotilla`**: that
name on PyPI is an unrelated project.

Your platform operator gives you a deployment file:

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

Publish the task's images where the platform can pull them, run `flotilla validate` over the dataset, then run trials
with `client.run`. Each trial writes `verdict.json`, each Actor's files under `actor/<name>/` and the collected
evidence under `artifacts/` in its output directory.

## Documentation

- [DESIGN.md](DESIGN.md) / [DESIGN_zh.md](DESIGN_zh.md) — the design: task protocol and its extensions, platform
  contract, storage, planning, one trial, the interface and layers, how to add a backend.
- [REFERENCE.md](REFERENCE.md) / [REFERENCE_zh.md](REFERENCE_zh.md) — look-up material: Compose keys and task layout,
  deployment fields, the client and harness API, verifier scripts, the CLI, backend mechanics.

## Status

Flotilla is alpha software. Supported targets are Linux x86_64, Python 3.12 and the OpenSandbox backend with execd
release 1.1.1 or later. Multi-step Harbor tasks (`[[steps]]`) are not supported yet. APIs and configuration may change
between minor versions before 1.0.

## Contributing

Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Report vulnerabilities privately as described in
[SECURITY.md](SECURITY.md). This project follows a [code of conduct](CODE_OF_CONDUCT.md).

## License

Flotilla is licensed under the [Apache License 2.0](LICENSE). The storage image includes BusyBox, which is licensed
under GPLv2; see [third-party components](THIRD_PARTY.md).

# Quick start

This tutorial writes a directory of Harbor tasks, names one task to run, and runs it using the
installed Flotilla package. It assumes deployment values from whoever runs your sandbox platform
and platform credentials. See [Compose support](Compose_Support.md) for which Compose keys are
supported.

## 1. Write the platform file

Install this repository's fixed commit in a Python 3.12 Linux x86_64 environment. Nothing needs Docker
or a Compose binary. Do not install the unrelated public PyPI `flotilla` project.

A platform is a TOML file. Whoever runs your sandbox platform gives you its values; commit it next to
the rest of your configuration, and the schema (see [Configuration](Configuration.md)) tells you what
is missing. Credentials stay in environment variables the file names, never in the file itself.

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

## 2. Point the run at your tasks

A dataset is a directory of task directories; keep it wherever the client can read it. Nothing is
published or staged: the run names a task directory, and Flotilla uploads what each service needs
into its sandbox. Every image is named by digest or tag (`repo@sha256:...`, `repo:tag`; a tag is
pinned when planned) and must declare a root `USER`.
See [Running tasks](Native_Tasks.md) for the task layout and binding rules.

## 3. Run

```python
import asyncio
import time
from pathlib import Path

from flotilla import ActorReport, Flotilla, HarnessCapabilities, PlatformConfig, RunConfig


class Whoami:
    """A harness: what the Actor does, here one command in its service."""

    capabilities = HarnessCapabilities()
    mounts = ()

    async def run(self, actor, service, out):
        started = time.monotonic()
        result = await service.exec(["id"], timeout=30)
        print(result.stdout.decode())
        return ActorReport("completed" if result.exit_code == 0 else "failed", time.monotonic() - started)


async def main():
    config = PlatformConfig.from_toml("platform.toml")
    roots = sorted(path.parent for path in Path("tasks").rglob("task.toml"))
    async with Flotilla(config) as client:
        check = RunConfig(run_id="check", output_dir=Path("runs/check"))
        for task_dir in roots:
            plan = client.plan(task_dir, check)  # creates nothing; raises Refused on a task that cannot run
            print(task_dir, sorted(plan.run.services))
        for task_dir in roots:
            out = Path("runs") / task_dir.name
            run = RunConfig(run_id=task_dir.name, output_dir=out, harnesses={"main": Whoami()})
            verdict = await client.run(task_dir, run)
            print(task_dir, verdict.status)


asyncio.run(main())
```

Your own selection decides which task directories to run and how often, so duplicates stay duplicate
runs. The task files each service declares are uploaded before its services start.

The environment starts services according to the task's dependency and healthcheck rules, using the
resolved application UID/GID/env/cwd. The harness then runs the Actor; the tests grade what it left and
the verdict goes to `verdict.json` under the run's `output_dir`; see [task flow](Task_Flow.md). Closing
waits for confirmed cleanup. Infrastructure and cleanup failures are not task scores.

## What a harness can do

A harness gets the handle of the service its Actor runs in:

```python
await service.exec(["ls", "-l", "/"], timeout=10)
await service.mkdir("/tmp/work", uid=1000, gid=1000)
process = await service.start_process(["my-agent"], stdin="/tmp/task.md", stdout="/tmp/work/out.json")
await service.download_file("/tmp/work/out.json", Path("out.json"))
```

Only use writable paths the task declares. See [the client API](API.md) for identities,
timeouts, cancellation, background processes and `ExecOutcomeUnknown`.

## Next steps

- [Running tasks](Native_Tasks.md): task layout, task files and `flotilla inspect`.
- [Task flow](Task_Flow.md): one run from planning to `verdict.json`.
- [Integration guide](Integration_Guide.md): use Flotilla from an evaluation runner or RL framework.
- [Configuration](Configuration.md): every field of the platform file.
- [Compose support](Compose_Support.md): which Compose keys are supported.

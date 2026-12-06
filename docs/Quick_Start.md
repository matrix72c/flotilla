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

[storage_sandbox]
image = "registry.example.com/team/flotilla-storage@sha256:..."
```

## 2. Measure the deployment's isolation

Commands outside your process load the same file, because a crashed launch leaves nobody to call
the SDK:

```sh
flotilla probe --config platform.toml --env sandbox.env
```

The probe measures whether the restrictions a deployment can lack silently actually hold, and requires
confirmed cleanup. Run it once per deployment, before running any task on it.

## 3. Point the run at your tasks

A dataset is a directory of task directories; keep it wherever the client can read it. Nothing is
published or staged: the run names a task directory, and Flotilla uploads what each service needs
into its sandbox. Every image is named by digest or tag (`repo@sha256:...`, `repo:tag`; a tag is
pinned when planned) and must declare a root `USER`.
See [Running tasks](Native_Tasks.md) for the task layout and binding rules.

## 4. Execute

```python
import asyncio
from pathlib import Path

from flotilla import Deployment, OpenOptions


async def main():
    deployment = Deployment.from_toml("platform.toml")
    tasks = Path("tasks")
    roots = sorted(path.parent for path in tasks.rglob("task.toml"))
    async with deployment.client() as fleet:
        for task_dir in roots:
            plan = deployment.plan(task_dir, OpenOptions(startup_timeout=900, lifetime=600))
            async with fleet.environment(plan) as env:
                result = await env.agent.exec(["id"], timeout=30)
                print(result.stdout.decode())
    assert fleet.cleanup_report is not None and fleet.cleanup_report.clean


asyncio.run(main())
```

Your own selection decides which task directories to run and how often, so duplicates stay duplicate
runs. The task files each service declares are uploaded before its services start.

The environment starts services according to the task's dependency and healthcheck rules, using the
resolved application UID/GID/env/cwd. This is the runtime. To run a whole task -- an agent through
your harness, then the tests and a verdict -- use `flotilla.flow.run`; see
[task flow](Task_Flow.md). Harbor's own trial machinery drives the same runtime in its loop; see
[running harbor trials](Integration_Guide.md#running-harbor-trials). Closing waits for confirmed
cleanup. Infrastructure and cleanup failures are not task scores.

## Commands and files

Once an environment is open, its service APIs remain available:

```python
await env.agent.exec(["ls", "-l", "/"], timeout=10)
await env.agent.shell("printf '%s' hello > out.txt", cwd="/tmp", timeout=10)
await env.agent.download_file("/tmp/out.txt", Path("out.txt"))
```

Only use writable paths the task declares. See [Runtime API](Runtime_API.md) for identities,
timeouts, cancellation, background processes and `ExecOutcomeUnknown`.

## Next steps

- [Running tasks](Native_Tasks.md): task layout, task files and `flotilla inspect`.
- [Task flow](Task_Flow.md): `flotilla.flow.run` from planning to `verdict.json`.
- [Integration guide](Integration_Guide.md): use Flotilla from an evaluation runner or RL framework.
- [Configuration](Configuration.md): every field of the platform file.
- [Compose support](Compose_Support.md): which Compose keys are supported.

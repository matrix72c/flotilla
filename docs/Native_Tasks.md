# Running tasks

Flotilla owns the execution protocol. A task is a directory the run names; running it is a local
computation over that directory plus each image's config, so there is no build step, no
intermediate artifact and nothing Flotilla writes and reads back. The task format is Harbor's, and
Flotilla reads it itself. Installation is in the [README](../README.md#get-started); building the storage
image and binding storage are in the [deployment guide](Deployment.md).

## A task directory

```text
<task>/
  task.toml                       # [environment] image and resources, [verifier] env and timeout
  instruction.md                  # what the agent is asked to do
  environment/
    docker-compose.yaml           # the services, or omitted for a single-service task
    ...                           # bind sources, referenced relative to this directory
  tests/                          # hidden tests, staged only for verification
```

An `image:` may be `repo@sha256:...` or `repo:tag`. A tag is resolved when the task is planned
and pinned to that digest: every service in the plan then runs the image the tag named at that
moment, and the run record carries the digest. The plan, not the task, is what is reproducible.

A task declaring `build:`, or a single-service task with only a `Dockerfile` and no
`[environment].docker_image`, is refused. Publish the image first and name it; producing images is a
different job from running them.

Every image's own `USER` must be root (empty, `0`, `0:0` or `root`): the exec daemon is the sandbox
entrypoint. Declare the application identity with Compose `user`, numerically as `uid[:gid]`. A named
user is refused, because resolving it would mean reading the image's `/etc/passwd`.

Multi-step Harbor tasks are refused by the protocol itself — the lifecycle is one agent run plus one
verification — not by a consumer option.

A task may declare several Actors and replace the setup, collect and verify steps with its own
scripts without declaring a `schema_version`; [Task flow](Task_Flow.md#inputs-what-planning-reads) says what that takes.

## A dataset is just a directory

A dataset is a directory of task directories. It is not a deployment concept: nothing about it is
declared in the platform file, and the run names the task directory (or the dataset root) directly.
The client reads task files where they are; there is no per-dataset platform root and nothing is
staged between the directory you have and the sandbox that runs it.

Keep the directory readable by whatever process plans the run. A task that is planned and uploaded
must not change while the run reads it; beyond that, a dataset is ordinary files you may move, copy
or archive with your own tools.

Do not place credentials, source checkout paths or image archives in a dataset.

Task storage limits, accelerators and the target OS apply to `main` and must be supported by the
sandbox backend. They do not configure training hardware.

## How task files reach a sandbox

Bind sources under `environment/` — directories or single files — are written by the client into
each sandbox that references them, before that sandbox's services start. Each file is one request on
the platform's file interface, written as that sandbox's application identity with the permission
bits it has in the task directory; links and special files are refused.

- A bind group every reference reads, or exactly one service references, is uploaded per sandbox —
  the same bytes everywhere, owned by that sandbox's application identity. A source that is a
  single file always takes this shape, however many references it has. A target nested inside a
  writable volume mount is written into the live mount, as Docker mounts a bind over a volume.
- A bind group with a writer referenced by two or more services keeps live sharing: it becomes
  trial-owned shared storage, copied in from the task directory, and mounted into each referencing
  sandbox.
- A named volume referenced by one service is an empty directory inside that sandbox; referenced by
  several, it is trial-owned shared storage.

Only the second and third shapes touch platform storage, under `launches/<launch>/<trial>/`. The
content a volume starts with is written into the work storage before any of the trial's sandboxes is
created (on OpenSandbox, by a storage sandbox of the storage image), as the volume's one writer or as
root; an empty volume's directory is created by the platform with the first sandbox that mounts it.
Every identity that writes the volume can write it once its service starts: how is the backend's
(on OpenSandbox, a declared mount point owner, or the first writer owning the directory, opened to
every identity when the writers differ). The directory stays under the launch directory after the client
closes; `flotilla gc` removes the launch directory, from a client that closed or one that crashed alike.

## Running one

```python
from pathlib import Path

from myproject.deployment import PLATFORM, harness_for

from flotilla import Flotilla, RunConfig

tasks = Path("/srv/datasets/example")

async with Flotilla(PLATFORM) as client:            # one client per launch
    for task_dir in sorted(p.parent for p in tasks.rglob("task.toml")):
        run = RunConfig(run_id=task_dir.name, output_dir=Path("runs") / task_dir.name,
                        harnesses={"main": harness_for(task_dir)})
        verdict = await client.run(task_dir, run)   # plan, open, Actors, grading, verdict.json
```

Which task directories to run, and how often, is your selection: duplicates stay duplicate attempts.
A run plans the task, opens its environment, runs the Actors through the harness you supply, then
collect, verify and `verdict.json`; see [Task flow](Task_Flow.md).

## Checking a dataset before spending GPU time

Planning a task is synchronous and creates nothing, so a whole dataset can be checked first:

```python
check = RunConfig(run_id="check", output_dir=Path("unused"))   # no harnesses: the task alone
for task_dir in sorted(p.parent for p in tasks.rglob("task.toml")):
    plan = client.plan(task_dir, check)             # raises Refused on a task that cannot run
```

`client.plan` is the step every run takes first, so a task that plans here is one a run will open.
It reads image configs through the client's digest cache, so checking a dataset also warms it: a
digest names one config forever, and a second task naming the same image costs a dict lookup. A tag
is resolved once per process, so a task naming the same tag twice reads one manifest.

`flotilla inspect` is the same check as a command, for a shell script or a submit hook:

```sh
flotilla inspect /srv/datasets/example --config /srv/platform.toml [--run-config run.toml]
```

Arguments are task directories, or roots holding them; `--run-config` is a run config in `task.toml`'s
shape, planned over every task as a run would apply it. A nonzero exit means at least one task would
not open, and `--out report.json` records each one with why and whose the failure is. Making that a
gate — refusing to submit a job whose dataset does not fully resolve — belongs to whatever submits
your jobs; Flotilla provides the check and the exit code, not the policy.

## What a consumer may and may not do

Consumers may pull the fixed runtime images normally. Missing assets and incompatible packages fail
explicitly. Infrastructure and cleanup failures are not task scores: an infrastructure failure ends
the run as an `infra` verdict, while a cleanup failure raises after the verdict is written. Reward interpretation belongs to the consumer.

Installation, fake-platform tests, real platform behavior and GPU training are different
verification scopes; passing one does not establish the others.

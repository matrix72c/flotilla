"""Turn a task directory into a trial plan, in one pure function.

What used to be three stages — prepare a task into a release, read the release back into a
manifest, resolve the manifest into a plan — is one call. The release existed to hold the result
of a pure function between a host that computed it and a trainer that used it; nothing else
needed it, and the measured cost of just recomputing is 0.97 ms of parse plus one cached
registry read per distinct image.

The only input flotilla cannot compute is the image config (`Entrypoint`, `Cmd`, `WorkingDir`,
`User`), which the platform does not read on its own. That comes from `ImageConfigs`, keyed by
digest and so cacheable forever. A service's image is pinned when it is read: the plan's units
name images by digest even when the task named a tag.

Task files are never published: each sandbox that needs a file or directory gets it uploaded by
the client before it starts, and only references that share live storage become a shared volume
the trial owns.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from flotilla.compose.image_meta import _identity, parse_config
from flotilla.compose.layout import Layout, classify
from flotilla.compose.model import MAIN, ImageMeta, Project, Service, VolumeDriver
from flotilla.compose.task import HarborTask
from flotilla.models.filesystem import unsized_tmpfs_bytes
from flotilla.models.plan import (
    Dependency,
    ExecContext,
    Healthcheck,
    Network,
    TrialPlan,
    TrialVolume,
    Unit,
    Upload,
)
from flotilla.models.platform import Resources, SharedVolume

#: Image `USER` / Compose `user` values that mean root. Docker resolves `USER` by name inside the
#: image, so the string and numeric spellings are the same identity and neither needs a lookup.
ROOT_USERS = frozenset({"", "0", "0:0", "root", "root:root"})

#: `${VAR}` in an agent overlay value, referring to the service's own declared value.
_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class PlanError(ValueError):
    """The task cannot become a trial plan: a rejected field, an unusable image, a missing parameter."""


class UnimplementedCompose(PlanError):
    """A valid Compose feature the planner cannot implement; not a fault in the task."""


class ImageConfigSource(Protocol):
    """Pins an image reference to a digest and reads that image's `config` section."""

    def resolve(self, image: str) -> tuple[str, Mapping[str, Any]]: ...

    def close(self) -> None:
        """Release what the reader holds; whoever asked the backend for it calls this, and may call it again."""
        ...


@dataclass(frozen=True)
class AgentOverlay:
    """Process-level environment applied to `services` (default: the agent service).

    `${VAR}` in a value refers to the service's resolved value, so `PATH=/x:${PATH}` extends what
    the service already has, whether the task declared it or the image did.
    """

    env: Mapping[str, str] = field(default_factory=dict)
    services: frozenset[str] | None = None


NO_OVERLAY = AgentOverlay()


def plan_task(
    task: HarborTask,
    task_dir: Path,
    *,
    configs: ImageConfigSource,
    resources: Mapping[str, Resources],
    overlay: AgentOverlay = NO_OVERLAY,
) -> TrialPlan:
    """Resolve `task` from `task_dir` into a validated `TrialPlan`. Pure apart from `configs`,
    which reads a registry."""
    project = task.project
    findings = (*task.findings, *project.findings)
    # A task error takes precedence if the project also needs missing framework support.
    for kind, error in (("reject", PlanError), ("unimplemented", UnimplementedCompose)):
        if reasons := [f"{f.path}: {f.reason}" for f in findings if f.kind == kind]:
            raise error(f"{task.name} is rejected: " + "; ".join(reasons[:3]))
    missing = sorted(set(project.services) - set(resources))
    if missing:
        raise PlanError(f"{task.name}: no resources resolved for {missing}")

    resolved = {name: _meta(name, svc, configs) for name, svc in project.services.items()}
    images = {name: image for name, (image, _) in resolved.items()}
    meta = {name: m for name, (_, m) in resolved.items()}
    prefix = _env_prefix(task)
    layout = classify(project.services, _is_file(task_dir, prefix))
    # `svc.environment` includes `env_file` and overrides the image's own ENV.
    env = {name: {**meta[name].env, **svc.environment} for name, svc in project.services.items()}
    if overlay.env or overlay.services is not None:
        targets = overlay.services if overlay.services is not None else frozenset({MAIN})
        unknown = targets - set(project.services)
        if unknown:
            raise PlanError(f"{task.name}: agent overlay names services the task does not define: {sorted(unknown)}")
        for name in targets:
            env[name] = _overlay(env[name], overlay.env)

    plan = TrialPlan(
        task=task.name,
        task_dir=task_dir,
        # A Harbor task's agent works in `main`, which `normalize` guarantees exists there; a task
        # that declares its own Actors names none, and each Actor names the service it works in.
        agent_service=MAIN if MAIN in project.services else None,
        units={
            name: _unit(images[name], svc, meta[name], env[name], resources[name], layout, prefix)
            for name, svc in project.services.items()
        },
        networks=_networks(project),
        depends_on={
            name: {d: Dependency(condition=dep.condition, required=dep.required) for d, dep in svc.depends_on.items()}
            for name, svc in project.services.items()
            if svc.depends_on
        },
        volumes=_volumes(layout, prefix, project.volume_drivers),
        external_units=frozenset(
            name
            for name, svc in project.services.items()
            if any(not project.networks[net].internal for net in svc.networks)
        ),
        offline=task.offline,
    )
    _check_sources(task, plan)
    try:
        plan.validate()
    except ValueError as exc:
        raise PlanError(f"{task.name} does not resolve to a consistent trial: {exc}") from exc
    return plan


def _check_sources(task: HarborTask, plan: TrialPlan) -> None:
    """Every upload and volume source must be a real file or directory the client can read."""
    for name, unit in plan.units.items():
        for upload in unit.uploads:
            if upload.source is None:
                continue
            source = plan.task_dir / upload.source
            what = f"upload of {name} at {upload.target}"
            _require_readable(task, source, what)
            if unit.readonly_rootfs and source.is_file():
                raise PlanError(
                    f"{task.name}: {what} is a file on a service with a read-only root, which can "
                    "neither receive the upload nor mount one file as shared storage; bind its "
                    "parent directory instead"
                )
    for volume in plan.volumes:
        if volume.copy_from is not None:
            _require_readable(task, plan.task_dir / volume.copy_from, f"volume {volume.key} source")


def _require_readable(task: HarborTask, path: Path, what: str) -> None:
    if path.is_symlink() or not (path.is_dir() or path.is_file()):
        raise PlanError(f"{task.name}: {what} is not a file or directory the client can read: {path}")


def _is_file(task_dir: Path, env_prefix: str) -> Callable[[str], bool]:
    """Which bind sources name a single file: a property of the task directory, not the Compose
    project, so classification asks the caller that holds one."""

    def test(source: str) -> bool:
        return (task_dir / env_prefix / source.removeprefix("./")).is_file()

    return test


def synthesize_command(svc: Service, meta: ImageMeta) -> tuple[str, ...] | None:
    """The unit's main process argv, by Docker's rules.

    Compose `entrypoint` replaces the image ENTRYPOINT and also drops the image CMD; `command`
    replaces CMD alone. When both end up empty the unit has no main process, and the sandbox is
    driven by client `execute` only.
    """
    if svc.entrypoint is not None:
        entrypoint, cmd = svc.entrypoint, svc.command or ()
    else:
        entrypoint = meta.entrypoint or ()
        cmd = svc.command if svc.command is not None else (meta.cmd or ())
    return (*entrypoint, *cmd) or None


def _meta(service: str, svc: Service, configs: ImageConfigSource) -> tuple[str, ImageMeta]:
    """The service's image pinned to a digest, plus that image's own `Entrypoint` / `Cmd` /
    `WorkingDir` and the identity to run as.

    Compose `user` sets the process identity; admission still needs the image USER. A named identity is refused
    rather than resolved: resolving it meant creating a container from the image and reading its
    `/etc/passwd`, which made planning a task require a Docker daemon and a full image pull for
    two numbers. A task that needs a specific identity writes it numerically.
    """
    if svc.image is None:
        raise PlanError(f"service {service} declares no image")
    image, config = configs.resolve(svc.image)
    image_user = str(config.get("User") or "")
    identity = svc.user if svc.user is not None else image_user or "0:0"
    if identity in ROOT_USERS:
        identity = "0:0"
    try:
        uid, gid = _identity(identity)
    except ValueError:
        raise PlanError(
            f"service {service} runs as {identity!r}: a named user or group would have to be looked up inside "
            "the image; declare a numeric uid[:gid] with Compose user"
        ) from None
    return image, replace(
        parse_config({**config, "User": f"{uid}:{gid}"}),
        non_root_image_user=image_user if image_user not in ROOT_USERS else None,
    )


def _overlay(env: Mapping[str, str], overlay: Mapping[str, str]) -> dict[str, str]:
    out = dict(env)
    for key, value in overlay.items():
        out[key] = _REFERENCE.sub(lambda m: env.get(m.group(1), ""), value)
    return out


def _unit(
    image: str,
    svc: Service,
    meta: ImageMeta,
    env: Mapping[str, str],
    resources: Resources,
    layout: Layout,
    env_prefix: str,
) -> Unit:
    check = None if svc.healthcheck_disabled else (svc.healthcheck or meta.healthcheck)
    tmpfs = tuple(
        m if m.size_bytes is not None else replace(m, size_bytes=unsized_tmpfs_bytes(resources.memory))
        for m in svc.tmpfs
    )
    return Unit(
        image=image,
        resources=resources,
        requirements=svc.requirements,
        context=ExecContext(env=dict(env), uid=meta.uid, gid=meta.gid, cwd=svc.working_dir or meta.workdir or "/"),
        command=synthesize_command(svc, meta),
        healthcheck=None
        if check is None
        else Healthcheck(
            test=tuple(check.test),
            interval_s=check.interval_s,
            timeout_s=check.timeout_s,
            retries=check.retries,
            start_period_s=check.start_period_s,
            start_interval_s=check.start_interval_s,
        ),
        restart=svc.restart,
        non_root_image_user=meta.non_root_image_user,
        hostname=svc.hostname,
        tty=svc.tty,
        stdin_open=svc.stdin_open,
        memswap_limit=svc.memswap_limit,
        dns=svc.dns,
        dns_search=svc.dns_search,
        dns_opt=svc.dns_opt,
        sysctls=dict(svc.sysctls),
        stop_signal=svc.stop_signal,
        stop_grace_s=svc.stop_grace_s,
        mounts=tuple(
            SharedVolume(key=m.key, mount_path=m.target, read_only=m.read_only) for m in layout.mounts.get(svc.name, ())
        ),
        uploads=tuple(
            Upload(
                source=None if u.source is None else Path(posixpath.normpath(f"{env_prefix}{u.source}")),
                target=u.target,
            )
            for u in layout.uploads.get(svc.name, ())
        ),
        privileged=svc.privileged,
        readonly_rootfs=svc.readonly_rootfs,
        tmpfs_mounts=tmpfs,
        shm_size_bytes=svc.shm_size_bytes,
        devices=frozenset(svc.devices),
        security=svc.security,
        udp_ports=svc.udp_ports,
        extra_hosts=dict(svc.extra_hosts),
    )


def _networks(project: Project) -> dict[str, Network]:
    """Members and the name table per network: service names, aliases, `hostname` and `container_name`."""
    out: dict[str, Network] = {}
    for net, definition in sorted(project.networks.items()):
        members = sorted(n for n, s in project.services.items() if net in s.networks)
        names: dict[str, set[str]] = {}
        for name in members:
            svc = project.services[name]
            for host in (name, *svc.networks[net].aliases, *filter(None, (svc.hostname, svc.container_name))):
                names.setdefault(host, set()).add(name)
        out[net] = Network(
            internal=definition.internal,
            members=frozenset(members),
            names={host: frozenset(targets) for host, targets in sorted(names.items())},
            addresses={n: a for n in members if (a := project.services[n].networks[net].addresses)},
            ipam=definition.ipam,
        )
    return out


def _env_prefix(task: HarborTask) -> str:
    """The environment directory as a path under the task directory.

    A bind source is relative to the environment directory, while the client reads uploads and
    volume sources from the task directory, so the two have to be joined.
    """
    try:
        relative = task.env_dir.resolve().relative_to(task.path.resolve())
    except ValueError as exc:
        raise PlanError(f"{task.name}: the environment directory is outside the task directory") from exc
    return "" if str(relative) == "." else f"{relative.as_posix()}/"


def _volumes(layout: Layout, env_prefix: str, drivers: Mapping[str, VolumeDriver]) -> tuple[TrialVolume, ...]:
    """Directories this trial owns: a named volume starts empty, a shared bind group is populated
    from the task directory."""
    named = tuple(
        TrialVolume(key=v.name)
        if (d := drivers.get(v.name)) is None
        else TrialVolume(key=v.name, driver=d.driver, driver_opts=dict(d.options))
        for v in layout.volumes
    )
    binds = tuple(
        TrialVolume(key=f"binds/{g.index}", copy_from=posixpath.normpath(f"{env_prefix}{g.root.removeprefix('./')}"))
        for g in layout.binds
        if g.shared
    )
    return (*named, *binds)

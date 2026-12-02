"""The isolation checks and the order they run in. Each failure keeps its own outcome.

A restriction holding for an ordinary sandbox says nothing about one on the privileged runtime, so
the storage, egress, inbound and exec-channel checks run twice: once ordinary, once privileged.
"""

from __future__ import annotations

import re
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from flotilla.capabilities import PRIVILEGED_PROPERTIES, Evidence, IsolationEvidence
from flotilla.platform.base import FlotillaError, InstanceHandle, SecurityOptions, SharedVolume, at_stage
from flotilla.platform.opensandbox.platform import OpenSandboxPlatform
from flotilla.probe import _Run, _sh
from flotilla.probe.opensandbox import authentication


async def attempt[T](operation: Callable[[], Awaitable[T]]) -> T | Evidence:
    """Run one check. An exception means the restriction was not demonstrated, not that it is absent."""
    try:
        return await operation()
    except NotImplementedError:
        return Evidence(False, "configured backend cannot express this check")
    except Exception as exc:
        # Keep structured diagnostics, never remote messages that may contain credentials/output.
        detail: dict[str, Any] = {
            "frames": [
                f"{Path(frame.filename).name}:{frame.lineno}" for frame in traceback.extract_tb(exc.__traceback__)[-4:]
            ]
        }
        if isinstance(exc, FlotillaError):
            if exc.stage is not None:
                detail["stage"] = exc.stage
            detail["category"] = exc.category.value
            if match := re.search(r"\bHTTP ([1-5][0-9]{2})\b", str(exc)):
                detail["http_status"] = int(match.group(1))
        return Evidence(False, f"check incomplete ({type(exc).__name__}): {detail}")


def _held(ok: bool, observed: str) -> Evidence:
    return Evidence(ok, observed)


async def storage(run: _Run, *, privileged: bool = False) -> dict[str, Evidence]:
    """Read-only means read-only, one subdirectory means one subdirectory, and nothing else is mounted."""
    p = run.platform
    scope = "privileged" if privileged else "ordinary"
    base = f"launches/{run.launch_id}/{run.run_id}/shared-{scope}"
    token = run.run_id.encode()
    async with run.work_root() as root:
        try:
            await root.mkdir(base + "/visible")
            if privileged:  # the runtime path does the same for writable mounts of privileged-runtime units
                await root.open_permissions(base + "/visible")
            # A mount's name is no evidence (kata's virtiofs mounts all read "none"): what the sandbox sees is.
            await root.write(base + "/sibling", token, mode=0o644, uid=0, gid=0)
        except FlotillaError as exc:
            raise at_stage(exc, "prepare") from exc
    spec = replace(
        run._spec("shared-" + scope, (SharedVolume(base + "/visible", "/probe", False),)),
        privileged=privileged,
        image=run.settings.privileged_image if privileged else run.settings.image,
    )
    writable = await run._create(spec)
    await p.write_file(writable, "/probe/marker", token, mode=0o644, uid=0, gid=0)

    async def read_only_mount() -> dict[str, Evidence]:
        unit = await run._create(replace(spec, mounts=(SharedVolume(base + "/visible", "/probe", True),)))
        result = await p.exec(
            unit,
            _sh("test -f /probe/marker && ! touch /probe/forbidden && test ! -e /probe/../visible"),
        )
        read_only = _held(
            result.exit_code == 0 and not result.timed_out,
            "read-only mount: readable, root write rejected, sibling path absent"
            if result.exit_code == 0 and not result.timed_out
            else f"read-only mount accepted a write or exposed a sibling (exit {result.exit_code})",
        )

        async def subdir() -> Evidence:
            result = await p.exec(unit, _sh("test -f /probe/marker && test ! -e /probe/sibling"))
            isolated = result.exit_code == 0 and not result.timed_out
            return _held(
                isolated,
                "the requested subdirectory's file is there and the file next to it is not"
                if isolated
                else f"the mount is not exactly the requested subdirectory (exit {result.exit_code})",
            )

        return {"read_only": read_only, "subdir_isolation": await attempt(subdir)}

    results: dict[str, Evidence] = {"no_auto_mount": await attempt(lambda: no_auto_mount(run, writable, privileged))}
    outcome = await attempt(read_only_mount)
    results.update({"read_only": outcome, "subdir_isolation": outcome} if isinstance(outcome, Evidence) else outcome)
    # The run owns every allocation, including partially created checks, and cleans them in its finalizer.
    return results


async def _mountinfo(run: _Run, unit: InstanceHandle) -> str:
    # procfs is generated content, not a downloadable regular file. Inspect through authenticated exec.
    result = await run.platform.exec(unit, _sh("cat /proc/self/mountinfo"))
    if result.exit_code != 0 or result.timed_out:
        raise ValueError("mount table inspection failed")
    return result.stdout.decode()


async def no_auto_mount(run: _Run, mounted: InstanceHandle, privileged: bool) -> Evidence:
    """A sandbox that asked for no storage must not find the shared root mounted anyway."""
    from flotilla.probe.opensandbox import unmounted_mountinfo

    p = run.platform
    before = await _mountinfo(run, mounted)
    backing = set()
    for line in before.splitlines():
        fields = line.split()
        if len(fields) > 6 and fields[4] == "/probe" and "-" in fields:
            backing.add(fields[fields.index("-") + 2])
    if not backing:
        return Evidence(False, "shared mount backing could not be identified")
    spec = replace(
        run._spec("unmounted"),
        mounts=(),
        privileged=privileged,
        image=run.settings.privileged_image if privileged else run.settings.image,
        entrypoint=("/bin/sh", "-c", "sleep 3600"),
    )
    unit = await run._create(spec)
    data = await unmounted_mountinfo(p, unit)
    extras = []
    root_seen = False
    for line in data.splitlines():
        fields = line.split()
        if len(fields) > 6 and "-" in fields:
            source, path = fields[fields.index("-") + 2], fields[4]
            root_seen |= path == "/"
            if source in backing or path in ("/sandbox-data", "/data"):
                extras.append(path)
    await run._delete(unit.iid)
    if not root_seen:
        return Evidence(False, "no-mount inspection returned no valid mount table")
    return _held(
        not extras,
        "a sandbox requesting no storage had none mounted"
        if not extras
        else f"shared backing or project data mounted anyway at {extras}",
    )


async def _status(run: _Run, unit: InstanceHandle, script: str) -> dict[str, str]:
    result = await run.platform.exec(unit, _sh(script))
    if result.exit_code != 0 or result.timed_out:
        raise ValueError("inspection command failed")
    pairs = (line.partition("=") for line in result.stdout.decode().splitlines())
    return {key: value.strip() for key, sep, value in pairs if sep}


async def container_security(run: _Run) -> Evidence:
    """Declared options are visible from inside: no capabilities and no-new-privileges, then groups and limits.

    Two instances, because the platform may skip the pids limit once a security option is declared: the limits
    are measured the way a task declaring only them would get them.
    """
    p = run.platform
    if not isinstance(p, OpenSandboxPlatform) or p._filesystem.protocol != "sandbox-system-v1":
        return Evidence(False, "configured backend has no container security options")
    narrowed = await run._create(
        replace(run._spec("security"), security=SecurityOptions(cap_drop=frozenset({"ALL"}), no_new_privileges=True))
    )
    seen = await _status(
        run,
        narrowed,
        "echo caps=$(sed -n 's/^CapEff:[[:space:]]*//p' /proc/self/status);"
        " echo nnp=$(sed -n 's/^NoNewPrivs:[[:space:]]*//p' /proc/self/status)",
    )
    await run._delete(narrowed.iid)
    limits = SecurityOptions(group_add=(4242,), ulimits={"nofile": 4321, "nproc": 4322}, pids_limit=4323)
    limited = await run._create(replace(run._spec("limits"), security=limits))
    # nproc from procfs: the image's sh may lack `ulimit -u`. pids lands in the pod's cgroup on runc and sysbox, in
    # the guest kernel's pid_max on kata.
    measured = await _status(
        run,
        limited,
        "echo groups=$(sed -n 's/^Groups:[[:space:]]*//p' /proc/self/status);"
        " echo nofile=$(ulimit -n); set -- $(sed -n 's/^Max processes[[:space:]]*//p' /proc/self/limits);"
        " echo nproc=$1; echo pids_max=$(cat /sys/fs/cgroup/pids.max 2>/dev/null);"
        " echo pid_max=$(cat /proc/sys/kernel/pid_max)",
    )
    await run._delete(limited.iid)
    checks = {
        "no capabilities": seen.get("caps", "").strip("0") == "",
        "no-new-privileges": seen.get("nnp") == "1",
        "group": "4242" in measured.get("groups", "").split(),
        "nofile": measured.get("nofile") == "4321",
        "nproc": measured.get("nproc") == "4322",
        "pids": "4323" in (measured.get("pids_max"), measured.get("pid_max")),
    }
    observed = ", ".join(f"{name} {'applied' if ok else 'NOT applied'}" for name, ok in checks.items())
    return _held(all(checks.values()), observed)


async def privileged_isolation(run: _Run) -> dict[str, Evidence]:
    """The same restrictions, measured again inside the privileged runtime."""
    from flotilla.probe.network import measure_isolation

    if not run.settings.privileged_image:
        return {}
    p = run.platform
    if not isinstance(p, OpenSandboxPlatform):
        return {}
    unit = await run._create(replace(run._spec("privileged"), image=run.settings.privileged_image, privileged=True))
    # Address readiness uses the exact configured protocol and real privileged create path.
    await p.internal_address(unit)
    auth = await attempt(lambda: authentication(p, unit, run_id=run.run_id))
    store = await attempt(lambda: storage(run, privileged=True))
    if isinstance(store, Evidence):
        storage_item = no_mount = store
    else:
        storage_item = _held(
            store["read_only"].held and store["subdir_isolation"].held,
            "privileged read-only and subdirectory isolation: "
            f"{store['read_only'].observed}; {store['subdir_isolation'].observed}",
        )
        no_mount = store["no_auto_mount"]
    run.privileged = True
    try:
        net = await attempt(lambda: measure_isolation(run, unit))
    finally:
        run.privileged = False
    if isinstance(net, Evidence):
        network_item = ingress_item = net
    else:
        network_item = _held(
            net.external_none.held and net.network_acceptance.held,
            f"privileged egress controls (ordinary evidence is not reused): {net.external_none.observed}",
        )
        ingress_item = net.inbound_isolation
    await run._delete(unit.iid)
    return {
        "privileged_storage": storage_item,
        "privileged_no_auto_mount": no_mount,
        "privileged_exec_auth": auth,
        "privileged_network": network_item,
        "privileged_inbound_isolation": ingress_item,
    }


async def measure(run: _Run) -> IsolationEvidence:
    """Run every isolation check, ordinary phase first, and collect what held."""
    from flotilla.probe.network import measure_isolation

    unit = await run._create(run._spec("isolation"))
    evidence = IsolationEvidence(exec_auth=await attempt(lambda: authentication(run.platform, unit, run_id=run.run_id)))

    network = await attempt(lambda: measure_isolation(run, unit))
    if isinstance(network, Evidence):
        evidence = replace(evidence, external_none=network, network_acceptance=network, inbound_isolation=network)
    else:
        evidence = replace(
            evidence,
            external_none=network.external_none,
            network_acceptance=network.network_acceptance,
            inbound_isolation=network.inbound_isolation,
            external_forms=network.external_forms,
            implicit_egress=network.implicit_egress,
            cluster_dns=network.cluster_dns,
        )
    await run._delete(unit.iid)

    store = await attempt(lambda: storage(run))
    if isinstance(store, Evidence):
        store = {"read_only": store, "subdir_isolation": store, "no_auto_mount": store}
    evidence = replace(
        evidence,
        read_only=store["read_only"],
        subdir_isolation=store["subdir_isolation"],
        no_auto_mount=store["no_auto_mount"],
    )

    # Finish the ordinary phase before creating privileged instances.
    for iid in list(run._created):
        await run._delete(iid)
    security = await attempt(lambda: container_security(run))
    evidence = replace(evidence, container_security=security)
    optional = await attempt(lambda: privileged_isolation(run))
    if isinstance(optional, Evidence):
        optional = dict.fromkeys(PRIVILEGED_PROPERTIES, optional)
    if not optional:  # no privileged image configured, or a backend that cannot express the checks
        return evidence
    return replace(
        evidence,
        privileged_storage=optional["privileged_storage"],
        privileged_no_auto_mount=optional["privileged_no_auto_mount"],
        privileged_exec_auth=optional["privileged_exec_auth"],
        privileged_network=optional["privileged_network"],
        privileged_inbound_isolation=optional["privileged_inbound_isolation"],
    )


__all__ = ["attempt", "measure"]

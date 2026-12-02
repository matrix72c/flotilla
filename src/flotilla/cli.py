"""The three things a deployment needs from outside the process that runs it.

`inspect` checks a dataset before anything is created, `probe` measures isolation, and `gc` cleans
up after a launch that died. Everything else a deployment needs -- building the storage sandbox
image -- is a function someone calls from their own code (`flotilla.storage_build`), because the
caller already holds the platform config there and does not need a command to load it again.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from flotilla.capabilities import ISOLATION_PROPERTIES, PRIVILEGED_PROPERTIES, UNMEASURED
from flotilla.config import ConfigError, PlatformConfig
from flotilla.core.deletion import Deleter
from flotilla.core.gc import Gc, GcReport
from flotilla.core.storage_sandbox import work_root
from flotilla.core.volumes import LAUNCHES
from flotilla.platform.base import FlotillaError
from flotilla.platform.clock import SystemClock
from flotilla.probe import probe_deployment

#: What every command takes: the platform's TOML file, the same one the client loaded.
CONFIG_HELP = "platform configuration file (TOML)"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flotilla", description="inspect task directories and operate a deployment's sandbox storage"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser(
        "inspect", help="plan every task of a dataset; nonzero exit means at least one would not open"
    )
    command.add_argument(
        "tasks",
        nargs="+",
        help="local task directories, or roots holding them",
    )
    command.add_argument("--config", required=True, type=Path, help=CONFIG_HELP)
    command.add_argument("--out", type=Path, help="write the full JSON report here as well as to stdout")
    command.add_argument(
        "--json", action="store_true", help="print the JSON report instead of one line per failing task"
    )
    g = sub.add_parser("gc", help="clean up leftover launches via a temporary storage sandbox")
    g.add_argument("--config", required=True, type=Path, help=CONFIG_HELP)
    g.add_argument(
        "--launch", help="collect only this launch, skipping the two-observation wait (operator confirms it has exited)"
    )
    p = sub.add_parser("probe", help="measure a deployment's isolation; nonzero exit means it was not demonstrated")
    p.add_argument("--config", required=True, type=Path, help=CONFIG_HELP)
    p.add_argument("--env", type=Path, help="explicit platform credential environment file")
    p.add_argument("--image", help="explicit override of [probe].image (digest-pinned)")
    return parser


async def _probe(args: argparse.Namespace) -> int:
    """Measure isolation and print what held. Exit status is the verdict; nothing is written.

    A client in another process cannot re-derive these observations, so they are not persisted and
    not re-checked at startup: running this, and reading its exit status, is the gate.
    """
    cfg = PlatformConfig.from_toml(args.config)
    evidence = await probe_deployment(cfg, image=args.image)

    def line(name: str) -> None:
        item = getattr(evidence, name)
        print(f"{'held' if item.held else 'NOT SHOWN'}  {name}: {item.observed}")

    for name in (*ISOLATION_PROPERTIES, "cleanup"):
        line(name)
    for name in ("container_security", *PRIVILEGED_PROPERTIES):
        if getattr(evidence, name) != UNMEASURED:
            line(name)
    print(f"egress forms exercised: {', '.join(sorted(evidence.external_forms)) or 'none'}")
    if evidence.implicit_egress:
        print(f"reached without a policy allowing it: {', '.join(evidence.implicit_egress)}")
    accepted = sorted(cfg.security.accept_insecure)
    if accepted:
        # check_isolation already refused anything missing that is not named here.
        print(f"gaps this deployment accepts running without: {', '.join(accepted)}")
    print("every isolation property held, except those accepted above")
    return 0


def _inspect(args: argparse.Namespace) -> int:
    """Plan every task and report which would not open. Creates nothing; exit status is the verdict.

    This is the cheap gate in front of a run: planning here is the same code `open` runs there, so
    a dataset of 60k tasks with 1% malformed costs minutes to find instead of GPU hours. It warms
    the image-config cache on the way, because planning is what fills it.
    """
    from flotilla.inspect import inspect_source, sources_of

    cfg = PlatformConfig.from_toml(args.config)
    sources = sources_of(args.tasks)
    configs = cfg.image_configs()
    try:
        reports = [inspect_source(cfg, source, configs) for source in sources]
    finally:
        configs.close()
    failed = [report for report in reports if not report.planned]
    document: dict[str, Any] = {
        "tasks": [report.to_json() for report in reports],
        "planned": len(reports) - len(failed),
        "failed": len(failed),
    }
    output = json.dumps(document, ensure_ascii=False, indent=2, default=str)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(output + "\n")
    if args.json:
        print(output)
    else:
        for report in failed:
            reason = report.error or "; ".join(report.rejected[:3])
            print(f"{report.task}: {reason}")
        print(f"{len(reports) - len(failed)} of {len(reports)} tasks would open")
    return 1 if failed else 0


async def _gc(args: argparse.Namespace) -> int:
    """Clean up leftover launches.

    A one-shot process keeps no storage sandbox: each observation starts a temporary one for the directory
    listing and removal, and falls back to deleting sandboxes by label when none can start. The temporary sandbox
    carries no launch label, so gc never takes it for a launch's unit. `--launch` skips the two-observation wait
    (the operator confirms the launch has exited); `Gc.collect` refuses while a unit of the launch is still listed.
    """
    cfg = PlatformConfig.from_toml(args.config)
    clock = SystemClock()
    platform = cfg.build_platform(clock=clock, caps=cfg.platform_capabilities())
    storage = cfg.storage_sandbox_settings()
    gc = Gc(platform, clock, None, Deleter(platform, clock), window_s=cfg.reaper.gc_window)
    try:

        async def through_storage[T](action: Callable[[Gc], Awaitable[T]], *, list_directories: bool) -> tuple[T, bool]:
            """Run `action` while a storage sandbox of this process mounts the work root. Returns its result and
            whether there was one; without one gc runs platform-only."""
            async with AsyncExitStack() as stack:
                root = None
                try:
                    root = await stack.enter_async_context(work_root(platform, clock, storage))
                    if list_directories:
                        # `Gc.run_once` first lists `launches/`; if it is missing, `ls` exits non-zero and the
                        # round is abandoned.
                        await root.mkdir(LAUNCHES)
                except FlotillaError as exc:
                    # Without a storage sandbox nothing on shared storage can be touched, but sandboxes can still
                    # be deleted by label.
                    print(
                        f"storage sandbox unavailable, collecting sandboxes only (directories are left): {exc}",
                        file=sys.stderr,
                    )
                    root = None
                gc.root = root
                return await action(gc), root is not None

        if args.launch:
            try:
                done, with_storage = await through_storage(lambda g: g.collect(args.launch), list_directories=False)
            except FlotillaError as exc:
                print(f"refusing to collect {args.launch}: {exc}", file=sys.stderr)
                return 1
            if not with_storage:
                state = "sandboxes removed" if done else "sandboxes not fully removed"
                print(f"{args.launch}: {state}; directory left")
                return 1
            print(f"{args.launch}: {'fully removed' if done else 'not fully removed, retry next round'}")
            return 0 if done else 1
        window = cfg.reaper.gc_window
        print(f"first observation (candidates are removed only after a second observation {window:.0f}s later)")
        first, _ = await through_storage(lambda g: g.run_once(), list_directories=True)
        _print_gc(first)
        await clock.sleep(window)
        print("second observation")
        second, with_storage = await through_storage(lambda g: g.run_once(), list_directories=True)
        _print_gc(second)
        if not with_storage:
            return 1  # directories were not collected
        return 1 if second.pending else 0
    finally:
        await platform.aclose()


def _print_gc(report: GcReport) -> None:
    print(
        f"  [{report.mode}] alive {sorted(report.alive)}; candidates {sorted(report.candidates)}; "
        f"removed {sorted(report.removed)}; pending {sorted(report.pending)}"
    )
    if report.directories_skipped:
        print(f"  sandboxes removed, directories left: {sorted(report.directories_skipped)}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "env", None) is not None:
        from flotilla.deployment import load_env_file

        try:
            load_env_file(args.env)
        except (OSError, ValueError) as exc:
            print(exc, file=sys.stderr)
            return 2
    handlers: dict[str, Callable[[argparse.Namespace], int]] = {
        "inspect": _inspect,
        "gc": lambda a: asyncio.run(_gc(a)),
        "probe": lambda a: asyncio.run(_probe(a)),
    }
    try:
        return handlers[args.command](args)
    except (ConfigError, ValueError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

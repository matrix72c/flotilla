"""The two things a deployment needs from outside the process that runs it.

`inspect` checks a dataset before anything is created and `gc` cleans up after a launch that died.
Everything else a deployment needs -- building the storage sandbox image -- is a function someone
calls from their own code (`flotilla.storage_build`), because the caller already holds the platform
config there and does not need a command to load it again.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tomllib
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from flotilla.config import ConfigError, PlatformConfig
from flotilla.core.deletion import Deleter
from flotilla.core.gc import Gc, GcReport
from flotilla.core.volumes import LAUNCHES
from flotilla.platform.base import FlotillaError
from flotilla.platform.clock import SystemClock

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
    command.add_argument(
        "--run-config", type=Path, help="a run config in task.toml's shape, planned over every task (TOML)"
    )
    command.add_argument("--out", type=Path, help="write the full JSON report here as well as to stdout")
    command.add_argument(
        "--json", action="store_true", help="print the JSON report instead of one line per failing task"
    )
    g = sub.add_parser("gc", help="clean up leftover launches via a temporary storage sandbox")
    g.add_argument("--config", required=True, type=Path, help=CONFIG_HELP)
    g.add_argument(
        "--launch", help="collect only this launch, skipping the two-observation wait (operator confirms it has exited)"
    )
    return parser


async def _inspect(args: argparse.Namespace) -> int:
    """Plan every task and report which would not open. Creates nothing; exit status is the verdict.

    This is the cheap gate in front of a run: planning here is the step every run takes first, so a dataset of
    60k tasks with 1% malformed costs minutes to find instead of GPU hours. It warms the image-config cache on
    the way, because planning is what fills it. No harness is bound, so the harness checks are not made.
    """
    from flotilla.client import Flotilla
    from flotilla.flow.run import RunConfig
    from flotilla.inspect import inspect_source, sources_of

    cfg = PlatformConfig.from_toml(args.config)
    sources = sources_of(args.tasks)
    overrides: dict[str, Any] = {}
    if args.run_config is not None:
        try:
            overrides = tomllib.loads(args.run_config.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"{args.run_config} is not valid TOML: {exc}") from exc
    # Planning reads neither the run id nor the output directory.
    config = RunConfig(run_id="inspect", output_dir=Path("."), config=overrides)
    async with Flotilla(cfg) as client:
        reports = [inspect_source(client, source, config) for source in sources]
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
            print(f"{report.task}: {report.error}")
        print(f"{len(reports) - len(failed)} of {len(reports)} tasks would open")
    return 1 if failed else 0


async def _gc(args: argparse.Namespace) -> int:
    """Clean up leftover launches.

    A one-shot process keeps no storage sandbox: each directory listing and removal starts a temporary one, and
    gc falls back to deleting sandboxes by label when none can start. `--launch` skips the two-observation wait
    (the operator confirms the launch has exited); `Gc.collect` refuses while a unit of the launch is still listed.
    """
    cfg = PlatformConfig.from_toml(args.config)
    clock = SystemClock()
    platform = cfg.build_platform(clock=clock, caps=cfg.platform_capabilities())
    # gc's storage sandboxes carry no launch label, so gc never takes one for a launch's unit.
    storage = cfg.work_storage(platform, clock, labels={}) if cfg.storage.sandbox is not None else None
    gc = Gc(platform, clock, None, Deleter(platform, clock), window_s=cfg.reaper.gc_window)
    try:

        async def through_storage[T](action: Callable[[Gc], Awaitable[T]]) -> tuple[T, bool]:
            """Run `action` with the work storage's files, each operation in a storage sandbox of its own. Returns
            its result and whether storage was reachable; without it gc runs platform-only."""
            root = None if storage is None else storage.files
            if root is not None:
                try:
                    # Reaches the storage before anything is deleted, and `Gc.run_once` first lists `launches/`: if
                    # it were missing, `ls` would exit non-zero and the round be abandoned.
                    await root.mkdir(LAUNCHES)
                except FlotillaError as exc:
                    # Without storage nothing on it can be touched, but sandboxes can still be deleted by label.
                    print(
                        f"storage sandbox unavailable, collecting sandboxes only (directories are left): {exc}",
                        file=sys.stderr,
                    )
                    root = None
            if storage is None:
                print("no [storage.sandbox]: collecting sandboxes only (directories are left)", file=sys.stderr)
            gc.root = root
            return await action(gc), root is not None

        if args.launch:
            try:
                done, with_storage = await through_storage(lambda g: g.collect(args.launch))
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
        first, _ = await through_storage(lambda g: g.run_once())
        _print_gc(first)
        await clock.sleep(window)
        print("second observation")
        second, with_storage = await through_storage(lambda g: g.run_once())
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
    handlers: dict[str, Callable[[argparse.Namespace], int]] = {
        "inspect": lambda a: asyncio.run(_inspect(a)),
        "gc": lambda a: asyncio.run(_gc(a)),
    }
    try:
        return handlers[args.command](args)
    except (ConfigError, ValueError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

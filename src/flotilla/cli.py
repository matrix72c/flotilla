"""The two things a deployment needs from outside the process that runs it.

`validate` checks a dataset and `gc` cleans up after a launch that died.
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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

from flotilla.config import ConfigError, PlatformConfig
from flotilla.core.deletion import Deleter
from flotilla.core.gc import Gc, GcReport
from flotilla.core.volumes import LAUNCHES
from flotilla.platform.base import FlotillaError
from flotilla.platform.clock import SystemClock
from flotilla.runtime.types import CleanupError, require_timeout

if TYPE_CHECKING:
    from flotilla.validate import TaskReport

#: What every command takes: the platform's TOML file, the same one the client loaded.
CONFIG_HELP = "platform configuration file (TOML)"


def _param(value: str) -> tuple[str, str]:
    key, separator, text = value.partition("=")
    if not separator:
        raise argparse.ArgumentTypeError("expected KEY=VALUE")
    return key, text


def _count(value: str) -> int:
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return count


def _startup(value: str) -> float:
    try:
        seconds = float(value)
        require_timeout(seconds)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a positive number") from exc
    return seconds


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flotilla", description="validate task directories and operate a deployment's sandbox storage"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("validate", help="plan tasks and scan uploads, or run them with idle Actors")
    command.add_argument(
        "tasks",
        nargs="+",
        help="local task directories, or roots holding them",
    )
    command.add_argument("--config", required=True, type=Path, help=CONFIG_HELP)
    command.add_argument(
        "--run-config", type=Path, help="a run config in task.toml's shape, planned over every task (TOML)"
    )
    command.add_argument(
        "--param",
        action="append",
        type=_param,
        metavar="KEY=VALUE",
        default=[],
        help="set a run parameter (repeatable)",
    )
    command.add_argument(
        "--default-network",
        choices=("public", "allowlist", "no-network"),
        help="network mode of a task whose [environment] names none (default: public)",
    )
    command.add_argument(
        "--add-host",
        action="append",
        metavar="HOST",
        default=[],
        help="a host the run needs, added to every phase that does not reach the public network (repeatable)",
    )
    command.add_argument("--runtime", action="store_true", help="run and grade tasks on the platform with idle Actors")
    command.add_argument(
        "--concurrency", type=_count, metavar="N", help="tasks planned, or with --runtime run, at once (default: 1)"
    )
    command.add_argument("--repeat", type=_count, metavar="N", help="attempts per task with --runtime (default: 1)")
    command.add_argument(
        "--startup", type=_startup, metavar="SECONDS", help="override environment.build_timeout_sec with --runtime"
    )
    command.add_argument("--out", type=Path, help="write the full JSON report here")
    command.add_argument("--json", action="store_true", help="print the JSON report instead of text")
    g = sub.add_parser("gc", help="clean up leftover launches via a temporary storage sandbox")
    g.add_argument("--config", required=True, type=Path, help=CONFIG_HELP)
    g.add_argument(
        "--launch", help="collect only this launch, skipping the two-observation wait (operator confirms it has exited)"
    )
    return parser


async def _validate(args: argparse.Namespace) -> int:
    from flotilla.client import Flotilla
    from flotilla.flow.run import RunConfig
    from flotilla.validate import Attempt, Recorder, sources_of, validate_runtime, validate_source

    cfg = PlatformConfig.from_toml(args.config)
    sources = sources_of(args.tasks)
    overrides: dict[str, Any] = {}
    if args.run_config is not None:
        try:
            overrides = tomllib.loads(args.run_config.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"{args.run_config} is not valid TOML: {exc}") from exc
    if args.startup is not None:
        overrides.setdefault("environment", {})["build_timeout_sec"] = args.startup
    # Planning reads neither the run id nor the output directory.
    config = RunConfig(
        run_id="validate",
        output_dir=Path("."),
        config=overrides,
        params=dict(args.param),
        default_network_mode=args.default_network,
        added_hosts=tuple(args.add_host),
    )
    reports: list[TaskReport] | list[Attempt]
    clean = True
    if args.runtime:
        recorder = Recorder()
        try:
            async with Flotilla(cfg, on_event=recorder) as client:
                reports = await validate_runtime(
                    client,
                    sources,
                    config,
                    recorder=recorder,
                    concurrency=args.concurrency or 1,
                    repeat=args.repeat or 1,
                    progress=None if args.json else print,
                )
        except CleanupError as exc:
            print(exc.report, file=sys.stderr)
            clean = False
    else:
        async with Flotilla(cfg) as client:
            with ThreadPoolExecutor(args.concurrency or 1) as pool:  # planning waits on files and the registry
                reports = list(pool.map(lambda source: validate_source(client, source, config), sources))
        if not args.json:
            _print_failures(reports)
    passed = sum(report.passed for report in reports)
    document = {
        "attempts" if args.runtime else "tasks": [report.to_json() for report in reports],
        "passed": passed,
        "failed": len(reports) - passed,
    }
    output = json.dumps(document, ensure_ascii=False, indent=2, default=str)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(output + "\n")
    if args.json:
        print(output)
    else:
        outcome = "attempts graded" if args.runtime else "tasks would open"
        print(f"{passed} of {len(reports)} {outcome}")
    return 0 if clean and passed == len(reports) else 1


def _print_failures(reports: Sequence[TaskReport]) -> None:
    """Each distinct failure once, most frequent first, with how many tasks it failed and a few of them."""
    failed: dict[str, list[str]] = {}
    for report in reports:
        if not report.passed:
            failed.setdefault(report.error, []).append(report.task)
    for error, tasks in sorted(failed.items(), key=lambda item: -len(item[1])):
        if len(tasks) == 1:
            print(f"{tasks[0]}: {error}")
            continue
        shown = ", ".join(tasks[:3]) + (f", ... ({len(tasks) - 3} more)" if len(tasks) > 3 else "")
        print(f"{len(tasks)} tasks: {error}\n  {shown}")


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
    if args.command == "validate" and not args.runtime:
        for option in ("repeat", "startup"):
            if getattr(args, option) is not None:
                parser.error(f"--{option} requires --runtime")
    handlers: dict[str, Callable[[argparse.Namespace], int]] = {
        "validate": lambda a: asyncio.run(_validate(a)),
        "gc": lambda a: asyncio.run(_gc(a)),
    }
    try:
        return handlers[args.command](args)
    except (ConfigError, ValueError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

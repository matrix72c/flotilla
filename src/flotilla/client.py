"""The public client: one launch on one deployment (design 9.1).

A client plans and runs tasks. Planning is local: it reads the task directory and each image's config, and
creates nothing. A run opens its environments through the client's runtime, which starts at the first run, so
a client that only plans never reaches the platform and closes without calling it.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from pathlib import Path
from types import TracebackType

from flotilla.compose.plan_task import ImageConfigSource
from flotilla.config import PlatformConfig
from flotilla.flow import run as flow
from flotilla.flow.run import Plan, RunConfig
from flotilla.flow.verdict import Verdict
from flotilla.platform.base import Clock
from flotilla.platform.clock import SystemClock
from flotilla.runtime.client import Fleet
from flotilla.runtime.types import CleanupError, CleanupReport, RuntimeEvent


class Flotilla:
    """One launch: the deployment's configuration, its runtime and the image configs its plans read.

    `config` is the deployment configuration (`PlatformConfig.from_toml`, with `bind_credentials` for the
    platform credential). `on_event` receives the runtime's diagnostic events on a thread of its own. Use it as
    an async context manager, or call `close`.
    """

    def __init__(self, config: PlatformConfig, *, on_event: Callable[[RuntimeEvent], None] | None = None) -> None:
        self._config = config.model_copy(deep=True)
        self._fleet = Fleet(config=self._config, on_event=on_event)
        self._configs: ImageConfigSource | None = None
        self._lock = threading.Lock()
        self._clock: Clock = SystemClock()

    def plan(self, task: Path, config: RunConfig) -> Plan:
        """Plan `task` for a run with `config`, creating nothing: the planning step `run` takes itself.

        Synchronous; reads the task directory and each image's config, and raises `Refused` with the error's
        origin. With no harnesses in `config` the harness checks and mounts are skipped, which is how a whole
        dataset is checked before a sandbox is spent on it.
        """
        return flow.plan(self._config, self._image_configs(), Path(task), config)

    async def run(self, task: Path, config: RunConfig) -> Verdict:
        """Plan, run and grade `task`; write `verdict.json` under `config.output_dir` and return it.

        Raises `Refused` before anything is created when planning refuses the task or an Actor has no
        harness. Every other end of the run is a verdict, apart from a release the runtime could not confirm.

        Planning runs in a thread: it reads and hashes the task's whole input tree, seconds per task on a
        network file system, and every run of this client shares the caller's event loop.
        """
        plan = await asyncio.to_thread(self.plan, task, config)
        return await flow.run(self._fleet, plan, config, clock=self._clock)

    def _image_configs(self) -> ImageConfigSource:
        """Image configs by digest, for as long as the client lives: a digest names one config forever."""
        with self._lock:
            if self._configs is None:
                self._configs = self._config.image_configs()
            return self._configs

    async def close(self) -> CleanupReport:
        """Stop the launch's processes, delete its instances and confirm the deletions. Safe to call again."""
        with self._lock:
            configs, self._configs = self._configs, None
        if configs is not None:
            configs.close()
        return await self._fleet.close()

    async def __aenter__(self) -> Flotilla:
        return self

    async def __aexit__(
        self, typ: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        try:
            report = await self.close()
        except BaseException as cleanup:
            if exc is None:
                raise
            exc.add_note(f"Flotilla shutdown failed: {cleanup!r}")
            return
        if not report.clean:
            if exc is None:
                raise CleanupError(report)
            exc.add_note(f"Flotilla cleanup incomplete: {report!r}")

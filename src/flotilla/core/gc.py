"""Collect abandoned launches using bounded, independent observations."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from flotilla.core import labels
from flotilla.core.deletion import Deleter
from flotilla.core.volumes import LAUNCHES, launch_key
from flotilla.platform.base import Clock, ErrorCategory, FlotillaError, Platform, at_stage
from flotilla.platform.fileroot import FileRoot

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class GcReport:
    """Result of one gc round, for logs and CLI output."""

    alive: frozenset[str]  # launches with units or storage sandboxes
    candidates: frozenset[str]  # candidates not yet past W
    removed: frozenset[str]  # instances gone, directory removed (storage mode)
    pending: frozenset[str]  # past W but not fully deleted; retried next round
    mode: Literal["storage", "platform"] = "storage"
    # Platform-only mode: launches whose instances are gone but whose `launches/<id>` was not removed.
    directories_skipped: frozenset[str] = frozenset()


class Gc:
    """Per-process gc state: candidates and when each was first observed. The operator explicitly calls `run_once`.

    A launch is alive while a listing shows its units or storage sandboxes. Every other launch is a candidate.
    If two observations `window_s` (`W`) apart find neither, the launch's instances are swept by label,
    then `root` removes `launches/<id>`. `root` is the work storage's `files`, assigned before the round. With
    `root=None` (the storage cannot be reached) gc runs platform-only: it sweeps what it can and reports the
    directories as skipped.
    """

    def __init__(
        self,
        platform: Platform,
        clock: Clock,
        root: FileRoot | None,
        deleter: Deleter,
        *,
        window_s: float,
    ) -> None:
        if window_s <= 0:
            raise ValueError("window_s must be > 0")
        self._platform = platform
        self._clock = clock
        self._deleter = deleter
        self._window_s = window_s
        self._first_seen: dict[str, float] = {}
        self.root = root

    async def run_once(self) -> GcReport:
        """Run one gc round. Abandon the round if listing instances or directories fails."""
        observed = self._clock.monotonic()
        alive = await self._live_launches()
        # A launch can have instances but no directory yet, or a directory but no instances.
        found = set(alive)
        if self.root is not None:
            try:
                found |= set(await self.root.list(LAUNCHES))
            except FlotillaError as exc:
                raise at_stage(exc, "run") from exc
        # Tracked candidates stay tracked when this round cannot see directories (platform-only). A launch whose
        # instance appeared is alive, and one whose directory vanished is no longer listed.
        tracked = set(self._first_seen) if self.root is None else set()
        orphans = (tracked | found) - alive

        for launch in list(self._first_seen):
            if launch not in orphans:
                del self._first_seen[launch]
        for launch in orphans:
            self._first_seen.setdefault(launch, observed)

        due = {launch for launch in orphans if observed - self._first_seen[launch] >= self._window_s}
        removed: set[str] = set()
        for launch in sorted(due):
            if await self._remove_launch(launch):
                removed.add(launch)
                del self._first_seen[launch]
        report = GcReport(
            alive=frozenset(alive),
            candidates=frozenset(orphans - due),
            removed=frozenset(removed) if self.root is not None else frozenset(),
            pending=frozenset(due - removed),
            mode="storage" if self.root is not None else "platform",
            directories_skipped=frozenset(removed) if self.root is None else frozenset(),
        )
        if report.removed or report.pending:
            log.info("gc: removed %s, pending %s", sorted(report.removed), sorted(report.pending))
        return report

    async def collect(self, launch: str) -> bool:
        """CLI `flotilla gc --launch <id>`: handle only the given launch, skipping the two-observation wait.

        The operator confirms the process has exited; refused while a unit of the launch is listed. A leftover
        storage sandbox is swept with the rest. Without
        two observations, creates sent before the process exited may not be listed yet: repeatedly list by label and
        delete until a listing after `list_visibility_s` is empty. Returns whether everything is gone.
        """
        if launch in await self._live_launches((labels.ROLE_UNIT,)):
            raise FlotillaError(
                f"launch {launch} still has units; refusing to collect (process may be alive; retry later)",
                stage="run",
                category=ErrorCategory.INVALID,
                retryable=False,
            )
        return await self._remove_launch(launch, until=self._clock.monotonic() + self._platform.caps.list_visibility_s)

    async def _live_launches(self, roles: tuple[str, ...] = (labels.ROLE_UNIT, labels.ROLE_STORAGE)) -> set[str]:
        alive: set[str] = set()
        for role in roles:
            instances = await self._platform.list({labels.ROLE: role})
            alive.update(st.labels[labels.LAUNCH] for st in instances if labels.LAUNCH in st.labels)
        return alive

    async def _remove_launch(self, launch: str, *, until: float | None = None) -> bool:
        """Delete all of the launch's instances (empty listing after `until`), then its directory.
        Returns whether everything completed.

        `until` defaults to now: the second observation is past t0 + W, so the launch's creates are either listed
        or never will be, and one empty listing means all are gone.
        """
        try:
            scope = self._deleter.scope()
            deadline = self._clock.monotonic() if until is None else until
            if not await scope.sweep({labels.LAUNCH: launch}, until=deadline):
                log.warning("gc: instances of launch %s not fully deleted; keeping directory", launch)
                return False
            if self.root is not None:
                await self.root.remove(launch_key(launch))
        except FlotillaError as exc:
            log.warning("gc: collecting launch %s failed, retrying next round: %s", launch, exc)
            return False
        return True

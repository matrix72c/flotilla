"""The storage isolation checks: read-only, subdirectory confinement, and nothing mounted uninvited."""

from __future__ import annotations

import pytest

from flotilla.capabilities import Evidence, ProbeSettings
from flotilla.core import labels
from flotilla.core.storage_sandbox import StorageSandboxSettings
from flotilla.platform.base import ErrorCategory, ExecResult, FlotillaError, ProcessSpec
from flotilla.probe import _Run
from flotilla.probe.checks import _mountinfo, attempt, storage
from flotilla.testing.platform import FakePlatform, ManualClock, SharedTree

SETTINGS = ProbeSettings(image="probe@sha256:" + "a" * 64, endpoint="http://os.test")
STORAGE = StorageSandboxSettings(image="storage@sha256:abc")


@pytest.mark.asyncio
async def test_a_failed_check_keeps_its_diagnosis_without_the_remote_message() -> None:
    async def broken() -> Evidence:
        raise FlotillaError("HTTP 503 secret output", category=ErrorCategory.TRANSIENT, retryable=True)

    result = await attempt(broken)
    assert not result.held
    assert "stage" not in result.observed  # nothing had attributed the failure to a stage yet
    assert "transient" in result.observed
    assert "503" in result.observed
    assert "test_probe_storage.py" in result.observed
    assert "secret output" not in result.observed


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [None, "write-allowed", "sibling-visible", "mount-root", "no_auto_mount"])
async def test_each_storage_restriction_stands_or_falls_on_its_own(
    platform: FakePlatform, clock: ManualClock, monkeypatch: pytest.MonkeyPatch, broken: str | None
) -> None:
    """One restriction failing must not take the others' evidence with it."""
    from flotilla.probe import checks

    tree = SharedTree(platform)
    run = _Run(platform, clock, SETTINGS, "storage-test", STORAGE, "p1")
    original_exec = platform.exec_handler
    base = "launches/storage-test/p1/shared-ordinary/visible"
    seen: list[str] = []

    def execute(iid: str, proc: ProcessSpec) -> ExecResult:
        if platform.spec_of(iid).labels.get(labels.ROLE) == labels.ROLE_STORAGE:
            return original_exec(iid, proc)  # the storage sandbox's own mkdir
        script = proc.argv[-1]
        if "touch /probe/forbidden" in script:
            seen.append("read-only")
            # The script succeeds only when the write is rejected and no sibling is visible.
            return ExecResult(1 if broken in ("write-allowed", "sibling-visible") else 0, b"", b"")
        if script == "test -f /probe/marker && test ! -e /probe/sibling":
            seen.append("subdirectory")
            # A deployment that mounts the shared root instead of the requested subdirectory shows the file next to it.
            return ExecResult(1 if broken == "mount-root" else 0, b"", b"")
        return ExecResult(0, b"", b"")

    async def no_mount(*args: object, **kwargs: object) -> Evidence:
        seen.append("no_auto_mount")
        if broken == "no_auto_mount":
            raise FlotillaError("secret output", category=ErrorCategory.TRANSIENT, retryable=True)
        return Evidence(True, "independent test observation")

    platform.set_exec_handler(execute)
    monkeypatch.setattr(checks, "no_auto_mount", no_mount)
    try:
        results = await clock.run(storage(run))
        assert results["no_auto_mount"].held is (broken != "no_auto_mount")
        assert results["read_only"].held is (broken not in ("write-allowed", "sibling-visible"))
        assert results["subdir_isolation"].held is (broken != "mount-root")
        assert "secret output" not in str(results)
        assert seen == ["no_auto_mount", "read-only", "subdirectory"]
        # The check's directory and the file next to it were made through a storage sandbox, gone again before
        # the check returned.
        assert base in tree.dirs
        assert base.removesuffix("/visible") + "/sibling" in tree.files
        assert not [i for i in platform.iids() if platform.spec_of(i).labels.get(labels.ROLE) == labels.ROLE_STORAGE]
    finally:
        assert await clock.run(run.cleanup()) == []
    assert not platform.iids()


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code,timed_out", [(1, False), (0, True)])
async def test_mountinfo_rejects_failed_command(
    platform: FakePlatform, clock: ManualClock, exit_code: int, timed_out: bool
) -> None:
    """A partial mount table must not be read as "nothing extra was mounted"."""
    run = _Run(platform, clock, SETTINGS, "test", STORAGE, "p1")
    platform.set_exec_handler(lambda *_: ExecResult(exit_code, b"partial", b"", timed_out=timed_out))
    unit = await clock.run(run._create(run._spec("mounted")))
    with pytest.raises(ValueError, match="mount table inspection"):
        await _mountinfo(run, unit)
    await clock.run(run._delete(unit.iid))


@pytest.mark.asyncio
async def test_storage_checks_without_a_storage_sandbox_are_not_evidence(
    platform: FakePlatform, clock: ManualClock
) -> None:
    """No storage sandbox, no directory to mount: the checks come back not held, never passed."""
    from flotilla.probe.checks import storage

    SharedTree(platform)
    platform.inject_fault("create", FlotillaError("HTTP 500", category=ErrorCategory.TRANSIENT, retryable=True))
    run = _Run(platform, clock, SETTINGS, "test", STORAGE, "p1")
    results = await attempt(lambda: storage(run))
    assert isinstance(results, Evidence) and not results.held
    assert not platform.iids()

import json
import shutil
from collections.abc import Sequence
from pathlib import Path
from time import monotonic
from unittest.mock import Mock

import pytest

from flotilla.models.platform import ExecResult
from flotilla.models.task import EnvironmentMode
from flotilla.platform.sandbox_root import BUSYBOX
from flotilla.runtime.environment import Environment, Service
from flotilla.verifier import Infra
from flotilla.verifier.ctx import Context, Phase

pytestmark = pytest.mark.asyncio


class Warehouse:
    def __init__(self, root: Path) -> None:
        self.shelf = root / "shelf"
        self.artifacts = root / "artifacts"
        self.shelf.mkdir()
        self.artifacts.mkdir()
        self.environment = Mock(spec_set=Environment)
        self.service = Mock(spec_set=Service(self.environment, "packing-desk"))
        self.service.name = "packing-desk"
        self.environment.service.side_effect = {"packing-desk": self.service}.__getitem__
        self.service.exec.side_effect = self.probe
        self.service.download_file.side_effect = shutil.copyfile
        self.service.download_dir.side_effect = self.copy_dir

    def probe(self, argv: Sequence[str], **kwargs: object) -> ExecResult:
        binary, applet, flag, source = argv
        assert (binary, applet) == (BUSYBOX, "test")
        path = Path(source)
        present = {"-e": path.exists, "-d": path.is_dir}[flag]()
        return ExecResult(0 if present else 1, b"", b"")

    def copy_dir(self, source: str, target: Path, *, exclude: Sequence[str] = ()) -> None:
        shutil.copytree(source, target, dirs_exist_ok=True, ignore=shutil.ignore_patterns(*exclude))

    def context(self, phase: Phase, mode: EnvironmentMode = "shared") -> Context:
        return Context(
            phase,
            self.environment,
            mode=mode,
            actors={"picker": "packing-desk"},
            user=None,
            env={},
            artifacts=self.artifacts,
            deadline=monotonic() + 60,
        )

    def entries(self) -> list[dict[str, object]]:
        manifest = self.artifacts / "manifest.json"
        return json.loads(manifest.read_text()) if manifest.exists() else []


@pytest.fixture
def warehouse(tmp_path: Path) -> Warehouse:
    return Warehouse(tmp_path)


async def test_actor_saves_file_that_verify_can_read(warehouse: Warehouse) -> None:
    source = warehouse.shelf / "receipt.txt"
    source.write_bytes(b"packed 12 cartons\n")
    name = "packing/receipt.txt"
    saved = await warehouse.context("collect").actor("picker").save(str(source), name)

    assert saved == warehouse.artifacts / name
    assert warehouse.entries() == [
        {
            "source": str(source),
            "destination": f"artifacts/{name}",
            "type": "file",
            "status": "ok",
            "service": "packing-desk",
            "exclude": [],
        }
    ]
    receipt = warehouse.context("verify").artifact(name)
    assert receipt == saved
    assert receipt.read_bytes() == b"packed 12 cartons\n"


@pytest.mark.parametrize("has_label", [True, False], ids=["ok", "empty-after-exclude"])
async def test_directory_save_respects_excludes_and_records_status(warehouse: Warehouse, has_label: bool) -> None:
    source = warehouse.shelf / "returns"
    source.mkdir()
    (source / "draft.tmp").touch()
    if has_label:
        (source / "label").write_text("return to sender")

    saved = await warehouse.context("collect").service("packing-desk").save(str(source), "returns", exclude=["*.tmp"])
    assert saved == warehouse.artifacts / "returns"
    assert warehouse.context("verify").artifact("returns") == saved
    assert sorted(p.name for p in saved.iterdir()) == (["label"] if has_label else [])
    assert warehouse.entries() == [
        {
            "source": str(source),
            "destination": "artifacts/returns",
            "type": "directory",
            "status": "ok" if has_label else "empty",
            "service": "packing-desk",
            "exclude": ["*.tmp"],
        }
    ]


async def test_missing_then_present_then_duplicate_keeps_first_success(warehouse: Warehouse) -> None:
    source = warehouse.shelf / "invoice"
    ctx = warehouse.context("collect")
    desk = ctx.service("packing-desk")
    assert await desk.save(str(source), "invoice") is None
    assert warehouse.context("verify").artifact("invoice") is None
    warehouse.service.download_file.assert_not_awaited()
    warehouse.service.download_dir.assert_not_awaited()

    source.write_text("first invoice")
    assert await desk.save(str(source), "invoice") == warehouse.artifacts / "invoice"
    replacement = warehouse.shelf / "revision"
    replacement.write_text("amended invoice")
    await ctx.actor("picker").save(str(replacement), "invoice")

    assert [(e["source"], e["status"]) for e in warehouse.entries()] == [
        (str(source), "failed"),
        (str(source), "ok"),
        (str(replacement), "skipped"),
    ]
    invoice = warehouse.context("verify").artifact("invoice")
    assert invoice is not None
    assert invoice.read_text() == "first invoice"


@pytest.mark.parametrize("flag", ["-e", "-d"])
@pytest.mark.parametrize("error", [ExecResult(1, b"", b"", timed_out=True), ExecResult(2, b"", b"bad probe")])
async def test_probe_errors_are_infra_not_absence(warehouse: Warehouse, flag: str, error: ExecResult) -> None:
    source = warehouse.shelf / "stock"
    source.touch()

    def probe(argv: Sequence[str], **kwargs: object) -> ExecResult:
        return error if list(argv) == [BUSYBOX, "test", flag, str(source)] else warehouse.probe(argv, **kwargs)

    warehouse.service.exec.side_effect = probe
    with pytest.raises(Infra):
        await warehouse.context("collect").service("packing-desk").save(str(source), "stock")
    assert "failed" not in [e["status"] for e in warehouse.entries()]
    warehouse.service.download_file.assert_not_awaited()
    warehouse.service.download_dir.assert_not_awaited()


@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
async def test_transfer_exception_propagates(warehouse: Warehouse, directory: bool) -> None:
    source = warehouse.shelf / "stock"
    if directory:
        source.mkdir()
        transfer = warehouse.service.download_dir
    else:
        source.touch()
        transfer = warehouse.service.download_file
    transfer.side_effect = OSError("warehouse transfer interrupted")
    with pytest.raises(Infra, match="warehouse transfer interrupted"):
        await warehouse.context("collect").service("packing-desk").save(str(source), "stock")
    assert not any(e["status"] in ("ok", "empty") for e in warehouse.entries())


@pytest.mark.parametrize("phase", ["setup", "verify"])
async def test_save_is_collect_only(warehouse: Warehouse, phase: Phase) -> None:
    desk = warehouse.context(phase).service("packing-desk")
    with pytest.raises(RuntimeError):
        await desk.save(str(warehouse.shelf / "label"), "label")
    assert not warehouse.service.mock_calls


@pytest.mark.parametrize("phase", ["setup", "collect", "verify"])
@pytest.mark.parametrize("mode", ["shared", "separate"])
async def test_stop_only_terminates_in_separate_collect(
    warehouse: Warehouse, phase: Phase, mode: EnvironmentMode
) -> None:
    desk = warehouse.context(phase, mode).service("packing-desk")
    if (phase, mode) == ("collect", "separate"):
        await desk.stop()
        warehouse.service.terminate.assert_awaited_once()
    else:
        with pytest.raises(RuntimeError):
            await desk.stop()
        warehouse.service.terminate.assert_not_awaited()


@pytest.mark.parametrize("name", ["../outside", "aisle/outside", "manifest.json"])
async def test_save_rejects_escape_and_reserved_manifest(warehouse: Warehouse, name: str) -> None:
    (warehouse.artifacts / "aisle").symlink_to(warehouse.shelf, target_is_directory=True)
    source = warehouse.shelf / "label"
    source.write_text("do not copy")
    with pytest.raises(ValueError):
        await warehouse.context("collect").service("packing-desk").save(str(source), name)
    warehouse.service.download_file.assert_not_awaited()
    warehouse.service.download_dir.assert_not_awaited()
    assert not warehouse.entries()

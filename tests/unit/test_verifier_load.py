import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from flotilla.verifier.ctx import Context
from flotilla.verifier.load import ScriptError, load_script


@pytest.mark.parametrize(
    "script", ["", "def verify(ctx): pass", "async def verify(*, ctx): pass"], ids=["missing", "sync", "keyword-only"]
)
def test_invalid_entry(tmp_path: Path, script: str) -> None:
    path = tmp_path / "verify.py"
    path.write_text(script)
    with pytest.raises(ScriptError, match="verify"):
        load_script(path, "verify")


@pytest.mark.asyncio
async def test_load_async_entry(tmp_path: Path) -> None:
    path = tmp_path / "setup.py"
    path.write_text("async def setup(ctx, /): return ctx")
    ctx = Mock(spec=Context)
    assert await load_script(path, "setup")(ctx) is ctx


def test_loading_writes_nothing_beside_the_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Caching bytecode there would change the task's hash from one load to the next."""
    path = tmp_path / "setup.py"
    path.write_text("async def setup(ctx): pass")
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    load_script(path, "setup")
    assert [found.relative_to(tmp_path).as_posix() for found in tmp_path.rglob("*")] == ["setup.py"]


def test_the_script_compiles_under_its_own_futures(tmp_path: Path) -> None:
    path = tmp_path / "setup.py"
    path.write_text("async def setup(ctx: int) -> None: pass")
    assert load_script(path, "setup").__annotations__["ctx"] is int

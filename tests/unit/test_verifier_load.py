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

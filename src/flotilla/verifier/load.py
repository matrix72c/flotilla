"""Load one phase entry point from a trusted task script."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from importlib.machinery import ModuleSpec, SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

if TYPE_CHECKING:
    from flotilla.verifier.ctx import Context


class ScriptError(ValueError):
    """The task script does not declare the requested async entry point."""


def load_script(path: Path, name: Literal["setup", "collect", "verify"]) -> Callable[[Context], Awaitable[Any]]:
    module_name = f"_flotilla_{name}_{uuid4().hex}"
    loader = SourceFileLoader(module_name, str(path))
    spec = cast(ModuleSpec, spec_from_file_location(module_name, path, loader=loader))
    module = module_from_spec(spec)
    loader.exec_module(module)
    entry = getattr(module, name, None)
    if not inspect.iscoroutinefunction(entry):
        raise ScriptError(f"{path}: expected async def {name}(ctx)")
    params = list(inspect.signature(entry).parameters.values())
    if len(params) != 1 or params[0].kind not in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ):
        raise ScriptError(f"{path}: {name} must take exactly one positional parameter")
    return entry

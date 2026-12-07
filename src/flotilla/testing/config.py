from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from flotilla.config import PlatformConfig


def config_data(**sections: Any) -> dict[str, Any]:
    """Minimal working config: cidr network policy, host volumes, no pacing; `sections` replace or add sections."""
    data: dict[str, Any] = {
        "opensandbox": {
            "endpoint": "http://os.test/",
            "credential_env": "FLOTILLA_CRED",
            "network": {"sandbox_cidrs": ["10.0.0.0/16"], "platform_cidrs": ["169.254.169.254/32"]},
            # Nothing here waits: tests drive the fake platform directly.
            "create": {"rate": 10000, "concurrency": 10000},
            "reap": {"concurrency": 10000},
            "exec": {"rate": 10000, "concurrency": 10000},
        },
        "storage": {"host_path": "/mnt/shared", "sandbox": {"image": "reg/flotilla@sha256:" + "a" * 64}},
        # A read-only input root: an external payload shared with this deployment.
        "inputs": {"datasets": {"host_path": "/mnt/datasets"}},
    }
    data.update(sections)
    return data


def config(**sections: Any) -> PlatformConfig:
    return PlatformConfig.from_mapping(config_data(**sections))


def toml_file(spec: PlatformConfig, path: Path) -> Path:
    """Write `spec` as a TOML file and return its path: a stand-in for a site's platform file.

    Anything that loads a platform in its own process -- the CLI, `PlatformConfig.from_toml`, a Harbor
    task source -- takes a file, so a test holding a config it built needs one written out. The
    emitter covers exactly what a config model dumps to and uses inline tables throughout; a key
    holding None is skipped, which reads back as unset.
    """
    path.write_text(_dump(spec.model_dump(mode="json", by_alias=True)) + "\n", encoding="utf-8")
    return path


def _dump(data: dict[str, Any]) -> str:
    return "\n".join(f"{_key(name)} = {_value(value)}" for name, value in data.items() if value is not None)


def _key(name: str) -> str:
    return json.dumps(name)


def _value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, dict):
        return (
            "{" + ", ".join(f"{_key(name)} = {_value(item)}" for name, item in value.items() if item is not None) + "}"
        )
    if isinstance(value, list):
        return "[" + ", ".join(_value(item) for item in value) + "]"
    raise AssertionError(f"cannot write {type(value).__name__} as TOML")

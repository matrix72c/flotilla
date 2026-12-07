"""The SDK surface doc and the import surface cannot drift apart silently."""

from __future__ import annotations

import re
from pathlib import Path

import flotilla

SDK = Path(__file__).resolve().parents[2] / "REFERENCE.md"


def _table_symbols(section: str) -> set[str]:
    """The first-column symbols of one `###` section's table in the reference."""
    lines = SDK.read_text().splitlines()
    start = lines.index(f"### {section}")
    end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("### "))
    first_cells = "".join(line.split("|")[1] for line in lines[start:end] if line.startswith("| `"))
    return set(re.findall(r"`([A-Za-z_][A-Za-z0-9_]*)`", first_cells))


def test_top_level_table_is_the_package_surface() -> None:
    documented = _table_symbols("Imported from `flotilla`")
    surface = set(flotilla.__all__) - {"__version__"}
    assert documented == surface
    for name in surface:  # every documented name is importable as written
        getattr(flotilla, name)

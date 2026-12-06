"""The two-Actor warehouse task and the commands its fake warehouse image supplies."""

from __future__ import annotations

import json
from pathlib import Path

from flotilla.platform.base import ExecResult, ProcessSpec
from flotilla.testing.planning import APP, PEER
from flotilla.testing.task import TaskHarness

LEDGER = "/audit/final.json"
PICK = "/work/packing/result.json"
INSPECT = "/work/inspection/result.json"
TASK = """schema_version = "2.0"

[task]
name = "acme/warehouse-release"
version = "1"

[environment]
network_mode = "no-network"

[verifier]
environment_mode = "MODE"
timeout_sec = 30

[[actors]]
name = "picker"
service = "desk-a"
instruction = "instructions/pick.md"
timeout_sec = 120
skills_dir = "/skills"
skills = ["skills/packing"]

[[actors.mcp_servers]]
name = "packing-list"
transport = "stdio"
command = "/opt/warehouse/bin/packing-list"

[[actors]]
name = "inspector"
service = "desk-b"
instruction = "instructions/inspect.md"
timeout_sec = 120
skills_dir = "/skills"
skills = ["skills/quality-check"]

[[actors.mcp_servers]]
name = "scanner"
transport = "streamable-http"
url = "http://scanner:8080/mcp"
headers = { Authorization = "Bearer ${SCANNER_TOKEN}" }
"""
SETUP = """import json

async def setup(ctx):
    facts = {"dispatch": "O-73", "orders": {"O-73": {"tea": 2, "cup": 1}, "O-74": {"tea": 1, "cup": 2}},
             "boxes": [], "releases": []}
    await ctx.service("warehouse").write_file("/audit/final.json", json.dumps(facts).encode())
"""
COLLECT = f'''async def collect(ctx):
    await ctx.actor("picker").save("{PICK}", "pick.json")
    await ctx.actor("inspector").save("{INSPECT}", "inspect.json")
    if ctx.environment_mode == "separate":
        await ctx.actor("picker").stop()
        await ctx.actor("inspector").stop()
    await ctx.service("warehouse").save("{LEDGER}", "ledger.json")
'''
VERIFY = """import json
from flotilla.verifier import Infra

def receipt(path):
    try:
        value = None if path is None else json.loads(path.read_bytes())
    except ValueError:
        return None
    return value if isinstance(value, dict) else None

def box_matches_order(facts, pick, dispatch):
    return int(bool(pick and pick.get("order") == dispatch and any(
        b["id"] == pick.get("box") and b["order"] == dispatch and b["items"] == facts["orders"][dispatch]
        for b in facts["boxes"])))

def release_by_inspector(facts, insp, dispatch):
    return int(bool(insp and insp.get("order") == dispatch and any(
        b["order"] == dispatch and b["id"] == insp.get("box") for b in facts["boxes"]) and any(
        r["order"] == dispatch and r["box"] == insp.get("box") and r["id"] == insp.get("release")
        and r["by"] == "inspector" for r in facts["releases"])))

async def verify(ctx):
    pick = receipt(ctx.artifact("pick.json"))
    insp = receipt(ctx.artifact("inspect.json"))
    ledger = ctx.artifact("ledger.json")
    if ledger is None:
        raise Infra("ledger missing")
    svc = ctx.service("warehouse") if ctx.environment_mode == "shared" else ctx.service("main")
    if ctx.environment_mode == "separate":
        await svc.write_file("/audit/final.json", ledger.read_bytes())
    r = await svc.run(["warehouse-cli", "audit", "--ledger", "/audit/final.json"], timeout=20)
    if r.timed_out:
        raise Infra("ledger audit timed out")
    if r.exit_code != 0:
        raise Infra(f"ledger audit failed: {r.stderr.decode(errors='replace').strip()}")
    facts = json.loads(r.stdout)
    packed = box_matches_order(facts, pick, facts["dispatch"])
    released = release_by_inspector(facts, insp, facts["dispatch"])
    return ctx.result({"packed": packed, "released": released, "reward": packed * released},
                      evidence={"dispatch": facts["dispatch"],
                                "box": (pick or {}).get("box"), "release": (insp or {}).get("release")})
"""


def write_warehouse_task(base: Path, *, mode: str = "shared", **changes: str) -> Path:
    """Write the task at base; a case can replace individual task files by relative path."""
    compose = "services:\n"
    for service, image, user in (
        ("desk-a", APP, "1001"),
        ("desk-b", APP, "1002"),
        ("warehouse", "r.io/ns/peer:warehouse", ""),
        ("scanner", PEER, ""),
    ):
        # The healthcheck interval is real time: Docker's default would hold every open 30 s.
        compose += (
            f"  {service}:\n    image: {image}\n    healthcheck:\n      test: [CMD, 'true']\n      interval: 10ms\n"
        )
        if user:
            compose += f'    user: "{user}"\n'
    files = {
        "environment/docker-compose.yaml": compose,
        "task.toml": TASK.replace("MODE", mode),
        "instructions/pick.md": "Pack the dispatched order and submit a packing receipt.\n",
        "instructions/inspect.md": "Check the pending box against the order before releasing it.\n",
        "skills/packing/SKILL.md": "Use the packing list to register the box.\n",
        "skills/quality-check/SKILL.md": "Scan the box and record the release.\n",
        "tests/setup.py": SETUP,
        "tests/collect.py": COLLECT,
        "tests/verify.py": VERIFY,
    }
    if mode == "separate":
        files["tests/docker-compose.yaml"] = "services:\n  main:\n    image: r.io/ns/peer:warehouse\n"
    for name, text in (files | changes).items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return base


class Warehouse(TaskHarness):
    def _unit_exec(self, iid: str, proc: ProcessSpec) -> ExecResult:
        argv = proc.argv
        if argv[0] != "warehouse-cli":
            return super()._unit_exec(iid, proc)
        data = self.files.get((iid, LEDGER), b"")
        try:
            facts = json.loads(data)
        except ValueError:
            return ExecResult(1, b"", b"ledger missing or invalid")
        if argv[1:] == ("audit", "--ledger", LEDGER):
            return ExecResult(0, data, b"")
        if argv[1] == "pack":
            order, box, tea, cups = argv[2:]
            facts["boxes"].append({"id": box, "order": order, "items": {"tea": int(tea), "cup": int(cups)}})
        elif argv[1] == "release":
            order, box, release, actor = argv[2:]
            facts["releases"].append({"id": release, "order": order, "box": box, "by": actor})
        else:
            return super()._unit_exec(iid, proc)
        self.write(iid, LEDGER, json.dumps(facts).encode())
        return ExecResult(0, b"", b"")

from pathlib import Path
from unittest.mock import Mock, call

import pytest

from flotilla.models.platform import CommandBusy, ExecResult
from flotilla.runtime.environment import Environment, Service
from flotilla.verifier import Infra
from flotilla.verifier.ctx import Context, Phase

pytestmark = pytest.mark.asyncio


def warehouse(root: Path, *, phase: Phase = "verify", user: str | None = None) -> tuple[Context, dict[str, Mock]]:
    services = {name: Mock(spec_set=Service) for name in ("packing", "returns")}
    environment = Mock(spec_set=Environment)
    environment.service.side_effect = services.__getitem__
    ctx = Context(
        phase,
        environment,
        mode="shared",
        actors={},
        user=user,
        env={"DEPOT": "west", "SHIFT": "day"},
        artifacts=root / "artifacts",
        deadline=120.0,
    )
    return ctx, services


@pytest.mark.parametrize("phase", ["setup", "collect", "verify"])
async def test_run_defaults_and_per_call_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: Phase
) -> None:
    monkeypatch.setattr("flotilla.verifier.ctx.monotonic", lambda: 95.5)
    ctx, services = warehouse(tmp_path, phase=phase)
    desk = ctx.service("packing")
    exec_ = services["packing"].exec
    result = ExecResult(2, b"", b"missing label")
    exec_.return_value = result
    argv = ["check-label", "carton 1"]
    assert await desk.run(argv, timeout=3, user="50:60", env={"SHIFT": "night", "BIN": "1"}) is result
    exec_.assert_awaited_once_with(argv, timeout=3, uid=50, gid=60, env={"DEPOT": "west", "SHIFT": "night", "BIN": "1"})
    assert await desk.run(argv) is result
    exec_.assert_awaited_with(argv, timeout=24.5, uid=None, gid=None, env={"DEPOT": "west", "SHIFT": "day"})


async def test_command_channel_failure_has_no_score(tmp_path: Path) -> None:
    ctx, services = warehouse(tmp_path)
    services["packing"].exec.side_effect = CommandBusy("command channel busy")
    with pytest.raises(Infra, match="command channel busy"):
        await ctx.service("packing").run(["count-cartons"], timeout=3)
    services["packing"].exec.assert_awaited_once()


async def test_named_user_resolves_once_per_service_and_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each service resolves a name against its own image, once."""
    monkeypatch.setattr("flotilla.verifier.ctx.monotonic", lambda: 100.0)
    ctx, services = warehouse(tmp_path, user="picker")
    argv = ["count-cartons"]
    done = ExecResult(0, b"12", b"")
    for name, picker in (("packing", (45, 52)), ("returns", (19, 20))):
        service = services[name]
        service.identity.side_effect = {"picker": picker, "clerk": (10, 11)}.__getitem__
        service.exec.return_value = done
        for user in (None, "picker", "clerk"):
            assert await ctx.service(name).run(argv, user=user) is done
        assert service.identity.await_args_list == [call("picker"), call("clerk")]
        run = {"timeout": 20.0, "env": {"DEPOT": "west", "SHIFT": "day"}}
        assert service.exec.await_args_list == [
            call(argv, uid=picker[0], gid=picker[1], **run),
            call(argv, uid=picker[0], gid=picker[1], **run),
            call(argv, uid=10, gid=11, **run),
        ]


async def test_a_user_the_service_cannot_resolve_does_not_run(tmp_path: Path) -> None:
    ctx, services = warehouse(tmp_path, user="42:night")
    services["packing"].identity.side_effect = ValueError("no group 'night' in /etc/group")
    with pytest.raises(ValueError, match="no group 'night'"):
        await ctx.service("packing").run(["count-cartons"])
    services["packing"].exec.assert_not_awaited()


async def test_file_operations_delegate_to_selected_service(tmp_path: Path) -> None:
    ctx, services = warehouse(tmp_path)
    desk = ctx.service("returns")
    source = tmp_path / "labels"
    source.mkdir()
    payload = b"\x00carton\xff"
    (source / "label").write_bytes(payload)
    await desk.upload_dir(source, "/orders")
    services["returns"].upload_dir.assert_awaited_once_with(source, "/orders")
    await desk.write_file("/orders/label", payload)
    await desk.write_file("/orders/label", payload, mode=0o640)
    assert services["returns"].write_file.await_args_list == [
        call("/orders/label", payload, mode=0o644),
        call("/orders/label", payload, mode=0o640),
    ]
    services["returns"].read_file.return_value = payload
    assert await desk.read_file("/orders/label") == payload
    services["returns"].read_file.assert_awaited_once_with("/orders/label")

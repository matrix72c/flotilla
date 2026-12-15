import re
import socket
from pathlib import Path
from typing import Any

import pytest

from flotilla.compose.definition import load_definition, substitute
from flotilla.compose.task import TaskError
from flotilla.models.harbor import TaskConfig, TaskPaths
from flotilla.models.task import ActorSpec
from flotilla.testing.protocol_task import write_warehouse_task

PARAMS = {"SCANNER_TOKEN": "sample-scanner-value"}


@pytest.fixture
def harbor(tmp_path: Path) -> Path:
    task = tmp_path / "single-packer"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "task.toml").write_text('[environment]\ndocker_image = "example.invalid/packer:1"\n')
    (task / "instruction.md").write_text("Pack the order.\n")
    (task / "tests/test.sh").write_text("exit 1\n")
    return task


@pytest.fixture
def warehouse(tmp_path: Path) -> Path:
    return write_warehouse_task(tmp_path / "warehouse")


def test_substitute(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MISSING", "host-only")
    params = {"LABEL": "sample"}
    assert substitute("${LABEL}/${MISSING:-local}/${LABEL:-other}", params) == "sample/local/sample"
    with pytest.raises(KeyError) as exc:
        substitute("${MISSING}", params)
    assert exc.value.args == ("MISSING",)


def test_minimal_harbor_defaults(harbor: Path) -> None:
    cfg = TaskConfig.model_validate_toml((harbor / "task.toml").read_text())
    definition = load_definition(harbor, params={})
    assert definition.path == harbor
    assert definition.actors == (ActorSpec("main", "main", "Pack the order.\n", None, None),)
    assert definition.config == cfg
    assert definition.environment_mode == "shared"
    assert definition.setup is definition.collect is definition.verify is None
    assert definition.run_config == {} and definition.timeout_multiplier is None
    assert {p.name for p in (harbor / "tests").iterdir()} == {"test.sh"}


def test_harbor_fields_normalize_onto_main(harbor: Path) -> None:
    (harbor / "task.toml").write_text("""schema_version = "1.4"
artifacts = ["/work/packing.json"]
[metadata]
order = { label = "fragile" }
[agent]
timeout_sec = 12
user = "packer"
[environment]
docker_image = "example.invalid/packer:1"
env = { LABEL = "${LABEL:-fragile}" }
workdir = "/work"
skills_dir = "/image/skills"
[[environment.mcp_servers]]
name = "catalog"
url = "http://catalog/mcp"
[[verifier.collect]]
command = "record-order"
""")
    definition = load_definition(harbor, params={})
    (actor,) = definition.actors
    assert (actor.name, actor.service, actor.instruction) == ("main", "main", "Pack the order.\n")
    assert (actor.timeout_sec, actor.user, actor.workdir) == (12, "packer", "/work")
    assert actor.env == {"LABEL": "${LABEL:-fragile}"}
    assert actor.skills_dir == "/image/skills" and actor.skills == ()
    (server,) = actor.mcp_servers
    assert (server.name, server.transport, server.url) == ("catalog", "sse", "http://catalog/mcp")
    (hook,) = definition.config.verifier.collect
    assert (hook.command, hook.service) == ("record-order", "main")
    assert definition.config.artifacts == ["/work/packing.json"]
    assert definition.config.metadata == {"order": {"label": "fragile"}}


@pytest.mark.parametrize("mode", ["shared", "separate"])
def test_warehouse_definition_without_loading_scripts(tmp_path: Path, mode: str) -> None:
    scripts = {
        f"tests/{name}.py": "raise AssertionError('script was imported')\n" for name in ("setup", "collect", "verify")
    }
    task = write_warehouse_task(tmp_path / "warehouse", mode=mode, **scripts)
    definition = load_definition(task, params=PARAMS)
    actors = {actor.name: actor for actor in definition.actors}
    assert set(actors) == {"picker", "inspector"}
    for name, desk, text, skill in (
        ("picker", "desk-a", "pick", "packing"),
        ("inspector", "desk-b", "inspect", "quality-check"),
    ):
        assert actors[name].service == desk
        assert actors[name].instruction == (task / f"instructions/{text}.md").read_text()
        assert actors[name].skills == (task / "skills" / skill,)
    assert actors["inspector"].mcp_servers[0].headers == {"Authorization": "Bearer ${SCANNER_TOKEN}"}
    assert definition.environment_mode == mode
    assert (definition.setup, definition.collect, definition.verify) == tuple(task / name for name in scripts)


@pytest.mark.parametrize("source", ["image", "compose"])
def test_bundled_separate_verifier_needs_no_local_script(harbor: Path, source: str) -> None:
    (harbor / "tests/test.sh").unlink()
    overrides: dict[str, Any]
    if source == "image":
        overrides = {"verifier": {"environment": {"docker_image": "example.invalid/packer-tests:1"}}}
    else:
        overrides = {"verifier": {"environment_mode": "separate"}}
        (harbor / "tests/docker-compose.yaml").write_text(
            "services:\n  main:\n    image: example.invalid/packer-tests:1\n"
        )
    definition = load_definition(harbor, params={}, run_config=overrides)
    assert definition.environment_mode == "separate" and definition.verify is None


@pytest.mark.parametrize(
    "verifier", [{"environment_mode": "shared"}, {"environment_mode": "separate"}, {"environment": {"cpus": 1}}]
)
def test_nonbundled_verifier_needs_local_script(harbor: Path, verifier: dict[str, Any]) -> None:
    (harbor / "tests/test.sh").unlink()
    if verifier.get("environment_mode") == "shared":
        # The mere presence of a compose file does not select a separate verifier.
        (harbor / "tests/docker-compose.yaml").write_text(
            "services:\n  main:\n    image: example.invalid/packer-tests:1\n"
        )
    # Both separate forms inherit the task image, not an image carrying tests.
    with pytest.raises(TaskError, match=r"test\.sh"):
        load_definition(harbor, params={}, run_config={"verifier": verifier})


def test_named_actor_and_mcp_overrides_merge_but_ordinary_lists_replace(warehouse: Path) -> None:
    toml = warehouse / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            'name = "packing-list"',
            """name = "other-tool"
transport = "stdio"
command = "catalog"
[[actors.mcp_servers]]
name = "packing-list"
args = ["old", "options"]""",
        )
    )
    overrides = {
        "actors": {
            "picker": {
                "skills": ["skills/quality-check"],
                "mcp_servers": [{"name": "packing-list", "args": ["new"]}],
            }
        }
    }
    definition = load_definition(warehouse, params=PARAMS, run_config=overrides)
    actors = {a.name: a for a in definition.actors}
    assert set(actors) == {"picker", "inspector"}
    assert actors["inspector"].service == "desk-b"
    assert actors["picker"].skills == (warehouse / "skills/quality-check",)
    servers = {s.name: s for s in actors["picker"].mcp_servers}
    assert servers["other-tool"].command == "catalog"
    server = servers["packing-list"]
    assert (server.command, server.transport, server.args) == ("/opt/warehouse/bin/packing-list", "stdio", ["new"])


def test_multiplier_after_the_run_config_at_every_timeout(harbor: Path) -> None:
    run_config = {
        "actors": {"main": {"timeout_sec": 50}},
        "environment": {"build_timeout_sec": 80},
        "verifier": {
            "timeout_sec": 30,
            "setup_timeout_sec": 12,
            "collect_timeout_sec": 22,
            "collect": [{"command": "record-order", "timeout_sec": 4}],
        },
    }
    definition = load_definition(harbor, params={}, run_config=run_config, timeout_multiplier=0.5)
    assert definition.run_config == run_config and definition.timeout_multiplier == 0.5
    assert definition.actors[0].timeout_sec == 25
    verifier = definition.config.verifier
    assert (verifier.timeout_sec, verifier.setup_timeout_sec, verifier.collect_timeout_sec) == (15, 6, 11)
    assert verifier.collect[0].timeout_sec == 2
    assert definition.config.environment.build_timeout_sec == 40
    unset = load_definition(harbor, params={}, timeout_multiplier=0.5)
    assert unset.actors[0].timeout_sec is None
    assert unset.config.verifier.setup_timeout_sec is unset.config.verifier.collect_timeout_sec is None


def test_phase_budgets_and_service_sizes_are_task_toml_fields(harbor: Path) -> None:
    (harbor / "task.toml").write_text(
        '[environment]\ndocker_image = "example.invalid/packer:1"\n'
        "[environment.services.main]\ncpus = 2.0\nmemory_mb = 512\n"
        "[verifier]\ntimeout_sec = 30\nsetup_timeout_sec = 5\n"
    )
    config = load_definition(harbor, params={}).config
    assert (config.verifier.setup_timeout_sec, config.verifier.collect_timeout_sec) == (5, None)
    assert config.environment.services["main"].model_dump(exclude_unset=True) == {"cpus": 2, "memory_mb": 512}
    merged = load_definition(
        harbor,
        params={},
        run_config={"environment": {"services": {"main": {"memory_mb": 1024}}}, "verifier": {"setup_timeout_sec": 9}},
    ).config
    assert merged.environment.services["main"].model_dump(exclude_unset=True) == {"cpus": 2, "memory_mb": 1024}
    assert merged.verifier.setup_timeout_sec == 9


def test_service_size_keys_are_checked(harbor: Path) -> None:
    with pytest.raises(TaskError, match=r"environment\.services\.main\.memory: unknown key"):
        load_definition(harbor, params={}, run_config={"environment": {"services": {"main": {"memory": "1G"}}}})


def test_service_sizes_name_services_of_the_task(harbor: Path) -> None:
    with pytest.raises(TaskError, match=r"environment\.services\.cache: .* no service 'cache'"):
        load_definition(harbor, params={}, run_config={"environment": {"services": {"cache": {"cpus": 1}}}})


@pytest.mark.parametrize("multiplier", [0, -1])
def test_multiplier_must_be_positive(harbor: Path, multiplier: int) -> None:
    with pytest.raises(TaskError, match="timeout_multiplier"):
        load_definition(harbor, params={}, timeout_multiplier=multiplier)


def test_missing_params_are_checked_only_after_merge(warehouse: Path) -> None:
    overrides = {
        "actors": {
            "inspector": {
                "mcp_servers": [
                    {"name": "scanner", "headers": {"Authorization": "Bearer ${OTHER}"}},
                ]
            }
        },
        "verifier": {"env": {"VALUE": "${OTHER}"}},
    }
    definition = load_definition(warehouse, params={"OTHER": "test-only-value"}, run_config=overrides)
    assert definition.config.verifier.env["VALUE"] == "${OTHER}"
    assert "test-only-value" not in repr(definition)


@pytest.mark.parametrize("location", ["actor-env", "mcp-args", "mcp-header", "verifier-env"])
def test_missing_param_cannot_come_from_host(warehouse: Path, monkeypatch: pytest.MonkeyPatch, location: str) -> None:
    monkeypatch.setenv("REQUIRED", "host-only-value")
    change: dict[str, Any]
    if location == "mcp-header":
        change = {
            "actors": {
                "inspector": {"mcp_servers": [{"name": "scanner", "headers": {"Authorization": "Bearer ${REQUIRED}"}}]}
            }
        }
    elif location == "mcp-args":
        change = {"actors": {"picker": {"mcp_servers": [{"name": "packing-list", "args": ["${REQUIRED}"]}]}}}
    elif location == "actor-env":
        change = {"actors": {"picker": {"env": {"LABEL": "${REQUIRED}"}}}}
    else:
        change = {"verifier": {"env": {"LABEL": "${REQUIRED}"}}}
    with pytest.raises(TaskError, match="REQUIRED") as exc:
        load_definition(warehouse, params=PARAMS, run_config=change)
    assert PARAMS["SCANNER_TOKEN"] not in str(exc.value)


@pytest.mark.parametrize("header", ["Bearer literal-test-value", "Bearer ${LABEL:-literal-test-value}"])
def test_credential_header_must_be_a_placeholder(warehouse: Path, header: str) -> None:
    overrides = {"actors": {"inspector": {"mcp_servers": [{"name": "scanner", "headers": {"Authorization": header}}]}}}
    with pytest.raises(TaskError, match=r"headers|Authorization") as exc:
        load_definition(warehouse, params=PARAMS, run_config=overrides)
    assert "literal-test-value" not in str(exc.value)


def test_warehouse_hash_includes_task_model_defaults(warehouse: Path) -> None:
    digest = load_definition(warehouse, params=PARAMS).task_hash
    assert digest == "20f44e95f15aa65726ef3a635680059be8d33ec2465fa891e97cf910e6d9594c"


def test_hash_changes_only_when_the_extensions_are_written(warehouse: Path) -> None:
    digest = load_definition(warehouse, params=PARAMS).task_hash
    for run_config in (
        {"verifier": {"setup_timeout_sec": 5}},
        {"verifier": {"collect_timeout_sec": 5}},
        {"environment": {"services": {"warehouse": {"cpus": 2}}}},
    ):
        assert load_definition(warehouse, params=PARAMS, run_config=run_config).task_hash != digest


def test_hash_is_independent_of_location_param_values_and_mapping_order(warehouse: Path, tmp_path: Path) -> None:
    other = write_warehouse_task(tmp_path / "other-name")
    overrides = {"verifier": {"timeout_sec": 17, "user": "checker"}}
    digest = load_definition(warehouse, params=PARAMS, run_config=overrides).task_hash
    assert re.fullmatch(r"[a-fA-F0-9]{64}", digest.removeprefix("sha256:"))
    assert (
        load_definition(
            other,
            params={"SCANNER_TOKEN": "rotated"},
            run_config={
                "verifier": {"user": "checker", "timeout_sec": 17},
            },
        ).task_hash
        == digest
    )
    assert load_definition(warehouse, params=PARAMS).task_hash != digest
    assert load_definition(warehouse, params=PARAMS, run_config=overrides, timeout_multiplier=0.5).task_hash != digest


def test_reader_rejects_special_files_before_opening_them(harbor: Path) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as local_socket:
        local_socket.bind(str(harbor / "packing.sock"))
        with pytest.raises(TaskError, match=r"packing\.sock: expected a regular task file"):
            load_definition(harbor, params={})


def test_reader_rejects_environment_file_outside_task(harbor: Path) -> None:
    external = harbor.parent / "private.env"
    external.write_text("unrelated")
    (harbor / "environment/.env").symlink_to(external)
    with pytest.raises(TaskError, match=r"within the task.*\.env"):
        load_definition(harbor, params={})


def test_reader_accepts_links_within_the_task_and_rejects_link_cycles(harbor: Path) -> None:
    seed = harbor / "environment/seed"
    seed.mkdir()
    (seed / "init.sql").write_text("insert 1\n")
    (harbor / "environment/init").symlink_to(seed, target_is_directory=True)
    load_definition(harbor, params={})
    (seed / "back").symlink_to(harbor / "environment/init", target_is_directory=True)
    with pytest.raises(TaskError, match="must not form cycles"):
        load_definition(harbor, params={})


def test_input_tree_check_resolves_the_entry_path(harbor: Path) -> None:
    alias = harbor.parent / "alias"
    alias.symlink_to(harbor, target_is_directory=True)
    TaskPaths(harbor).validate_input_tree(alias / "environment")
    (alias / "escape").symlink_to(harbor.parent, target_is_directory=True)
    with pytest.raises(ValueError, match="within the task"):
        TaskPaths(harbor).validate_input_tree(alias / "escape")


def test_hash_includes_relative_names_and_bytes_of_nonconfig_files(warehouse: Path) -> None:
    note = warehouse / "packing-note.txt"
    note.write_bytes(b"red")
    red = load_definition(warehouse, params=PARAMS).task_hash
    note.write_bytes(b"tan")
    tan = load_definition(warehouse, params=PARAMS).task_hash
    assert tan != red
    note.rename(warehouse / "renamed-note.txt")
    assert load_definition(warehouse, params=PARAMS).task_hash != tan


@pytest.mark.parametrize(
    ("field", "path"),
    [
        ("instruction", "missing.md"),
        ("instruction", "../outside.md"),
        ("instruction", "linked.md"),
        ("skills", "instructions/pick.md"),
        ("skills", "linked-dir"),
    ],
)
def test_actor_input_paths_must_be_existing_task_files_or_skill_dirs(warehouse: Path, field: str, path: str) -> None:
    if path in {"../outside.md", "linked.md"}:
        outside = warehouse.parent / "outside.md"
        outside.write_text("External instruction")
        if path == "linked.md":
            (warehouse / path).symlink_to(outside)
    elif path == "linked-dir":
        outside = warehouse.parent / "external-skill"
        outside.mkdir()
        (warehouse / path).symlink_to(outside, target_is_directory=True)
    with pytest.raises(TaskError, match=field + "|" + re.escape(path)):
        load_definition(
            warehouse, params=PARAMS, run_config={"actors": {"picker": {field: [path] if field == "skills" else path}}}
        )


@pytest.mark.parametrize(
    ("before", "after", "key"),
    [
        ('name = "inspector"', 'name = "picker"', "name|picker"),
        ('service = "desk-b"', 'service = "desk-a"', "service|desk-a"),
        ('name = "inspector"', "", "name"),
        ('service = "desk-b"', "", "service"),
        ('instruction = "instructions/inspect.md"', "", "instruction"),
        ('skills_dir = "/skills"', "", "skills_dir"),
        ('service = "desk-b"', 'service = "absent"', "service|absent"),
        ('service = "desk-b"', 'service = "desk-b"\nrolle = "one"', "rolle"),
        ('name = "scanner"', 'name = "scanner"\ntranspoort = "sse"', "transpoort"),
    ],
)
def test_invalid_actor_declarations(warehouse: Path, before: str, after: str, key: str) -> None:
    toml = warehouse / "task.toml"
    toml.write_text(toml.read_text().replace(before, after, 1))
    with pytest.raises(TaskError, match=key):
        load_definition(warehouse, params=PARAMS)


@pytest.mark.parametrize("artifact", ["/receipt.txt", {"source": "/receipt.txt"}])
def test_artifact_without_service_requires_real_main(warehouse: Path, artifact: str | dict[str, str]) -> None:
    (warehouse / "tests/collect.py").unlink()
    with pytest.raises(TaskError, match=r"artifacts\[0\]\.service.*'main'"):
        load_definition(warehouse, params=PARAMS, run_config={"artifacts": [artifact]})


@pytest.mark.parametrize("declaration", ["", 'schema_version = "1.4"', 'schema_version = "3.0"', "schema_version = 3"])
def test_schema_version_does_not_gate_extensions(warehouse: Path, declaration: str) -> None:
    toml = warehouse / "task.toml"
    toml.write_text(toml.read_text().replace('schema_version = "2.0"', declaration))
    definition = load_definition(warehouse, params=PARAMS)
    assert len(definition.actors) == 2 and definition.actors[0].skills
    assert definition.setup and definition.collect and definition.verify


@pytest.mark.parametrize(
    ("change", "key"),
    [
        ({"actors": {"new-worker": {"service": "warehouse", "instruction": "instructions/pick.md"}}}, "new-worker"),
        ({"actors": {"picker": {"service": "new-desk"}}}, "service|new-desk"),
        ({"actors": {"picker": {"service": "main"}}}, "service|main"),
        ({"actors": {"picker": {"name": "other"}}}, "actors.picker.name"),
        ({"agent": {"timeout_sec": 50}}, "timeout_sec"),
        ({"agent": {"user": "packer"}}, "user"),
        ({"environment": {"env": {"LABEL": "packed"}}}, "env"),
        ({"environment": {"workdir": "/work"}}, "workdir"),
        ({"environment": {"skills_dir": "/skills"}}, "skills_dir"),
        ({"environment": {"mcp_servers": [{"name": "catalog", "url": "http://catalog"}]}}, "mcp_servers"),
        ({"verifier": {"environment": {"docker_image": "example.invalid/checker:1"}}}, "environment"),
        ({"verifier": {"collect": [{"command": "record-order", "service": "warehouse"}]}}, "collect"),
        ({"artifacts": ["/work/order.json"]}, "artifacts|collect"),
        ({"environment": {"healthcheck": {"command": "true", "retryz": 4}}}, "retryz"),
    ],
)
def test_invalid_merged_definition(warehouse: Path, change: dict[str, Any], key: str) -> None:
    with pytest.raises(TaskError, match=key):
        load_definition(warehouse, params=PARAMS, run_config=change)


@pytest.mark.parametrize(
    ("change", "key"),
    [
        ({"steps": [{"name": "pack"}]}, "steps"),
        ({"multi_step_reward_strategy": "mean"}, "multi_step_reward_strategy"),
    ],
)
def test_unsupported_harbor_fields_are_distinguished(harbor: Path, change: dict[str, Any], key: str) -> None:
    with pytest.raises(TaskError, match=key) as exc:
        load_definition(harbor, params={}, run_config=change)
    assert "support" in str(exc.value).lower()


@pytest.mark.parametrize("name", ["tests/Dockerfile", "steps"])
def test_unsupported_harbor_layout(harbor: Path, name: str) -> None:
    path = harbor / name
    if name == "tests/Dockerfile":
        (harbor / "tests/test.sh").unlink()  # Harbor marks this bundled, but Flotilla cannot build it.
    if name == "steps":
        path.mkdir()
    else:
        path.write_text("FROM example.invalid/packer:1\n" if name == "tests/Dockerfile" else "{}")
    with pytest.raises(TaskError, match=re.escape(path.name)) as exc:
        load_definition(harbor, params={}, run_config={"verifier": {"environment_mode": "separate"}})
    assert "support" in str(exc.value).lower()


def test_separate_compose_requires_main_even_without_local_script(harbor: Path) -> None:
    (harbor / "tests/test.sh").unlink()
    (harbor / "tests/docker-compose.yaml").write_text("services:\n  other:\n    image: example.invalid/checker:1\n")
    with pytest.raises(TaskError, match="main"):
        load_definition(harbor, params={}, run_config={"verifier": {"environment_mode": "separate"}})


def test_root_trajectory_is_the_harbor_actors_and_part_of_the_hash(harbor: Path) -> None:
    before = load_definition(harbor, params={}).task_hash
    (harbor / "trajectory.json").write_text('{"steps": []}')
    definition = load_definition(harbor, params={})
    (actor,) = definition.actors
    assert actor.trajectory == (harbor / "trajectory.json").resolve()
    assert definition.task_hash != before


def test_an_actor_names_its_own_trajectory(harbor: Path) -> None:
    (harbor / "replay.json").write_text("{}")
    definition = load_definition(harbor, params={}, run_config={"actors": {"main": {"trajectory": "replay.json"}}})
    assert definition.actors[0].trajectory == (harbor / "replay.json").resolve()
    with pytest.raises(TaskError, match="trajectory"):
        load_definition(harbor, params={}, run_config={"actors": {"main": {"trajectory": "missing.json"}}})

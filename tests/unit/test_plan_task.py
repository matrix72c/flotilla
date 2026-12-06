"""Planning a task directly: what `plan_task` refuses, and what it computes.

The claim that this produces the same trial as the release path is made by
`tests/contract/plan_equivalence.py`. What is stated here is what `plan_task` decides on its own:
which tasks it refuses, and the shape of the two reference kinds — the directories the client
uploads into each sandbox, and the shared volumes a trial owns when references share live storage.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from flotilla.compose.plan_task import NO_OVERLAY, AgentOverlay, PlanError, plan_task
from flotilla.compose.task import load_task
from flotilla.config import ResourceDefaults
from flotilla.core.admission import admission_errors
from flotilla.models.plan import Upload
from flotilla.models.platform import EnvironmentRequirements, TpuRequest
from flotilla.platform.base import Capabilities, Resources
from flotilla.runtime.client import with_resources

APP = "r.io/ns/app@sha256:" + "a" * 64
PEER = "r.io/ns/peer@sha256:" + "b" * 64

ROOT_CONFIG: dict[str, Any] = {"User": "0:0", "WorkingDir": "/app", "Env": ["IMAGE_ONLY=from-image"]}


class Configs:
    def __init__(self, **overrides: Mapping[str, Any]) -> None:
        self.configs: dict[str, Mapping[str, Any]] = {APP: ROOT_CONFIG, PEER: ROOT_CONFIG, **overrides}
        self.reads: list[str] = []

    def resolve(self, image: str) -> tuple[str, Mapping[str, Any]]:
        self.reads.append(image)
        return image, self.configs[image]

    def close(self) -> None:
        pass  # holds no connection


POLICY = ResourceDefaults.model_validate({"default": {"cpu": "1", "memory": "2Gi"}})


def task_dir(root: Path, *, toml: str = "", compose: str | None = None, files: Mapping[str, str] = {}) -> Path:
    path = root / "task"
    (path / "environment").mkdir(parents=True, exist_ok=True)
    (path / "task.toml").write_text(f'[environment]\ndocker_image = "{APP}"\n' + toml)
    if compose is not None:
        (path / "environment/docker-compose.yaml").write_text(compose)
    for relative, text in files.items():
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return path


def plan(path: Path, *, configs: Configs | None = None, **kwargs: Any) -> Any:
    task = load_task(path)
    return plan_task(
        task,
        path,
        configs=configs or Configs(),
        resources=POLICY.for_services(task.name, {n: s.resources for n, s in task.project.services.items()}),
        **kwargs,
    )


def test_the_plan_carries_the_task_directory_the_run_named(tmp_path: Path) -> None:
    """Uploads and volume sources are read from the task directory, so the plan carries it."""
    result = plan(task_dir(tmp_path))
    assert result.task_dir == tmp_path / "task"


def test_environment_requirements_reach_admission_on_main_only(tmp_path: Path, caps: Capabilities) -> None:
    path = task_dir(
        tmp_path,
        toml='storage_mb=128\ngpus=2\ngpu_types=["T4"]\nos="windows"\ntpu={type="v6e", topology="2x4"}\n',
        compose=f"services:\n  main:\n    image: {APP}\n  helper:\n    image: {PEER}\n",
    )
    result = with_resources(plan(path), {"main": {"cpu": "3"}})
    assert result.units["main"].requirements == EnvironmentRequirements(
        128, 2, ("T4",), TpuRequest("v6e", "2x4"), "windows"
    )
    assert result.units["helper"].requirements == EnvironmentRequirements()
    assert list(admission_errors(result, caps)) == [
        "main: deployment cannot set storage_mb",
        "main: deployment cannot request gpus",
        "main: deployment cannot select gpu_types",
        "main: deployment cannot request a tpu",
        "main: deployment cannot select os 'windows'",
    ]
    supported = replace(
        caps, storage_limit=True, gpus=True, gpu_types=True, tpu=True, supported_os=frozenset({"linux", "windows"})
    )
    assert not list(admission_errors(result, supported))
    assert list(admission_errors(result, replace(supported, gpu_types=False))) == [
        "main: deployment cannot select gpu_types"
    ]


@pytest.mark.parametrize("declarations", ["", 'os="linux"\ngpus=0\ngpu_types=[]'])
def test_default_resources_need_no_optional_capability(tmp_path: Path, declarations: str, caps: Capabilities) -> None:
    result = plan(task_dir(tmp_path, toml=declarations))
    assert not list(admission_errors(result, caps))


def test_a_read_only_bind_is_an_upload(tmp_path: Path) -> None:
    """One reference, read-only: the same bytes per sandbox, with no live sharing to preserve."""
    path = task_dir(
        tmp_path,
        compose="services:\n  main:\n    volumes:\n      - ./conf:/etc/app:ro\n",
        files={"environment/conf/app.conf": "x\n"},
    )
    result = plan(path)
    assert result.volumes == ()
    assert result.units["main"].mounts == ()
    assert result.units["main"].uploads == (Upload(Path("environment/conf"), "/etc/app"),)


def test_secrets_and_configs_are_per_sandbox_uploads(tmp_path: Path) -> None:
    """The file form lands as one file per referencing sandbox, at the Compose default paths."""
    path = task_dir(
        tmp_path,
        compose=f"""services:
  main:
    secrets:
      - db_password
  peer:
    image: {PEER}
    command: ["/bin/true"]
    configs:
      - source: nginx
        target: /etc/nginx/nginx.conf
secrets:
  db_password:
    file: ./pass.txt
configs:
  nginx:
    file: nginx.conf
""",
        files={"environment/pass.txt": "pw\n", "environment/nginx.conf": "conf\n"},
    )
    result = plan(path)
    assert result.volumes == ()
    assert result.units["main"].uploads == (Upload(Path("environment/pass.txt"), "/run/secrets/db_password"),)
    assert result.units["peer"].uploads == (Upload(Path("environment/nginx.conf"), "/etc/nginx/nginx.conf"),)


def test_a_missing_secret_file_is_a_rejection_not_a_silent_empty_mount(tmp_path: Path) -> None:
    path = task_dir(
        tmp_path,
        compose="services:\n  main:\n    secrets: [db_password]\nsecrets:\n  db_password:\n    file: ./pass.txt\n",
    )
    with pytest.raises(PlanError, match="not a file or directory"):
        plan(path)


def test_a_writable_bind_one_reference_is_an_upload(tmp_path: Path) -> None:
    """A single writer needs no shared storage either: the unit gets its own uploaded copy."""
    path = task_dir(
        tmp_path,
        compose="services:\n  main:\n    volumes:\n      - ./conf:/etc/app\n",
        files={"environment/conf/app.conf": "x\n"},
    )
    result = plan(path)
    assert result.volumes == ()
    assert result.units["main"].mounts == ()
    assert result.units["main"].uploads == (Upload(Path("environment/conf"), "/etc/app"),)


def test_a_bind_two_references_share_is_the_trials_own_copy(tmp_path: Path) -> None:
    """Two references with a writer keep one backing object, seeded from the task directory."""
    path = task_dir(
        tmp_path,
        compose=f"""services:
  main:
    volumes:
      - ./conf:/etc/app
  peer:
    image: {PEER}
    command: ["/bin/true"]
    volumes:
      - ./conf:/peer/conf:ro
""",
        files={"environment/conf/app.conf": "x\n"},
    )
    result = plan(path)
    assert [(v.key, v.copy_from) for v in result.volumes] == [("binds/0", "environment/conf")]
    assert [(m.key, m.mount_path, m.read_only) for m in result.units["main"].mounts] == [("binds/0", "/etc/app", False)]
    assert [(m.key, m.mount_path, m.read_only) for m in result.units["peer"].mounts] == [
        ("binds/0", "/peer/conf", True)
    ]
    assert result.units["main"].uploads == ()
    assert result.units["peer"].uploads == ()


def test_a_subpath_reference_mounts_inside_the_shared_root(tmp_path: Path) -> None:
    """A deeper bind source is a mount of the ancestor group's subpath, not its own object."""
    path = task_dir(
        tmp_path,
        compose=f"""services:
  main:
    volumes:
      - ./conf:/etc/app
  peer:
    image: {PEER}
    command: ["/bin/true"]
    volumes:
      - ./conf/nested:/peer/nested
""",
        files={"environment/conf/nested/data.txt": "x\n"},
    )
    result = plan(path)
    assert [(v.key, v.copy_from) for v in result.volumes] == [("binds/0", "environment/conf")]
    assert [(m.key, m.mount_path, m.read_only) for m in result.units["peer"].mounts] == [
        ("binds/0/nested", "/peer/nested", False)
    ]


def test_a_named_volume_one_reference_is_an_empty_upload(tmp_path: Path) -> None:
    path = task_dir(
        tmp_path,
        compose='services:\n  main:\n    volumes:\n      - "state:/var/state"\nvolumes:\n  state: {}\n',
    )
    result = plan(path)
    assert result.volumes == ()
    assert result.units["main"].uploads == (Upload(None, "/var/state"),)


def test_a_named_volume_two_references_stays_shared_storage(tmp_path: Path) -> None:
    path = task_dir(
        tmp_path,
        compose=f"""services:
  main:
    volumes:
      - "state:/var/state"
  peer:
    image: {PEER}
    command: ["/bin/true"]
    volumes:
      - "state:/peer/state"
volumes:
  state: {{}}
""",
    )
    result = plan(path)
    assert [(v.key, v.copy_from) for v in result.volumes] == [("state", None)]
    assert [(m.key, m.mount_path, m.read_only) for m in result.units["main"].mounts] == [("state", "/var/state", False)]


def test_a_read_only_root_service_mounts_instead_of_uploading(tmp_path: Path) -> None:
    """A read-only root filesystem cannot receive an upload, so its references stay trial mounts."""
    path = task_dir(
        tmp_path,
        compose="services:\n  main:\n    read_only: true\n    volumes:\n      - ./conf:/etc/app:ro\n",
        files={"environment/conf/app.conf": "x\n"},
    )
    result = plan(path)
    assert [(v.key, v.copy_from) for v in result.volumes] == [("binds/0", "environment/conf")]
    assert [(m.key, m.mount_path, m.read_only) for m in result.units["main"].mounts] == [("binds/0", "/etc/app", True)]
    assert result.units["main"].uploads == ()


def test_a_writable_bind_on_a_read_only_root_service_is_trial_storage(tmp_path: Path) -> None:
    path = task_dir(
        tmp_path,
        compose="services:\n  main:\n    read_only: true\n    volumes:\n      - ./conf:/etc/app\n",
        files={"environment/conf/app.conf": "x\n"},
    )
    result = plan(path)
    assert [(v.key, v.copy_from) for v in result.volumes] == [("binds/0", "environment/conf")]
    assert [(m.key, m.mount_path, m.read_only) for m in result.units["main"].mounts] == [("binds/0", "/etc/app", False)]
    assert result.units["main"].uploads == ()


def test_a_read_only_group_with_one_locked_service_mounts_for_every_reference(tmp_path: Path) -> None:
    """Sharing the group with a locked service routes the whole group to shared storage."""
    path = task_dir(
        tmp_path,
        compose=f"""services:
  main:
    volumes:
      - ./conf:/etc/app:ro
  peer:
    image: {PEER}
    command: ["/bin/true"]
    read_only: true
    volumes:
      - ./conf:/peer/conf:ro
""",
        files={"environment/conf/app.conf": "x\n"},
    )
    result = plan(path)
    assert [(v.key, v.copy_from) for v in result.volumes] == [("binds/0", "environment/conf")]
    assert [(m.key, m.mount_path, m.read_only) for m in result.units["main"].mounts] == [("binds/0", "/etc/app", True)]
    assert [(m.key, m.mount_path, m.read_only) for m in result.units["peer"].mounts] == [
        ("binds/0", "/peer/conf", True)
    ]
    assert result.units["main"].uploads == ()
    assert result.units["peer"].uploads == ()


def test_a_named_volume_on_a_read_only_root_service_is_trial_storage(tmp_path: Path) -> None:
    compose = (
        'services:\n  main:\n    read_only: true\n    volumes:\n      - "state:/var/state"\nvolumes:\n  state: {}\n'
    )
    path = task_dir(tmp_path, compose=compose)
    result = plan(path)
    assert [(v.key, v.copy_from) for v in result.volumes] == [("state", None)]
    assert [(m.key, m.mount_path, m.read_only) for m in result.units["main"].mounts] == [("state", "/var/state", False)]
    assert result.units["main"].uploads == ()


def test_a_read_only_file_bind_is_an_upload(tmp_path: Path) -> None:
    """A trial volume is a directory and cannot back one file, so a file never needs storage."""
    path = task_dir(
        tmp_path,
        compose="services:\n  main:\n    volumes:\n      - ./entry.sh:/entry.sh:ro\n",
        files={"environment/entry.sh": "#!/bin/sh\nexit 0\n"},
    )
    result = plan(path)
    assert result.volumes == ()
    assert result.units["main"].mounts == ()
    assert result.units["main"].uploads == (Upload(Path("environment/entry.sh"), "/entry.sh"),)


def test_a_writable_file_bind_one_reference_is_an_upload(tmp_path: Path) -> None:
    path = task_dir(
        tmp_path,
        compose="services:\n  main:\n    volumes:\n      - ./entry.sh:/entry.sh\n",
        files={"environment/entry.sh": "#!/bin/sh\nexit 0\n"},
    )
    result = plan(path)
    assert result.volumes == ()
    assert result.units["main"].uploads == (Upload(Path("environment/entry.sh"), "/entry.sh"),)


def test_two_read_only_references_to_one_file_upload_to_each(tmp_path: Path) -> None:
    """Same bytes per sandbox: two read-only references to a file need no live sharing either."""
    path = task_dir(
        tmp_path,
        compose=f"""services:
  main:
    volumes:
      - ./entry.sh:/entry.sh:ro
  peer:
    image: {PEER}
    command: ["/bin/true"]
    volumes:
      - ./entry.sh:/peer/entry.sh:ro
""",
        files={"environment/entry.sh": "#!/bin/sh\nexit 0\n"},
    )
    result = plan(path)
    assert result.volumes == ()
    assert result.units["main"].uploads == (Upload(Path("environment/entry.sh"), "/entry.sh"),)
    assert result.units["peer"].uploads == (Upload(Path("environment/entry.sh"), "/peer/entry.sh"),)


def test_a_file_bind_on_a_read_only_root_service_is_refused(tmp_path: Path) -> None:
    """A read-only root can receive no upload, and a file cannot be shared storage instead."""
    path = task_dir(
        tmp_path,
        compose="services:\n  main:\n    read_only: true\n    volumes:\n      - ./entry.sh:/entry.sh:ro\n",
        files={"environment/entry.sh": "#!/bin/sh\nexit 0\n"},
    )
    with pytest.raises(PlanError, match="read-only root"):
        plan(path)


def test_a_file_bind_nested_in_a_shared_volume_uploads_into_the_mount(tmp_path: Path) -> None:
    """The vulhub shape: a writable shared volume at /tmp and a read-only file bind at /tmp/pwn.

    Docker would mount the bind over the volume; the client uploads the file into the live
    mount instead, which the create phase has up before the upload stage runs.
    """
    compose = f"""services:
  main:
    volumes:
      - "secrets:/tmp"
      - ./rce/pwn.sh:/tmp/pwn:ro
  peer:
    image: {PEER}
    command: ["/bin/true"]
    volumes:
      - "secrets:/secrets"
volumes:
  secrets: {{}}
"""
    path = task_dir(tmp_path, compose=compose, files={"environment/rce/pwn.sh": "#!/bin/sh\n"})
    result = plan(path)
    assert [(v.key, v.copy_from) for v in result.volumes] == [("secrets", None)]
    assert [(m.key, m.mount_path, m.read_only) for m in result.units["main"].mounts] == [("secrets", "/tmp", False)]
    assert result.units["main"].uploads == (Upload(Path("environment/rce/pwn.sh"), "/tmp/pwn"),)


def test_a_missing_upload_source_is_refused(tmp_path: Path) -> None:
    """The client reads the source directory itself, so it must exist where the plan is made."""
    path = task_dir(tmp_path, compose="services:\n  main:\n    volumes:\n      - ./conf:/etc/app:ro\n")
    with pytest.raises(PlanError, match="is not a file or directory the client can read"):
        plan(path)


def test_a_missing_volume_source_is_refused(tmp_path: Path) -> None:
    compose = f"""services:
  main:
    volumes:
      - ./conf:/etc/app
  peer:
    image: {PEER}
    command: ["/bin/true"]
    volumes:
      - ./conf:/peer/conf
"""
    path = task_dir(tmp_path, compose=compose)
    with pytest.raises(PlanError, match="is not a file or directory the client can read"):
        plan(path)


def test_an_image_is_read_once_however_many_services_share_it(tmp_path: Path) -> None:
    path = task_dir(
        tmp_path,
        compose=f'services:\n  main: {{}}\n  peer:\n    image: {APP}\n    command: ["/bin/true"]\n',
    )
    configs = Configs()
    plan(path, configs=configs)
    # Two services, one digest: the caller's cache collapses the second read.
    assert set(configs.reads) == {APP}


def test_a_service_image_named_by_a_tag_is_pinned_in_the_plan(tmp_path: Path) -> None:
    """The task names a tag; the plan's units name the digest that tag resolved to."""

    class Tagged(Configs):
        def resolve(self, image: str) -> tuple[str, Mapping[str, Any]]:
            self.reads.append(image)
            return APP, self.configs[APP]

    path = task_dir(
        tmp_path,
        compose=(
            "services:\n  main:\n    image: r.io/ns/app:v1\n"
            '  peer:\n    image: r.io/ns/app:v1\n    command: ["/bin/true"]\n'
        ),
    )
    # Without `docker_image`, the compose image is what the services run.
    (path / "task.toml").write_text('[task]\nname = "task"\n')
    result = plan(path, configs=Tagged())
    assert {unit.image for unit in result.units.values()} == {APP}


def test_a_rejected_task_does_not_become_a_plan(tmp_path: Path) -> None:
    path = task_dir(tmp_path, compose="services:\n  main:\n    pid: host\n")
    with pytest.raises(PlanError, match=r"services\.main\.pid"):
        plan(path)


def test_a_service_running_as_a_named_user_is_refused(tmp_path: Path) -> None:
    """Resolving a name meant creating a container from the image to read its /etc/passwd."""
    path = task_dir(tmp_path, compose='services:\n  main:\n    user: "app"\n')
    with pytest.raises(PlanError, match="numeric uid"):
        plan(path)


def test_a_non_root_image_needs_backend_support(tmp_path: Path, caps: Capabilities) -> None:
    """The exec daemon is the sandbox entrypoint and needs a root image."""
    path = task_dir(tmp_path)
    result = plan(path, configs=Configs(**{APP: {"User": "1000:1000"}}))
    assert result.units["main"].context.uid == 1000
    assert any("image USER" in error for error in admission_errors(result, caps))
    assert not list(admission_errors(result, replace(caps, non_root_image_user=True)))


def test_a_numeric_compose_user_runs_as_itself(tmp_path: Path) -> None:
    path = task_dir(tmp_path, compose='services:\n  main:\n    user: "1000:1000"\n')
    result = plan(path)
    assert (result.units["main"].context.uid, result.units["main"].context.gid) == (1000, 1000)


def test_missing_resources_are_refused_rather_than_defaulted(tmp_path: Path) -> None:
    task = load_task(task_dir(tmp_path))
    with pytest.raises(PlanError, match="no resources resolved"):
        plan_task(task, tmp_path / "task", configs=Configs(), resources={})


def test_an_unsized_tmpfs_takes_its_size_from_the_resolved_memory(tmp_path: Path) -> None:
    path = task_dir(tmp_path, compose="services:\n  main:\n    tmpfs:\n      - /scratch\n")
    task = load_task(path)
    result = plan_task(
        task,
        path,
        configs=Configs(),
        resources={"main": Resources(cpu="1", memory="4Gi")},
    )
    mount = result.units["main"].tmpfs_mounts[0]
    assert mount.mount_path == "/scratch"
    assert mount.size_bytes is not None and mount.size_bytes > 0


def test_the_agent_overlay_extends_the_services_own_value(tmp_path: Path) -> None:
    path = task_dir(tmp_path, compose="services:\n  main:\n    environment:\n      PATH: /declared\n")
    result = plan(path, overlay=AgentOverlay(env={"PATH": "/overlay:${PATH}"}))
    assert result.units["main"].context.env["PATH"] == "/overlay:/declared"


def test_the_overlay_can_name_other_services(tmp_path: Path) -> None:
    path = task_dir(
        tmp_path,
        compose=f'services:\n  main: {{}}\n  peer:\n    image: {PEER}\n    command: ["/bin/true"]\n',
    )
    result = plan(path, overlay=AgentOverlay(env={"MARKER": "set"}, services=frozenset({"peer"})))
    assert result.units["peer"].context.env["MARKER"] == "set"
    assert "MARKER" not in result.units["main"].context.env


def test_an_overlay_on_an_unknown_service_is_refused(tmp_path: Path) -> None:
    path = task_dir(tmp_path)
    with pytest.raises(PlanError, match="does not define"):
        plan(path, overlay=AgentOverlay(env={"X": "1"}, services=frozenset({"absent"})))


def test_a_task_with_no_mounts_has_no_uploads(tmp_path: Path) -> None:
    """A task whose services mount nothing uploads nothing."""
    result = plan(task_dir(tmp_path))
    assert result.units["main"].uploads == ()
    assert result.volumes == ()


def test_external_units_are_the_services_on_a_non_internal_network(tmp_path: Path) -> None:
    path = task_dir(
        tmp_path,
        compose=f"""services:
  main:
    networks: [front]
  peer:
    image: {PEER}
    command: ["/bin/true"]
    networks: [back]
networks:
  front: {{}}
  back:
    internal: true
""",
    )
    result = plan(path)
    assert result.external_units == frozenset({"main"})


def test_the_hosts_table_names_services_aliases_and_hostnames(tmp_path: Path) -> None:
    path = task_dir(
        tmp_path,
        compose=f"""services:
  main:
    networks: [back]
  peer:
    image: {PEER}
    command: ["/bin/true"]
    hostname: peer-host
    networks:
      back:
        aliases: [primary]
networks:
  back: {{}}
""",
    )
    result = plan(path)
    assert result.networks["back"].names == {
        "main": frozenset({"main"}),
        "peer": frozenset({"peer"}),
        "peer-host": frozenset({"peer"}),
        "primary": frozenset({"peer"}),
    }


def test_no_overlay_is_the_default(tmp_path: Path) -> None:
    path = task_dir(tmp_path, compose="services:\n  main:\n    environment:\n      DECLARED: value\n")
    assert plan(path, overlay=NO_OVERLAY).units["main"].context.env["DECLARED"] == "value"

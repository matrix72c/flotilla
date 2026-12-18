"""`PlatformConfig`: load validation and core/backend translation."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from flotilla.config import ConfigError, PlatformConfig
from flotilla.platform.base import FlotillaError
from flotilla.storage.sandbox import SandboxSettings
from flotilla.testing.config import config, config_data
from flotilla.testing.platform import FakePlatform, ManualClock

# ───────────────────────────── Loading ─────────────────────────────


def test_a_spec_is_constructed_not_parsed() -> None:
    """Backend settings reach the backend from the object a caller built, with no file in between."""
    cfg = PlatformConfig.from_mapping(
        {
            "opensandbox": {
                "endpoint": "http://os.test",
                "credential_env": "FLOTILLA_CRED",
                "network": {"sandbox_cidrs": ["10.0.0.0/16"]},
                "create_fields": {"ports": [{"containerPort": 44772, "name": "execd", "protocol": "tcp"}]},
            },
            "storage": {"volumes": "host", "host_path": "/srv/flotilla"},
        }
    )
    assert cfg.opensandbox_settings().create_fields["ports"][0]["containerPort"] == 44772
    assert cfg.storage_settings().host_path == "/srv/flotilla"


def test_a_platform_is_loaded_from_the_file_the_site_ships(tmp_path: Path) -> None:
    """`flotilla gc` has only a file to go on, so the file has to reach the same spec the client used."""
    from flotilla.testing.config import toml_file

    cfg = config()
    assert PlatformConfig.from_toml(toml_file(cfg, tmp_path / "platform.toml")) == cfg
    with pytest.raises(ConfigError, match="cannot read"):
        PlatformConfig.from_toml(tmp_path / "absent.toml")
    broken = tmp_path / "broken.toml"
    broken.write_text("backend = \n")
    with pytest.raises(ConfigError, match="not valid TOML"):
        PlatformConfig.from_toml(broken)


def test_a_platform_file_selects_its_backend(tmp_path: Path) -> None:
    """`backend` selects the table the settings come from; the built-in default needs [opensandbox]."""
    path = tmp_path / "platform.toml"
    path.write_text(
        'backend = "opensandbox"\n'
        "[opensandbox]\n"
        'endpoint = "http://os.test"\n'
        'credential_env = "FLOTILLA_CRED"\n'
        "\n[opensandbox.network]\n"
        'sandbox_cidrs = ["10.0.0.0/16"]\n'
        "\n[storage]\n"
        'host_path = "/srv/flotilla"\n'
    )
    cfg = PlatformConfig.from_toml(path)
    assert cfg.backend == "opensandbox" and cfg.opensandbox_settings().credential_env == "FLOTILLA_CRED"
    with pytest.raises(ValidationError, match=r"\[opensandbox\] is required"):
        PlatformConfig.from_mapping({**config_data(), "opensandbox": None})
    with pytest.raises(ValidationError, match=r"unknown backend"):
        PlatformConfig.from_mapping({**config_data(), "backend": "other"})


def test_group_extension_is_optional() -> None:
    assert config().opensandbox_settings().group_extension is None
    data = config_data()
    data["opensandbox"] = {**data["opensandbox"], "group_extension": "sandboxGroup"}
    assert PlatformConfig.from_mapping(data).opensandbox_settings().group_extension == "sandboxGroup"


def test_volume_ownership_names_instance_classes() -> None:
    assert config().opensandbox_settings().volume_ownership == ()
    data = config_data()
    data["opensandbox"] = {**data["opensandbox"], "volume_ownership": ["ordinary", "privileged"]}
    assert PlatformConfig.from_mapping(data).opensandbox_settings().volume_ownership == ("ordinary", "privileged")


@pytest.mark.parametrize("value", [True, ["unit"], "ordinary", ["ordinary", True]])
def test_volume_ownership_rejects_anything_but_class_names(value: Any) -> None:
    data = config_data()
    data["opensandbox"] = {**data["opensandbox"], "volume_ownership": value}
    with pytest.raises(ValidationError):
        PlatformConfig.from_mapping(data)


def test_pvc_storage_translates_to_settings() -> None:
    cfg = config(storage={"volumes": "pvc", "claim_name": "project-data", "root_subpath": "opt/flotilla"})
    settings = cfg.storage_settings()
    assert (settings.volumes, settings.claim_name, settings.root_subpath) == ("pvc", "project-data", "opt/flotilla")


@pytest.mark.parametrize(
    "storage",
    [
        {},  # host form missing host_path
        {"host_path": " @user"},
        {"host_path": "@user\n"},
        {"host_path": "@user\t"},
        {"host_path": "/mnt", "claim_name": "data"},  # host form does not take pvc fields
        {"host_path": "@user", "root_subpath": "../other"},
        {"volumes": "pvc"},  # pvc form missing claim_name
        {"volumes": "pvc", "claim_name": "Bad_Claim"},
        {"volumes": "nfs", "host_path": "/mnt"},  # unsupported volume form
        {"volumes": "pvc", "claim_name": "data", "host_path": "/mnt"},
        {"volumes": "pvc", "claim_name": "c", "root_subpath": "/abs"},
        {"volumes": "pvc", "claim_name": "c", "root_subpath": "opt/../x"},
        {"volumes": "pvc", "claim_name": "c", "root_subpath": "opt/"},
    ],
)
def test_rejects_invalid_storage(storage: dict[str, Any]) -> None:
    """The `Storage` config model validates the whole form at load; `StorageSettings` trusts it."""
    with pytest.raises(ValidationError):
        config(storage=storage)


def test_endpoint_trailing_slash_normalized() -> None:
    assert config().opensandbox_settings().endpoint == "http://os.test"


@pytest.mark.parametrize(
    "sections",
    [
        {"unknown": {}},  # unknown section
        {
            "opensandbox": {**config_data()["opensandbox"], "credential": "ak:sk"}
        },  # credentials must not be in the config
        {"opensandbox": {**config_data()["opensandbox"], "credential_env": "ak:sk"}},
        {"opensandbox": {**config_data()["opensandbox"], "endpoint": "os.test"}},
    ],
)
def test_rejects_invalid_config(sections: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        config(**sections)


def test_unrestricted_egress_needs_a_cidr_link_with_platform_cidrs() -> None:
    """`any` leaves everything but the platform's own ranges open, so the backend only offers it when it knows them;
    a sandbox link has no `any` policy at all."""
    sandbox_only = {**config_data()["opensandbox"], "network": {"sandbox_cidrs": ["10.0.0.0/16"]}}
    assert config(opensandbox=sandbox_only).platform_capabilities().external_forms == {"none", "allowlist"}
    linked = {**config_data()["opensandbox"], "network": {"link": "sandbox", "platform_cidrs": ["10.1.0.0/16"]}}
    assert config(opensandbox=linked).platform_capabilities().external_forms == {"none", "allowlist"}
    assert config().platform_capabilities().external_forms == {"none", "allowlist", "any"}


@pytest.mark.parametrize("host", ["https://mirror.example", "sandbox:any", "0.0.0.0/0", "::/0"])
def test_egress_limit_rejects_invalid_targets(host: str) -> None:
    with pytest.raises(ValidationError, match="egress_allowlist"):
        config(opensandbox={**config_data()["opensandbox"], "network": {"egress_allowlist": [host]}})


def test_sandbox_link_is_explicit_and_translated_without_sandbox_cidrs() -> None:
    assert config().network_settings().link == "cidr"
    cfg = config(opensandbox={**config_data()["opensandbox"], "network": {"link": "sandbox"}})
    assert cfg.network_settings().link == "sandbox"
    assert cfg.network_settings().sandbox_cidrs == ()


def test_credential_from_environment_only() -> None:
    cfg = config()
    assert cfg.credential({"FLOTILLA_CRED": "ak:sk"}) == "ak:sk"
    with pytest.raises(ConfigError, match="FLOTILLA_CRED") as exc:
        cfg.credential({})
    assert "ak:sk" not in str(exc.value)


def test_gc_window_must_exceed_declared_visibility() -> None:
    """The listing budget is a platform fact, so the timing is settled at load, not at gc time: the second of gc's
    two observations must see a unit created just after the first."""
    with pytest.raises(ValidationError, match="gc_window"):
        config(platform={"list_visibility_s": 240.0})
    cfg = config(platform={"list_visibility_s": 240.0}, reaper={"gc_window": 300})
    assert cfg.platform_capabilities().list_visibility_s == 240.0


def test_storage_sandbox_ttl_must_fit_a_declared_platform_cap() -> None:
    with pytest.raises(ValidationError, match="max_ttl_s"):
        config(platform={"max_ttl_s": 300}, storage={"host_path": "/mnt/shared", "sandbox": {"ttl_s": 600}})
    assert config(platform={"max_ttl_s": 7200}).platform_capabilities().max_ttl_seconds == 7200
    assert config().platform_capabilities().max_ttl_seconds is None  # uncapped unless declared


# ───────────────────────────── Translation ─────────────────────────────


def test_translates_to_core_and_backend_settings() -> None:
    cfg = config(reaper={"trial_ttl": 7200}, runtime={"close_timeout_s": 5})
    trial = cfg.trial_settings()
    assert trial.ttl_s == 7200 and trial.process_poll_s == 2
    assert cfg.monitor_settings().ttl_s == 7200
    assert cfg.execd_settings().output_limit_bytes == cfg.runtime.exec_output_limit_bytes
    assert cfg.network_settings().sandbox_cidrs == ("10.0.0.0/16",)
    assert cfg.runtime.close_timeout_s == 5


def test_each_create_request_has_its_own_timeout() -> None:
    """The HTTP request is bounded inside the open's budget, and the backend owns the number."""
    assert config().pacing().create.request_timeout_s == 60
    slow = config(opensandbox={**config_data()["opensandbox"], "create": {"request_timeout_s": 20}})
    assert slow.pacing().create.request_timeout_s == 20


def test_storage_without_a_sandbox_mounts_but_cannot_run_file_operations() -> None:
    cfg = config(storage={"host_path": "/mnt/shared"})  # a gc-only or validate-only deployment file names no image
    storage = cfg.work_storage(FakePlatform(cfg.platform_capabilities(), clock=ManualClock()), ManualClock(), labels={})
    assert storage.mount("k", "/srv", read_only=False).root == "work"
    with pytest.raises(FlotillaError, match=r"storage\.sandbox\.image"):
        asyncio.run(storage.files.list(""))


def test_storage_sandbox_moved_under_storage() -> None:
    with pytest.raises(ValidationError, match=r"\[storage\.sandbox\]"):
        config(storage_sandbox={"image": "reg/x"})
    with pytest.raises(ValidationError, match="only mounted"):
        config(inputs={"datasets": {"host_path": "/mnt/datasets", "sandbox": {"image": "reg/x"}}})


@pytest.mark.parametrize("ttl", [1, 180, 1800, 21600])
def test_configured_trial_ttl_reaches_the_monitor_verbatim(ttl: int) -> None:
    cfg = config(reaper={"trial_ttl": ttl})
    settings = cfg.monitor_settings()
    assert settings.ttl_s == cfg.trial_settings().ttl_s == ttl
    # Values pass through raw: the Monitor clamps renewal timing to the capped TTL itself.
    assert (settings.renew_before_s, settings.renew_margin_s) == (600, 120)


@pytest.mark.parametrize(
    "section",
    [
        {"opensandbox": {**config_data()["opensandbox"], "credential": "AK:SECRET"}},
        {"opensandbox": {**config_data()["opensandbox"], "credential_env": "AK:SECRET"}},
        {"credential": "AK:SECRET"},
    ],
)
def test_validation_errors_never_echo_values(section: dict[str, Any]) -> None:
    # The most common misplacements of a credential: an unknown field or credential_env itself. Error messages carry
    # only the field path and reason (principle 8).
    with pytest.raises(ValidationError) as exc:
        config(**section)
    assert "SECRET" not in str(exc.value)


def test_unknown_link_mode_is_rejected() -> None:
    data = config_data()
    data["opensandbox"]["network"]["link"] = "automatic"
    with pytest.raises(ValueError, match="cidr"):
        PlatformConfig.from_mapping(data)


def test_resource_sections_are_rejected() -> None:
    with pytest.raises(ValueError, match=r"\[resources\]"):
        config(resources={"default": {"service": {}}})


def test_ingress_extension_is_explicit_and_requires_sandbox_id_linking() -> None:
    assert config().network_settings().ingress == "deployment"
    data = config_data()
    data["opensandbox"]["network"]["ingress"] = "sandbox"
    with pytest.raises(ValueError, match="requires link = sandbox"):
        PlatformConfig.from_mapping(data)
    data["opensandbox"]["network"]["link"] = "sandbox"
    cfg = PlatformConfig.from_mapping(data)
    assert cfg.network_settings().ingress == "sandbox"


def test_transfer_scratch_is_a_writable_directory_outside_the_reserved_mounts() -> None:
    assert config().transfer.scratch_dir == "/tmp"
    assert config(transfer={"scratch_dir": "/var/tmp"}).transfer.scratch_dir == "/var/tmp"
    with pytest.raises(ValueError, match="canonical absolute path"):
        config(transfer={"scratch_dir": "tmp"})
    with pytest.raises(ValueError, match="overlap"):
        config(transfer={"scratch_dir": "/.flotilla"})


def test_the_filesystem_protocol_decides_the_filesystem_capabilities() -> None:
    """Read-only rootfs and tmpfs ride on a lifecycle extension, so the upstream dialect lacks them."""
    upstream = config().platform_capabilities()
    assert not (upstream.readonly_rootfs or upstream.native_tmpfs or upstream.shm_size)
    internal = config(
        opensandbox={**config_data()["opensandbox"], "filesystem_protocol": "sandbox-system-v1"}
    ).platform_capabilities()
    assert internal.readonly_rootfs and internal.native_tmpfs and internal.shm_size
    assert internal.filesystem_limits.max_tmpfs_mounts == 8


def test_storage_sandbox_settings_roundtrip() -> None:
    image = "reg/storage@sha256:" + "b" * 64
    cfg = config(storage={"host_path": "/mnt/shared", "sandbox": {"image": image, "ttl_s": 900}})
    restored = PlatformConfig.from_mapping(cfg.model_dump(mode="json"))
    assert restored.storage == cfg.storage
    storage = restored.work_storage(
        FakePlatform(cfg.platform_capabilities(), clock=ManualClock()), ManualClock(), labels={}
    )
    assert storage._settings == SandboxSettings(image=image, ttl_s=900)


@pytest.mark.parametrize("sandbox", [{"ttl_s": 0}, {"image": "reg/x", "extra": 1}])
def test_invalid_storage_sandbox_configuration_is_rejected(sandbox: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="sandbox"):
        config(storage={"host_path": "/mnt/shared", "sandbox": sandbox})


@pytest.mark.parametrize(
    "section",
    [
        {"prepare": {"management_profile": "management"}},
        {"reaper": {"anchor_image": "reg/flotilla@sha256:" + "a" * 64}},
        {"reaper": {"anchor_ttl": 600}},
        {"reaper": {"renew_interval": 60}},
        {"reaper": {"grace": 90}},
        {"opensandbox": {**config_data()["opensandbox"], "management_extensions": {"runtimeClassName": "kata"}}},
    ],
)
def test_anchor_and_management_keys_are_rejected(section: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        config(**section)


def test_datasets_are_declared_by_runs_not_specs() -> None:
    with pytest.raises(ValidationError, match=r"\[datasets\] removed"):
        config(datasets={"tb": {"local_root": "/r", "platform_root": "datasets/tb"}})


def test_named_inputs_bind_their_roots() -> None:
    cfg = config(
        storage={"host_path": "@user", "root_subpath": "work"},
        inputs={
            "datasets": {"host_path": "@user:owner", "root_subpath": "datasets"},
            "runtimes": {"host_path": "@user:owner", "root_subpath": "runtimes"},
        },
    )
    assert cfg.storage_settings().root == "host:@user/work"
    assert cfg.storage_settings_for("datasets").root == "host:@user:owner/datasets"
    assert set(cfg.input_settings()) == {"datasets", "runtimes"}


@pytest.mark.parametrize(
    "update,match",
    [
        ({"inputs": {"work": {"host_path": "@user"}}}, "work"),
        ({"inputs": {"Bad": {"host_path": "@user"}}}, "name"),
    ],
)
def test_input_names_are_checked(update: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        config(**update)

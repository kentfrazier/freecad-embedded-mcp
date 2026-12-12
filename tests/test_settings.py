"""Focused tests for embedded MCP settings persistence and IP parsing.

Covers the v2 schema bootstrap, atomic user-only secret writes, strict
failures on invalid settings, and the rule that legacy RPC autostart keys are
dropped without being interpreted as v2 consent.
"""

import ipaddress
import json
import os
import stat
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ADDON_DIR = Path(__file__).resolve().parents[1] / "addon" / "FreeCADMCP"
if str(ADDON_DIR) not in sys.path:
    sys.path.insert(0, str(ADDON_DIR))

from mcp_server.ip_parse import parse_allowed_networks, validate_allowed_ips
from mcp_server.settings import (
    DEFAULT_ALLOWED_IPS,
    DEFAULT_PORT,
    SettingsError,
    connection_credential,
    load_settings,
    save_settings,
    suppress_project_trust_warning,
)

POSIX = os.name == "posix"
LOCAL_TOKEN = "a" * 43


def valid_settings(**overrides):
    settings = {
        "port": 9876,
        "local_token": LOCAL_TOKEN,
        "token": "unit-test-token",
        "auto_start": False,
        "allowed_ips": "127.0.0.1",
        "allowed_roots": [os.path.expanduser("~")],
    }
    settings.update(overrides)
    return settings


# --------------------------------------------------------------------------
# GUI independence


# --------------------------------------------------------------------------
# bootstrap and roundtrip


def test_missing_file_bootstraps_local_defaults(tmp_path):
    path = tmp_path / "settings.json"
    settings = load_settings(str(path))

    assert settings["port"] == DEFAULT_PORT
    assert settings["auto_start"] is False
    assert settings["remote_enabled"] is False
    assert settings["show_project_trust_warning"] is True
    assert settings["allowed_ips"] == DEFAULT_ALLOWED_IPS == ""
    assert settings["allowed_roots"] == [os.path.realpath(os.path.expanduser("~"))]
    assert len(settings["local_token"]) == 43
    assert settings["token"] == ""

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk == settings


def test_warning_suppression_preserves_the_latest_profile_settings(tmp_path):
    path = tmp_path / "settings.json"
    save_settings(valid_settings(), path)
    updated = load_settings(path) | {"port": 7890, "token": "new-token"}
    save_settings(updated, path)
    suppress_project_trust_warning(path)
    assert load_settings(path) == updated | {"show_project_trust_warning": False}


def test_project_warning_preference_can_be_disabled_and_restored(tmp_path):
    path = tmp_path / "settings.json"
    settings = load_settings(path)
    for show_warning in (False, True):
        settings["show_project_trust_warning"] = show_warning
        save_settings(settings, path)
        assert load_settings(path)["show_project_trust_warning"] is show_warning
    with pytest.raises(SettingsError):
        save_settings(settings | {"show_project_trust_warning": "false"}, path)


def test_second_load_returns_same_generated_token(tmp_path):
    path = tmp_path / "settings.json"
    first = load_settings(str(path))
    second = load_settings(str(path))
    other = load_settings(tmp_path / "other-profile" / "settings.json")
    assert first["local_token"] == second["local_token"]
    assert first["local_token"] != other["local_token"]


def test_enrollment_secret_is_independent_and_can_rotate(tmp_path):
    config = valid_settings(require_agent_sessions=True, token="network-bearer")
    path, other_path = tmp_path / "settings.json", tmp_path / "other" / "settings.json"
    first = save_settings(config, path)
    other = save_settings(config, other_path)
    request_token = connection_credential(first)
    assert request_token == connection_credential(load_settings(path))
    assert request_token != connection_credential(other)
    assert request_token != connection_credential(first | {"remote_enabled": True})

    # Removing the private seed rotates enrollment, while both shared bearers remain.
    before = json.loads(path.read_text(encoding="utf-8"))
    del before["session_request_seed"]
    path.write_text(json.dumps(before), encoding="utf-8")
    rotated = load_settings(path)
    assert connection_credential(rotated) != request_token
    assert rotated["local_token"] == first["local_token"]
    assert rotated["token"] == first["token"]


@pytest.mark.skipif(not POSIX, reason="POSIX profile mode bits")
def test_load_rotates_a_seed_from_a_group_readable_file(tmp_path):
    path = tmp_path / "settings.json"
    first = save_settings(valid_settings(require_agent_sessions=True), path)
    path.chmod(0o640)
    loaded = load_settings(path)
    assert connection_credential(loaded) != connection_credential(first)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("rotate", ["remove_seed", "tighten_permissions"])
def test_stale_settings_save_preserves_rotated_enrollment_credentials(tmp_path, rotate):
    path = tmp_path / "settings.json"
    stale = save_settings(valid_settings(require_agent_sessions=True, token="network-bearer"), path)
    if rotate == "remove_seed":
        raw = json.loads(path.read_text(encoding="utf-8"))
        del raw["session_request_seed"]
        path.write_text(json.dumps(raw), encoding="utf-8")
    else:
        if not POSIX:
            pytest.skip("POSIX profile mode bits")
        path.chmod(0o640)
    rotated = load_settings(path)

    saved = save_settings(stale | {"auto_start": True}, path)
    assert saved["auto_start"]
    reloaded = load_settings(path)
    for remote in (False, True):
        fresh = connection_credential(rotated | {"remote_enabled": remote})
        assert fresh != connection_credential(stale | {"remote_enabled": remote})
        assert connection_credential(reloaded | {"remote_enabled": remote}) == fresh


@pytest.mark.parametrize("legacy_file", [False, True])
def test_concurrent_loads_provision_one_credential(tmp_path, legacy_file):
    path = tmp_path / "settings.json"
    if legacy_file:
        path.write_text("{}", encoding="utf-8")
    barrier = threading.Barrier(4, timeout=5)

    def load():
        barrier.wait()
        return load_settings(path)["local_token"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(load) for _ in range(4)]
        tokens = {future.result(timeout=5) for future in futures}
    assert tokens == {json.loads(path.read_text(encoding="utf-8"))["local_token"]}


def test_save_then_load_roundtrip(tmp_path):
    path = tmp_path / "settings.json"
    save_settings(
        valid_settings(
            port=12345,
            auto_start=True,
            allowed_ips="127.0.0.1, 10.0.0.0/8",
            allowed_roots=["~/Projects", "/tmp"],
        ),
        str(path),
    )
    loaded = load_settings(str(path))
    assert loaded["port"] == 12345
    assert loaded["local_token"] == LOCAL_TOKEN
    assert loaded["token"] == "unit-test-token"
    assert loaded["auto_start"] is True
    assert loaded["allowed_ips"] == "127.0.0.1, 10.0.0.0/8"
    assert loaded["allowed_roots"] == [
        os.path.realpath(os.path.expanduser("~/Projects")),
        os.path.realpath("/tmp"),
    ]


def test_settings_save_resolves_symlink_before_parent_navigation(tmp_path):
    path = tmp_path / "settings.json"
    kept = tmp_path / "kept"
    child = kept / "child"
    child.mkdir(parents=True)
    link = tmp_path / "link"
    try:
        link.symlink_to(child, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable")
    checked = []

    saved = save_settings(
        valid_settings(allowed_roots=[str(link / "..")]), path, before_write=checked.append
    )

    assert saved["allowed_roots"] == [str(kept.resolve())]
    assert checked == [saved]
    assert load_settings(path) == saved


@pytest.mark.parametrize("recorded", [False, True])
def test_default_allowed_root_is_recorded_as_the_resolved_home(tmp_path, monkeypatch, recorded):
    home = tmp_path / "home"
    home.mkdir()
    alias = tmp_path / "home-link"
    try:
        alias.symlink_to(home, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable")
    expanduser = os.path.expanduser
    monkeypatch.setattr(
        os.path, "expanduser", lambda path: str(alias) if path == "~" else expanduser(path)
    )

    path = tmp_path / "settings.json"
    if recorded:
        path.write_text('{"allowed_roots_resolved": true}', encoding="utf-8")
    loaded = load_settings(path)

    assert loaded["allowed_roots"] == [str(home.resolve())]
    assert loaded["allowed_roots_resolved"] is True
    assert load_settings(path) == loaded


@pytest.mark.skipif(os.name != "posix", reason="POSIX profile mode bits")
def test_widening_leaves_settings_unchanged_when_saved_profile_is_not_private(tmp_path):
    from mcp_server.agent_sessions import AgentSessionStore

    path = tmp_path / "settings.json"
    kept = tmp_path / "kept"
    kept.mkdir()
    saved = save_settings(valid_settings(allowed_roots=[str(kept)]), path)
    store = AgentSessionStore(path)
    store.save([])
    store.path.chmod(0o644)
    before = path.read_bytes()

    with pytest.raises(SettingsError, match="must be private"):
        save_settings(saved | {"allowed_roots": [str(tmp_path)]}, path)

    assert path.read_bytes() == before


def test_settings_write_failure_reports_that_saved_grants_were_retired(tmp_path, monkeypatch):
    from mcp_server import settings as settings_module
    from mcp_server.agent_sessions import AgentSessionStore, SavedAgentSession, SavedFolder

    config = tmp_path / "settings.json"
    kept, excluded = tmp_path / "kept", tmp_path / "excluded"
    kept.mkdir()
    excluded.mkdir()
    narrow = save_settings(valid_settings(allowed_roots=[str(kept)]), config)
    store = AgentSessionStore(config)
    folder = SavedFolder.current(str(excluded.resolve()))
    store.save([SavedAgentSession("1" * 32, "Designer", "A" * 43, folder.path, (folder,))])

    def fail(_data, _path, _directory):
        raise SettingsError("The settings file is read-only.")

    monkeypatch.setattr(settings_module, "write_profile_json", fail)

    with pytest.raises(settings_module.SettingsWriteAfterPrune, match="read-only"):
        save_settings(narrow | {"allowed_roots": [str(tmp_path)]}, config)

    assert load_settings(config) == narrow
    (record,) = store.load()
    assert record.folders == () and record.working_folder is None


def test_legacy_local_file_gets_a_persistent_token(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"port": 9999, "auto_start_rpc": True}), encoding="utf-8")

    settings = load_settings(str(path))

    assert settings["port"] == 9999
    assert settings["remote_enabled"] is False
    assert settings["auto_start"] is False
    assert settings["token"] == ""
    assert len(settings["local_token"]) == 43
    assert json.loads(path.read_text(encoding="utf-8")) == settings


def test_existing_network_token_is_preserved_separately(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"remote_enabled": True, "token": "custom-network-token"}),
        encoding="utf-8",
    )

    settings = load_settings(path)

    assert settings["remote_enabled"] is True
    assert settings["token"] == "custom-network-token"
    assert len(settings["local_token"]) == 43
    assert load_settings(path) == settings


def test_remote_without_token_is_generated_and_persisted(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"remote_enabled": True}), encoding="utf-8")

    settings = load_settings(str(path))

    # secrets.token_urlsafe(32) yields a 43-character URL-safe secret.
    assert len(settings["token"]) == 43
    assert json.loads(path.read_text(encoding="utf-8"))["token"] == settings["token"]


def test_remote_save_without_token_fails_closed(tmp_path):
    with pytest.raises(SettingsError):
        save_settings(valid_settings(remote_enabled=True, token=""), str(tmp_path / "s.json"))


# --------------------------------------------------------------------------
# atomic user-only secret writes


@pytest.mark.skipif(not POSIX, reason="POSIX permission bits")
def test_saved_file_has_user_only_permissions(tmp_path):
    path = tmp_path / "settings.json"
    save_settings(valid_settings(), str(path))
    mode = stat.S_IMODE(os.stat(str(path)).st_mode)
    assert mode == 0o600


@pytest.mark.skipif(not POSIX, reason="POSIX permission bits")
def test_replacement_file_restores_user_only_permissions(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(valid_settings()), encoding="utf-8")
    os.chmod(str(path), 0o644)
    save_settings(valid_settings(port=1), str(path))
    mode = stat.S_IMODE(os.stat(str(path)).st_mode)
    assert mode == 0o600


@pytest.mark.skipif(not POSIX, reason="POSIX permission bits")
def test_load_replaces_group_readable_settings_and_rotates_loopback_secret(tmp_path):
    path = tmp_path / "settings.json"
    save_settings(valid_settings(), path)
    path.chmod(0o640)

    loaded = load_settings(path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert loaded["local_token"] != LOCAL_TOKEN
    assert len(loaded["local_token"]) == 43
    assert loaded["token"] == "unit-test-token"
    assert load_settings(path) == loaded


@pytest.mark.skipif(not POSIX, reason="POSIX permission bits")
def test_group_writable_settings_fail_closed(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o660)
    with pytest.raises(SettingsError, match="writable only by its owner"):
        load_settings(path)


def test_failed_migration_exposes_no_ephemeral_credential(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text("{}", encoding="utf-8")

    def fail_replace(_src, _dst):
        raise OSError("disk unavailable")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(SettingsError, match="disk unavailable"):
        load_settings(path)
    assert path.read_text(encoding="utf-8") == "{}"
    assert list(tmp_path.glob(".freecad_mcp_settings-*")) == []


# --------------------------------------------------------------------------
# strict failures


def test_malformed_json_fails_closed(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_settings(str(path))


def test_non_object_json_fails_closed(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_settings(str(path))


@pytest.mark.skipif(not POSIX, reason="POSIX permission bits")
@pytest.mark.skipif(POSIX and os.geteuid() == 0, reason="root reads any file")
def test_unreadable_file_fails_closed(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(valid_settings()), encoding="utf-8")
    os.chmod(str(path), 0o000)
    try:
        with pytest.raises(SettingsError):
            load_settings(str(path))
    finally:
        os.chmod(str(path), 0o600)


@pytest.mark.parametrize("port", ["9876", 70000, -1, True, False, None, 9876.0, [9876]])
def test_invalid_port_fails_closed(tmp_path, port):
    with pytest.raises(SettingsError):
        save_settings(valid_settings(port=port), str(tmp_path / "settings.json"))


@pytest.mark.parametrize("token", [42, b"token", ["x"]])
def test_invalid_token_fails_closed(tmp_path, token):
    with pytest.raises(SettingsError):
        save_settings(valid_settings(token=token), str(tmp_path / "settings.json"))


@pytest.mark.parametrize("token", ["", "   ", None])
def test_blank_network_token_is_valid_in_local_mode(tmp_path, token):
    path = tmp_path / "settings.json"
    save_settings(valid_settings(token=token), str(path))
    assert load_settings(str(path))["token"] == ""


@pytest.mark.parametrize("key", ["local_token", "token"])
@pytest.mark.parametrize("value", [["sensitive-credential"], "sensitive-credential\ninvalid"])
def test_invalid_credentials_do_not_appear_in_settings_errors(tmp_path, key, value):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(valid_settings(**{key: value})), encoding="utf-8")
    with pytest.raises(SettingsError, match=key) as exc:
        load_settings(path)
    assert "sensitive-credential" not in str(exc.value)


def test_token_with_surrounding_whitespace_is_stored_trimmed(tmp_path):
    """The HTTP layer strips received credentials before comparing, so a
    padded stored token could never authenticate; the stored form must be
    exactly what a client sends."""

    path = tmp_path / "settings.json"
    settings = valid_settings(token="  padded-secret  ")
    save_settings(settings, str(path))

    assert load_settings(str(path))["token"] == "padded-secret"
    assert json.loads(path.read_text(encoding="utf-8"))["token"] == "padded-secret"


@pytest.mark.parametrize(
    "allowed_ips", ["not-an-ip", "127.0.0.1,", ",127.0.0.1", "127.0.0.1,,10.0.0.1", 5]
)
def test_invalid_allowed_ips_fails_closed(tmp_path, allowed_ips):
    with pytest.raises(SettingsError):
        save_settings(valid_settings(allowed_ips=allowed_ips), str(tmp_path / "settings.json"))


@pytest.mark.parametrize("allowed_roots", ["home", "", [""], [42], {"root": 1}, [None]])
def test_invalid_allowed_roots_fails_closed(tmp_path, allowed_roots):
    with pytest.raises(SettingsError):
        save_settings(valid_settings(allowed_roots=allowed_roots), str(tmp_path / "settings.json"))


def test_save_rejects_invalid_settings_and_leaves_file_unchanged(tmp_path):
    path = tmp_path / "settings.json"
    save_settings(valid_settings(), str(path))
    before = path.read_bytes()

    with pytest.raises(SettingsError):
        save_settings(valid_settings(port="bogus"), str(path))

    assert path.read_bytes() == before


# --------------------------------------------------------------------------
# legacy auto-start key is dropped, never migrated; remote_enabled is real


def test_remote_enabled_defaults_false_and_survives_roundtrip(tmp_path):
    path = tmp_path / "settings.json"
    settings = load_settings(str(path))
    assert settings["remote_enabled"] is False

    settings["remote_enabled"] = True
    settings["token"] = "roundtrip-token"
    save_settings(settings, str(path))
    assert load_settings(str(path))["remote_enabled"] is True


@pytest.mark.parametrize("bad_remote", [1, "true", None])
def test_invalid_remote_enabled_fails_closed(tmp_path, bad_remote):
    path = tmp_path / "settings.json"
    with pytest.raises(SettingsError):
        save_settings(valid_settings(remote_enabled=bad_remote), str(path))
    assert not path.exists()


# --------------------------------------------------------------------------
# extracted IP parsing


def test_validate_allowed_ips_accepts_and_reports():
    valid, errors = validate_allowed_ips("127.0.0.1, 10.0.0.0/8, ::1/128")
    assert valid == ["127.0.0.1", "10.0.0.0/8", "::1/128"]
    assert errors == []

    valid, errors = validate_allowed_ips("nope, 127.0.0.1")
    assert valid == ["127.0.0.1"]
    assert len(errors) == 1

    valid, errors = validate_allowed_ips("")
    assert valid == []
    assert errors == []

    valid, errors = validate_allowed_ips("   ")
    assert valid == []
    assert errors == []

    valid, errors = validate_allowed_ips("nope, 127.0.0.1")
    assert valid == ["127.0.0.1"]
    assert len(errors) == 1

    valid, errors = validate_allowed_ips("127.0.0.1,,10.0.0.1")
    assert valid == []
    assert errors


def test_parse_allowed_networks_membership():
    networks = parse_allowed_networks("127.0.0.0/8, 192.168.1.7")
    assert ipaddress.ip_address("127.0.0.1") in networks[0]
    assert ipaddress.ip_address("192.168.1.7") in networks[1]
    assert not any(ipaddress.ip_address("10.1.2.3") in network for network in networks)
    assert not any(ipaddress.ip_address("::1") in network for network in networks)


@pytest.mark.parametrize("separate", [False, True])
def test_agent_session_mode_round_trips_and_allows_scoped_recovery(tmp_path, separate):
    path = tmp_path / "settings.json"
    settings = valid_settings(require_agent_sessions=separate, recovery_enabled=True)
    if not separate:
        settings["recovery_directory"] = str(tmp_path / "recovery")
    save_settings(settings, path)
    loaded = load_settings(path)
    assert loaded["require_agent_sessions"] is separate
    assert loaded["recovery_enabled"] is True
    assert loaded["recovery_directory"] == settings.get("recovery_directory", "")


def test_agent_session_mode_requires_a_boolean(tmp_path):
    with pytest.raises(SettingsError, match="require_agent_sessions"):
        save_settings(valid_settings(require_agent_sessions="true"), tmp_path / "settings.json")

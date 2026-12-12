"""Headless tests for the saved session file's schema and privacy checks."""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

ADDON_DIR = Path(__file__).resolve().parents[1] / "addon" / "FreeCADMCP"
if str(ADDON_DIR) not in sys.path:
    sys.path.insert(0, str(ADDON_DIR))

from mcp_server.agent_sessions import AgentSessionStore, SavedAgentSession, SavedFolder
from mcp_server.settings import SettingsError


def write_profile(store, body):
    store.path.write_text(body, encoding="utf-8")
    store.path.chmod(0o600)


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", "invalid"),
        ("label", "   "),
        ("token", "invalid"),
        ("workingFolder", "not approved"),
        ("folders", [{"path": "relative", "device": 1, "inode": 2}]),
        ("folders", [{"path": "/project", "device": True, "inode": 2}]),
        ("folders", [{"path": "/project", "device": 1, "inode": -2}]),
    ],
)
def test_saved_session_store_rejects_invalid_records(tmp_path, field, value):
    store = AgentSessionStore(tmp_path / "settings.json")
    record = {
        "id": "1" * 32,
        "label": "Designer",
        "token": "A" * 43,
        "workingFolder": None,
        "folders": [],
    }
    write_profile(store, json.dumps({"version": 1, "sessions": [record | {field: value}]}))
    with pytest.raises(SettingsError, match="Invalid saved agent sessions"):
        store.load()


@pytest.mark.parametrize("field", ["id", "label", "token"])
def test_saved_session_store_rejects_duplicate_identities(tmp_path, field):
    store = AgentSessionStore(tmp_path / "settings.json")
    first = {
        "id": "1" * 32,
        "label": "Designer",
        "token": "A" * 43,
        "workingFolder": None,
        "folders": [],
    }
    second = first | {"id": "2" * 32, "label": "Reviewer", "token": "B" * 43}
    second[field] = first[field].lower() if field == "label" else first[field]
    write_profile(store, json.dumps({"version": 1, "sessions": [first, second]}))
    with pytest.raises(SettingsError, match="Invalid saved agent sessions"):
        store.load()


@pytest.mark.parametrize("body", ["{", '{"version": 2, "sessions": []}'])
def test_invalid_saved_session_profile_cannot_load(tmp_path, body):
    store = AgentSessionStore(tmp_path / "settings.json")
    write_profile(store, body)
    with pytest.raises(SettingsError, match="Invalid saved agent sessions"):
        store.load()


@pytest.mark.skipif(os.name != "posix", reason="POSIX profile mode bits")
def test_saved_session_profile_is_private_and_mode_changes_invalidate_it(tmp_path):
    store = AgentSessionStore(tmp_path / "settings.json")
    folder = SavedFolder.current(str(tmp_path.resolve()))
    record = SavedAgentSession("1" * 32, "Designer", "A" * 43, folder.path, (folder,))
    store.save([record])
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert store.load() == [record]
    store.path.chmod(0o640)
    assert not store.is_current()
    with pytest.raises(SettingsError, match="must be private"):
        store.load()


def test_saved_session_store_accepts_metadata_changes_with_unchanged_contents(tmp_path):
    store = AgentSessionStore(tmp_path / "settings.json")
    record = SavedAgentSession("1" * 32, "Designer", "A" * 43, None, ())
    store.save([record])
    info = store.path.stat()
    os.utime(store.path, ns=(info.st_atime_ns, info.st_mtime_ns - 2_000_000_000))
    assert store.is_current()
    raw = json.loads(store.path.read_text(encoding="utf-8"))
    write_profile(store, json.dumps(raw, sort_keys=True))
    assert store.is_current()
    raw["sessions"][0]["label"] = "Operator changed the profile"
    write_profile(store, json.dumps(raw))
    assert not store.is_current()

"""End-to-end integration: real McpHTTPServer wired to the real Server.dispatch.

FreeCAD and the GUI dispatcher are stubbed at their actual boundary (the
shared ``test_server`` harness); the wire is REAL: a bound
``McpHTTPServer`` on an OS-assigned port driven through ``http.client``.
Covers the plan's acceptance chain — legacy initialize on every revision
with a session header, the initialized notification, the registered tools,
discover_capabilities and a harmless run_script as legacy-shaped final
results — plus the guarantee that modern requests still validate unchanged
and never acquire a legacy session implicitly.
"""

import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

ADDON_DIR = Path(__file__).resolve().parents[1] / "addon" / "FreeCADMCP"
if str(ADDON_DIR) not in sys.path:
    sys.path.insert(0, str(ADDON_DIR))
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import test_server as ts

# ``test_server`` binds the stub tool modules and then releases the stub
# package, so these imports resolve the real modules.
from mcp_server.http_server import McpHTTPServer, _McpRequestHandler
from mcp_server.legacy_protocol import (
    LEGACY_PROTOCOL_VERSIONS,
)
from mcp_server.protocol import (
    META_CLIENT_CAPABILITIES,
    META_CLIENT_INFO,
    META_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSION,
)
from mcp_server.settings import load_settings, save_settings
from mcp_server.tools.fem import _create_working_directory

TOKEN = "integration-token"

PRINCIPAL = "sha256:testprincipal"


@pytest.fixture()
def wired_server():
    """Real HTTP transport + real dispatch, GUI queue drained by a waker."""
    ts.STUB_CALLS.clear()
    ts.PREFLIGHT_RESULTS.clear()
    ts.STUB_HANDLERS.clear()
    waker = ts._reset_dispatcher_for_tests()
    server = ts.make_server()
    server._static_capabilities = {"freecad": {"version": [1, 1, 3]}}
    http = McpHTTPServer(
        server.dispatch,
        token=TOKEN,
        host="127.0.0.1",
        port=0,
        service_hook=server._service_actions,
    )
    http.start()
    try:
        yield server, http, waker
    finally:
        http.stop()


def _post(transport, body: dict, headers: dict) -> http.client.HTTPResponse:
    connection = http.client.HTTPConnection("127.0.0.1", transport.port, timeout=5)
    try:
        payload = json.dumps(body).encode("utf-8")
        base = {
            "Host": f"127.0.0.1:{transport.port}",
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        base.update(headers)
        connection.request("POST", "/mcp", body=payload, headers=base)
        return connection.getresponse()
    except Exception:
        connection.close()
        raise


def _read_json(response) -> tuple[int, dict, dict]:
    body = response.read()
    headers = {name.lower(): value for name, value in response.getheaders()}
    return response.status, json.loads(body), headers


def _read_sse(response) -> list[dict]:
    """Read one chunked SSE response and return its data events."""
    body = response.read().decode("utf-8")
    events = []
    for line in body.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[len("data: ") :]))
    return events


def _initialize(version: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": {"name": "connection-check", "version": "1"},
        },
    }


def _modern(method: str, rpc_id: int, params: dict | None = None) -> tuple[dict, dict]:
    params = dict(params or {})
    params["_meta"] = {
        META_PROTOCOL_VERSION: SUPPORTED_PROTOCOL_VERSION,
        META_CLIENT_INFO: {"name": "modern-client", "version": "1"},
        META_CLIENT_CAPABILITIES: {},
    }
    message = {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params}
    headers = {"MCP-Protocol-Version": SUPPORTED_PROTOCOL_VERSION, "Mcp-Method": method}
    return message, headers


def test_migrated_loopback_token_gates_both_protocol_eras(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"port": 0, "token": TOKEN}), encoding="utf-8")
    server = ts.server_module.Server(settings_path=path)
    server.bind()
    try:
        local_token = load_settings(path)["local_token"]
        http = server._http
        assert http.bound_host == "127.0.0.1"
        assert local_token not in repr(server.status())

        modern = _modern("server/discover", 1)
        legacy = (_initialize(LEGACY_PROTOCOL_VERSIONS[-1]), {})
        for body, headers in (modern, legacy):
            # The saved network credential must not grant access in local mode.
            status, result, received = _read_json(_post(http, body, headers))
            assert status == 401
            assert received["www-authenticate"].startswith("Bearer")
            assert TOKEN not in repr(result)

            status, result, _ = _read_json(
                _post(http, body, {**headers, "Authorization": f"Bearer {local_token}"})
            )
            assert status == 200
            assert local_token not in repr(result)
    finally:
        server.stop()


def test_legacy_initialize_negotiates_every_revision_over_real_http(wired_server):
    _server, http, _waker = wired_server
    for version in LEGACY_PROTOCOL_VERSIONS:
        response = _post(http, _initialize(version), {})
        status, body, headers = _read_json(response)
        assert status == 200
        assert headers.get("mcp-session-id")
        assert body["result"]["protocolVersion"] == version
        assert body["result"]["serverInfo"]["name"] == "freecad-mcp-addon"
        assert body["result"]["capabilities"]["tools"] == {"listChanged": False}


def test_legacy_session_flow_delivers_final_results_over_sse(wired_server):
    _server, http, _waker = wired_server
    response = _post(http, _initialize("2025-11-25"), {})
    _status, _body, headers = _read_json(response)
    session = {"mcp-session-id": headers["mcp-session-id"]}

    # notifications/initialized: accepted, empty 202.
    initialized = _post(
        http,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        session,
    )
    assert initialized.status == 202
    assert initialized.read() == b""

    # tools/list: registered tools, no modern envelope metadata.
    response = _post(
        http,
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        session,
    )
    status, body, _headers = _read_json(response)
    assert status == 200
    result = body["result"]
    assert "resultType" not in result
    assert "ttlMs" not in result

    # discover_capabilities through tools/call: a streamed final result.
    response = _post(
        http,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "discover_capabilities", "arguments": {}},
        },
        session,
    )
    assert response.getheader("Content-Type") == "text/event-stream"
    events = _read_sse(response)
    finals = [event for event in events if "result" in event and event.get("id") == 3]
    assert len(finals) == 1
    assert finals[0]["result"].get("isError") is not True
    assert finals[0]["result"]["structuredContent"]["capabilities"]

    # A harmless run_script: a final result, never a task id.
    response = _post(
        http,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "run_script", "arguments": {}},
        },
        session,
    )
    events = _read_sse(response)
    finals = [event for event in events if event.get("id") == 4]
    assert len(finals) == 1
    assert "taskId" not in json.dumps(finals[0])
    assert finals[0]["result"]["content"][0]["type"] == "text"


def test_legacy_formless_client_is_denied_when_freecad_declines(wired_server, monkeypatch):
    prompts = []

    def confirm(_gui, message, **_kwargs):
        prompts.append(message)
        return False

    monkeypatch.setattr(ts.server_module.gui_approval, "confirm_operation", confirm)
    _server, http, _waker = wired_server
    response = _post(http, _initialize("2025-03-26"), {})
    _status, _body, headers = _read_json(response)
    session = {"mcp-session-id": headers["mcp-session-id"]}
    initialized = _post(
        http,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        session,
    )
    assert initialized.status == 202
    ts.PREFLIGHT_RESULTS["close_document"] = {
        "requires_consent": True,
        "message": "Close document?",
        "tool": "close_document",
    }
    response = _post(
        http,
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "close_document", "arguments": {}},
        },
        session,
    )
    events = _read_sse(response)
    finals = [event for event in events if event.get("id") == 9]
    assert len(finals) == 1
    assert finals[0]["result"]["isError"] is True
    assert "FreeCAD approval declined" in finals[0]["result"]["content"][0]["text"]
    assert prompts == ["Close document?"]
    assert ts.STUB_CALLS == []


def test_modern_requests_validate_unchanged_and_skip_legacy_sessions(
    wired_server,
):
    _server, http, _waker = wired_server
    message, headers = _modern("tools/list", 11)
    response = _post(http, message, headers)
    status, body, response_headers = _read_json(response)
    assert status == 200
    assert body["result"]["resultType"] == "complete"
    # A modern request never acquires a legacy session implicitly.
    assert response_headers.get("mcp-session-id") is None
    assert http.legacy._sessions == {}


def test_modern_metadata_rejections_are_unchanged_over_http(wired_server):
    _server, http, _waker = wired_server
    message = {
        "jsonrpc": "2.0",
        "id": 12,
        "method": "tools/list",
        "params": {
            "_meta": {
                META_PROTOCOL_VERSION: SUPPORTED_PROTOCOL_VERSION,
                META_CLIENT_INFO: {"name": "modern-client", "version": "1"},
                META_CLIENT_CAPABILITIES: {},
            }
        },
    }
    headers = {"MCP-Protocol-Version": SUPPORTED_PROTOCOL_VERSION}
    response = _post(http, message, headers)
    status, body, _response_headers = _read_json(response)
    # Missing the Mcp-Method mirror header: modern header validation.
    assert status == 400
    assert body["error"]["code"] == -32020
    # A session id alongside modern metadata is a hard error, not a
    # downgrade.
    headers = {
        "MCP-Protocol-Version": SUPPORTED_PROTOCOL_VERSION,
        "Mcp-Method": "tools/list",
        "mcp-session-id": "whatever",
    }
    response = _post(http, message, headers)
    status, body, _response_headers = _read_json(response)
    assert status == 400
    assert body["error"]["code"] == -32600


def test_apply_settings_toggles_run_script_over_real_http(wired_server):
    """A saved allow_scripts change reaches the transport immediately."""
    server, http, _waker = wired_server
    server.settings["allow_scripts"] = False

    message, headers = _modern("tools/list", 21)
    status, body, _response_headers = _read_json(_post(http, message, headers))
    assert status == 200
    assert "run_script" not in [tool["name"] for tool in body["result"]["tools"]]

    outcome = server.apply_settings({**server.settings, "allow_scripts": True})
    assert outcome == {"applied": ["allow_scripts"], "restartRequired": []}

    message, headers = _modern("tools/list", 22)
    status, body, _response_headers = _read_json(_post(http, message, headers))
    assert status == 200
    assert "run_script" in [tool["name"] for tool in body["result"]["tools"]]


def test_agent_credentials_scope_resources_across_connections(tmp_path, monkeypatch):
    config = tmp_path / "settings.json"
    config.write_text(
        json.dumps(
            {
                "port": 0,
                "allowed_roots": [str(tmp_path)],
                "allow_scripts": True,
                "require_agent_sessions": True,
            }
        ),
        encoding="utf-8",
    )
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    waker = ts._reset_dispatcher_for_tests()
    transport = server._http

    def request(token, method, params=None, target=None):
        body, headers = _modern(method, 1, params)
        if target is not None:
            headers["Mcp-Name"] = target
        return _read_json(_post(transport, body, {**headers, "Authorization": f"Bearer {token}"}))

    def inventory(token):
        uri = "freecad://documents"
        status, body, _ = request(token, "resources/read", {"uri": uri}, uri)
        assert status == 200
        return json.loads(body["result"]["contents"][0]["text"])

    try:
        alpha = server.create_agent_session("Alpha")
        beta = server.create_agent_session("Beta")
        alpha_token = server.agent_session_token(alpha)
        beta_token = server.agent_session_token(beta)
        assert alpha_token != beta_token
        shared_token = load_settings(config)["local_token"]
        assert request(shared_token, "server/discover")[0] == 401
        status, result, _ = request(server.connection_token(), "server/discover")
        assert status == 200
        assert result["result"]["capabilities"] == {"tools": {"listChanged": False}}
        assert "freecadSnapshot" not in result["result"]
        assert request(alpha, "server/discover")[0] == 401
        for token, identity in ((alpha_token, alpha), (beta_token, beta)):
            state = inventory(token)
            assert state["sessionId"] == identity
            assert state["projectFolders"] == state["documents"] == []
            assert request(token, "server/discover")[1]["result"]["sessionId"] == identity
            assert "run_script" not in {
                tool["name"] for tool in request(token, "tools/list")[1]["result"]["tools"]
            }

        alpha_dir = tmp_path / "alpha"
        beta_dir = tmp_path / "beta"
        alpha_dir.mkdir()
        beta_dir.mkdir()
        server.approve_project_folder(str(alpha_dir), session_id=alpha)
        server.approve_project_folder(str(beta_dir), session_id=beta)
        docs = [ts.FakeDoc("Alpha"), ts.FakeDoc("Beta"), ts.FakeDoc("Desktop")]
        monkeypatch.setitem(ts.FC_STATE, "documents", {doc.Name: doc for doc in docs})
        monkeypatch.setitem(ts.FC_STATE, "active_document", docs[0])
        for doc, session_id in zip(docs[:2], (alpha, beta), strict=True):
            server.track_new_document(doc, project=server._current_project(session_id))

        for token, identity, name, folder in (
            (alpha_token, alpha, "Alpha", alpha_dir),
            (beta_token, beta, "Beta", beta_dir),
        ):
            state = inventory(token)
            assert state["sessionId"] == identity
            assert state["projectFolders"] == [str(folder)]
            assert [doc["name"] for doc in state["documents"]] == [name]
            body, headers = _modern("tools/call", 2, {"name": "inspect_documents"})
            payload = _read_sse(
                _post(
                    transport,
                    body,
                    {
                        **headers,
                        "Authorization": f"Bearer {token}",
                        "Mcp-Name": "inspect_documents",
                    },
                )
            )[-1]["result"]["structuredContent"]
            assert [doc["name"] for doc in payload["documents"]] == [name]
            assert payload["activeDocument"] == ("Alpha" if identity == alpha else None)
            assert payload["sessionId"] == identity

        legacy = _initialize("2025-11-25")
        _, _, headers = _read_json(
            _post(transport, legacy, {"Authorization": f"Bearer {alpha_token}"})
        )
        legacy_session = headers["mcp-session-id"]
        status, _, _ = _read_json(
            _post(
                transport,
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                {"Authorization": f"Bearer {beta_token}", "Mcp-Session-Id": legacy_session},
            )
        )
        assert status == 404

        server.revoke_agent_session(alpha)
        assert legacy_session not in transport.legacy._sessions
        assert request(alpha_token, "server/discover")[0] == 401
        assert inventory(beta_token)["sessionId"] == beta
    finally:
        server.stop()
        waker.join()


def test_only_opted_in_sessions_and_live_grants_survive_restart(tmp_path):
    config = tmp_path / "settings.json"
    config.write_text(
        json.dumps({"port": 0, "allowed_roots": [str(tmp_path)], "require_agent_sessions": True}),
        encoding="utf-8",
    )
    first, second, third = tmp_path / "first", tmp_path / "second", tmp_path / "third"
    first.mkdir()
    second.mkdir()
    third.mkdir()

    def start():
        server = ts.server_module.Server(settings_path=config)
        server.bind()
        return server

    def discover(server, token):
        message, headers = _modern("server/discover", 1)
        headers["Authorization"] = f"Bearer {token}"
        status, body, _ = _read_json(_post(server._http, message, headers))
        return status, body

    server = start()
    try:
        persistent = server.create_agent_session("Project agent")
        temporary = server.create_agent_session("Temporary agent")
        ending = server.create_agent_session("Another agent")
        persistent_token = server.agent_session_token(persistent)
        temporary_token = server.agent_session_token(temporary)
        ending_token = server.agent_session_token(ending)
        server.approve_project_folder(str(first), session_id=persistent)
        server.set_agent_session_persistent(persistent, True)
        server.approve_project_folder(str(second), session_id=persistent)
        server.set_working_folder(str(second), session_id=persistent)
        server.approve_project_folder(str(third), session_id=ending)
        server.set_agent_session_persistent(ending, True)
        assert not server.agent_session_is_persistent(temporary)
    finally:
        server.stop()

    server = start()
    try:
        assert discover(server, temporary_token)[0] == 401
        status, body = discover(server, persistent_token)
        assert status == 200
        assert body["result"]["sessionId"] == persistent
        assert server.agent_session_is_persistent(persistent)
        assert server.project_status(persistent) == {
            "projectRoot": str(second),
            "projectFolders": [str(first), str(second)],
        }
        assert server.project_status(ending) == {
            "projectRoot": str(third),
            "projectFolders": [str(third)],
        }
        stored = {record.session_id: record for record in server._agent_store.load()}
        assert [folder.path for folder in stored[persistent].folders] == [str(first), str(second)]
        assert [folder.path for folder in stored[ending].folders] == [str(third)]
        server.revoke_project_folder(str(second), session_id=persistent)
        server.revoke_agent_session(ending)
        assert discover(server, ending_token)[0] == 401
    finally:
        server.stop()

    server = start()
    try:
        assert server.project_status(persistent) == {
            "projectRoot": None,
            "projectFolders": [str(first)],
        }
        assert discover(server, ending_token)[0] == 401
        server.set_agent_session_persistent(persistent, False)
        assert discover(server, persistent_token)[0] == 200
    finally:
        server.stop()

    server = start()
    try:
        assert server.agent_sessions() == []
        assert discover(server, persistent_token)[0] == 401
    finally:
        server.stop()


@pytest.mark.parametrize("shared_restart", [False, True])
def test_widening_after_stop_reconciles_saved_grants(tmp_path, shared_restart):
    config = tmp_path / "settings.json"
    config.write_text(
        json.dumps({"port": 0, "allowed_roots": [str(tmp_path)], "require_agent_sessions": True}),
        encoding="utf-8",
    )
    settings = load_settings(config)
    excluded = tmp_path / "excluded"
    kept = tmp_path / "kept"
    excluded.mkdir()
    kept.mkdir()
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    try:
        identity = server.create_agent_session("Designer")
        token = server.agent_session_token(identity).encode()
        server.approve_project_folder(str(excluded), session_id=identity)
        server.set_agent_session_persistent(identity, True)
        other = ts.server_module.AgentSessionStore(config)
        (record,) = other.load()
        other.save([ts.server_module.replace(record, label="Changed elsewhere")])

        narrowed = settings | {"allowed_roots": [str(kept)]}
        save_settings(narrowed, config)
        assert server.apply_settings(narrowed)["profileReloadRequired"]
        assert other.path.exists()
        assert other.load()[0].working_folder == str(excluded)
    finally:
        server.stop()

    if shared_restart:
        save_settings(narrowed | {"require_agent_sessions": False}, config)
        shared = ts.server_module.Server(settings_path=config)
        shared.bind()
        try:
            save_settings(settings | {"require_agent_sessions": False}, config)
            assert shared.apply_settings(load_settings(config))["applied"] == ["allowed_roots"]
        finally:
            shared.stop()
    save_settings(settings, config)
    restarted = ts.server_module.Server(settings_path=config)
    restarted.bind()
    try:
        assert restarted._authenticate_agent(token) == f"agent:{identity}"
        assert restarted.project_status(identity) == {"projectRoot": None, "projectFolders": []}
        assert restarted._agent_store.load()[0].folders == ()
    finally:
        restarted.stop()


def test_widening_reports_when_reconciliation_invalidates_live_saved_sessions(
    tmp_path, monkeypatch
):
    config = tmp_path / "settings.json"
    config.write_text(
        json.dumps({"port": 0, "allowed_roots": [str(tmp_path)], "require_agent_sessions": True}),
        encoding="utf-8",
    )
    settings = load_settings(config)
    excluded = tmp_path / "excluded"
    kept = tmp_path / "kept"
    excluded.mkdir()
    kept.mkdir()
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    try:
        identity = server.create_agent_session("Designer")
        token = server.agent_session_token(identity).encode()
        server.approve_project_folder(str(excluded), session_id=identity)
        server.set_agent_session_persistent(identity, True)

        def read_only(*_args, **_kwargs):
            raise ts.server_module.SettingsError("The session file is temporarily read-only.")

        narrower = save_settings(settings | {"allowed_roots": [str(kept)]}, config)
        with monkeypatch.context() as patch:
            patch.setattr(server._agent_store, "save", read_only)
            with pytest.raises(ts.protocol.ToolError):
                server.apply_settings(narrower)
        assert server._authenticate_agent(token) == f"agent:{identity}"

        wider = save_settings(settings, config)
        assert server.apply_settings(wider)["profileReloadRequired"]
        assert server._authenticate_agent(token) is None
        assert server.agent_session_rows() == [(identity, "Designer", True, False)]
    finally:
        server.stop()


@pytest.mark.parametrize("save_unrelated_setting", [False, True])
def test_legacy_symlink_root_migrates_before_persisting_a_grant(tmp_path, save_unrelated_setting):
    config = tmp_path / "settings.json"
    workspace = tmp_path / "workspace"
    folder = workspace / "models"
    folder.mkdir(parents=True)
    link = tmp_path / "legacy-link"
    try:
        link.symlink_to(workspace, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable")
    config.write_text(
        json.dumps({"port": 0, "allowed_roots": [str(link)], "require_agent_sessions": True}),
        encoding="utf-8",
    )
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    try:
        identity = server.create_agent_session("Designer")
        token = server.agent_session_token(identity).encode()
        server.approve_project_folder(str(folder.resolve()), session_id=identity)
        server.set_agent_session_persistent(identity, True)
    finally:
        server.stop()
    stored = json.loads(config.read_text(encoding="utf-8"))
    assert stored["allowed_roots"] == [str(workspace.resolve())]
    assert stored["allowed_roots_resolved"] is True
    if save_unrelated_setting:
        save_settings(stored | {"auto_start": True}, config)

    restored = ts.server_module.Server(settings_path=config)
    restored.bind()
    try:
        assert restored._authenticate_agent(token) == f"agent:{identity}"
        assert restored.project_status(identity) == {
            "projectRoot": str(folder.resolve()),
            "projectFolders": [str(folder.resolve())],
        }
    finally:
        restored.stop()


@pytest.mark.parametrize("after_stop", ["widen", "restart", "unrelated_save"])
def test_saved_resolved_root_survives_symlink_retargeting(tmp_path, after_stop):
    config = tmp_path / "settings.json"
    config.write_text(
        json.dumps({"port": 0, "allowed_roots": [str(tmp_path)], "require_agent_sessions": True}),
        encoding="utf-8",
    )
    settings = load_settings(config)
    excluded = tmp_path / "excluded"
    kept = tmp_path / "kept"
    child = kept / "child"
    link = tmp_path / "link"
    excluded.mkdir()
    child.mkdir(parents=True)
    try:
        link.symlink_to(child, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable")
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    try:
        identity = server.create_agent_session("Designer")
        server.approve_project_folder(str(excluded), session_id=identity)
        server.set_agent_session_persistent(identity, True)
        other = ts.server_module.AgentSessionStore(config)
        (record,) = other.load()
        other.save([ts.server_module.replace(record, label="Changed elsewhere")])

        narrowed = save_settings(settings | {"allowed_roots": [str(link / "..")]}, config)
        assert narrowed["allowed_roots"] == [str(kept.resolve())]
        assert server.apply_settings(narrowed)["profileReloadRequired"]
    finally:
        server.stop()

    # Retarget both the input alias and the previously resolved directory.
    link.unlink()
    link.symlink_to(tmp_path, target_is_directory=True)
    kept.rename(tmp_path / "previous")
    kept.symlink_to(tmp_path, target_is_directory=True)
    if after_stop == "widen":
        save_settings(settings, config)
    elif after_stop == "unrelated_save":
        saved = save_settings(load_settings(config) | {"auto_start": True}, config)
        assert saved["allowed_roots"] == narrowed["allowed_roots"]
    restored = ts.server_module.Server(settings_path=config)
    restored.bind()
    try:
        assert restored.project_status(identity) == {"projectRoot": None, "projectFolders": []}
        assert restored._agent_store.load()[0].folders == ()
    finally:
        restored.stop()


def test_moved_recorded_root_requires_an_explicit_new_boundary(tmp_path):
    config = tmp_path / "settings.json"
    root = tmp_path / "projects"
    disk = tmp_path / "disk"
    root.mkdir()
    disk.mkdir()
    config.write_text(
        json.dumps({"port": 0, "allowed_roots": [str(root)], "require_agent_sessions": True}),
        encoding="utf-8",
    )
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    try:
        identity = server.create_agent_session("Designer")
        moved = root.rename(disk / root.name)
        try:
            root.symlink_to(moved, target_is_directory=True)
        except OSError:
            pytest.skip("Directory symlinks are unavailable")
        folder = moved / "part"
        folder.mkdir()
        with pytest.raises(ts.protocol.ToolError, match="outside its saved location") as exc:
            server.approve_project_folder(str(folder), session_id=identity)
        assert exc.value.details["reason"] == "allowed_root_redirected"
        current = load_settings(config)
        saved = save_settings(current | {"allowed_roots": [str(moved)]}, config)
        server.apply_settings(saved)
        server.approve_project_folder(str(folder), session_id=identity)
        server.set_agent_session_persistent(identity, True)
    finally:
        server.stop()

    restored = ts.server_module.Server(settings_path=config)
    restored.bind()
    try:
        assert restored.project_status(identity) == {
            "projectRoot": str(folder),
            "projectFolders": [str(folder)],
        }
    finally:
        restored.stop()


@pytest.mark.parametrize("fallback", [False, True])
def test_shared_fem_scratch_respects_recorded_root_boundaries(tmp_path, fallback):
    tmp_path = tmp_path.resolve()
    original = tmp_path / "original"
    original.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    roots = [str(original), str(other)] if fallback else [str(original)]
    server = ts.server_module.Server(
        settings={"allowed_roots": roots, "allowed_roots_resolved": True}
    )
    ctx = ts.server_module._ProjectContext(server, server._project)
    moved = original.rename(tmp_path / "moved")
    try:
        original.symlink_to(moved, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable")

    target = moved / "part.FCStd"
    with pytest.raises(ts.protocol.ToolError) as exc:
        ctx.canonical_path(str(original / target.name))
    assert exc.value.details == {
        "reason": "allowed_root_redirected",
        "nextAction": "update_allowed_roots",
        "path": str(target),
    }
    with pytest.raises(ts.protocol.ToolError, match="outside the allowed roots") as exc:
        ctx.canonical_path(str(tmp_path / "unrelated.FCStd"))
    assert exc.value.details == {"path": str(tmp_path / "unrelated.FCStd")}

    if fallback:
        scratch = _create_working_directory(ctx, ctx.require_working_folder())
        assert Path(scratch).parent == other
        ctx.check_fem_working_directory(scratch)
    else:
        with pytest.raises(ts.protocol.ToolError) as exc:
            _create_working_directory(ctx, ctx.require_working_folder())
        assert exc.value.code == ts.protocol.PATH_NOT_ALLOWED
        assert exc.value.details["reason"] == "allowed_root_redirected"
    assert not list(moved.iterdir())


def test_replaced_saved_directory_requires_a_fresh_grant(tmp_path):
    config = tmp_path / "settings.json"
    config.write_text(
        json.dumps({"port": 0, "allowed_roots": [str(tmp_path)], "require_agent_sessions": True}),
        encoding="utf-8",
    )
    folder = tmp_path / "project"
    folder.mkdir()
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    try:
        session = server.create_agent_session("Designer")
        server.approve_project_folder(str(folder), session_id=session)
        server.set_agent_session_persistent(session, True)
    finally:
        server.stop()

    moved = folder.rename(tmp_path / "original")
    folder.mkdir()
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    try:
        assert server.agent_session_is_persistent(session)
        assert server.project_status(session) == {"projectRoot": None, "projectFolders": []}
        assert server._agent_store.load()[0].folders == ()
    finally:
        server.stop()

    folder.rmdir()
    moved.rename(folder)
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    try:
        assert server.project_status(session)["projectFolders"] == []
        server.approve_project_folder(str(folder), session_id=session)
        assert server.project_status(session)["projectFolders"] == [str(folder)]
    finally:
        server.stop()


def test_legacy_initialize_rechecks_saved_profile_after_reading_the_request(tmp_path, monkeypatch):
    config = tmp_path / "settings.json"
    config.write_text(json.dumps({"port": 0, "require_agent_sessions": True}), encoding="utf-8")
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    try:
        identity = server.create_agent_session("Persistent client")
        server.set_agent_session_persistent(identity, True)
        token = server.agent_session_token(identity)
        other = ts.server_module.AgentSessionStore(config)
        other.load()
        authenticate = _McpRequestHandler._authenticated_principal
        calls = []

        def revision_changes_after_initial_auth(handler):
            principal = authenticate(handler)
            calls.append(principal)
            if len(calls) == 1:
                other.save([])
            return principal

        monkeypatch.setattr(
            _McpRequestHandler,
            "_authenticated_principal",
            revision_changes_after_initial_auth,
        )
        request = _initialize(LEGACY_PROTOCOL_VERSIONS[-1])
        status, _, _ = _read_json(
            _post(server._http, request, {"Authorization": f"Bearer {token}"})
        )
        assert status == 401
        assert calls == [f"agent:{identity}", None]
        assert server._http.legacy._sessions == {}
    finally:
        server.stop()


@pytest.mark.parametrize("remote", [False, True])
def test_enrollment_credential_stays_distinct_after_switching_to_shared_mode(tmp_path, remote):
    config = tmp_path / "settings.json"
    config.write_text(
        json.dumps(
            {
                "port": 0,
                "remote_enabled": remote,
                "allowed_ips": "127.0.0.1",
                "require_agent_sessions": False,
            }
        ),
        encoding="utf-8",
    )
    old_shared = load_settings(config)
    assert "session_request_seed" not in old_shared
    save_settings(old_shared | {"require_agent_sessions": True}, config)
    original = ts.server_module.Server(settings_path=config)
    original.bind()
    shared_token = original.settings["token" if remote else "local_token"]
    request_token = original.connection_token()

    def list_tools(server, credential):
        body, headers = _modern("tools/list", 1)
        headers["Authorization"] = f"Bearer {credential}"
        return _read_json(_post(server._http, body, headers))

    try:
        assert original.settings["session_request_seed"] != old_shared["local_token"]
        assert request_token != original.settings["session_request_seed"]
        assert request_token != shared_token
        status, result, _ = list_tools(original, request_token)
        assert status == 200
        assert [tool["name"] for tool in result["result"]["tools"]] == ["request_agent_session"]
        assert list_tools(original, shared_token)[0] == 401
    finally:
        original.stop()

    save_settings(load_settings(config) | {"require_agent_sessions": False}, config)
    shared = ts.server_module.Server(settings_path=config)
    shared.bind()
    try:
        assert shared.connection_token() == shared_token
        assert list_tools(shared, request_token)[0] == 401
        status, result, _ = list_tools(shared, shared_token)
        assert status == 200
        assert "inspect_documents" in {tool["name"] for tool in result["result"]["tools"]}
    finally:
        shared.stop()


def test_profile_token_can_request_only_a_locally_approved_temporary_session(tmp_path, monkeypatch):
    config = tmp_path / "settings.json"
    config.write_text(json.dumps({"port": 0, "require_agent_sessions": True}), encoding="utf-8")
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    waker = ts._reset_dispatcher_for_tests()
    profile_token = server.connection_token()
    tool_name = "request_agent_session"
    prompts = []
    approved = False

    def confirm(_gui, label, reason, *, directory, **_kwargs):
        prompts.append((label, reason, directory))
        return approved, False

    monkeypatch.setattr(ts.server_module.gui_approval, "confirm_agent_session", confirm)

    def post(method, params=None, *, name=None, credential=profile_token):
        body, headers = _modern(method, 7, params)
        if name is not None:
            headers["Mcp-Name"] = name
        headers["Authorization"] = f"Bearer {credential}"
        return _post(server._http, body, headers)

    def call(arguments, *, credential=profile_token):
        return post(
            "tools/call",
            {"name": tool_name, "arguments": arguments},
            name=tool_name,
            credential=credential,
        )

    try:
        _, discovery, _ = _read_json(post("server/discover"))
        assert discovery["result"]["capabilities"] == {"tools": {"listChanged": False}}
        assert "freecadSnapshot" not in discovery["result"]
        assert _read_json(post("server/discover", {"refresh": True}))[0] == 404
        _, listed, _ = _read_json(post("tools/list"))
        assert [tool["name"] for tool in listed["result"]["tools"]] == [tool_name]
        for method, params, name in (
            ("resources/list", {}, None),
            ("resources/read", {"uri": "freecad://documents"}, "freecad://documents"),
            ("subscriptions/listen", {}, None),
            ("tools/call", {"name": "inspect_documents"}, "inspect_documents"),
            ("tools/call", {"name": "request_project_folder"}, "request_project_folder"),
        ):
            assert _read_json(post(method, params, name=name))[0] == 404

        args = {"label": "Conception de pièce · 設計", "reason": "Collaborate on the plate"}
        assert _read_json(call({**args, "persistent": True}))[0] == 400
        invalid = _read_sse(call({**args, "label": "Plate\u202edesign"}))[-1]["result"]
        assert invalid["structuredContent"]["error"]["code"] == "VALIDATION_FAILED"
        assert prompts == []
        declined = _read_sse(call(args))[-1]["result"]
        assert declined["structuredContent"]["error"]["code"] == "CONSENT_DENIED"
        assert server.agent_sessions() == []

        approved = True
        response = call(args)
        assert "no-store" in response.getheader("Cache-Control")
        result = _read_sse(response)[-1]["result"]
        session = result["structuredContent"]
        token = result["_meta"]["org.freecad-mcp/sessionToken"]
        assert token != profile_token
        assert token not in repr(result["content"]) and token not in repr(session)
        assert session["sessionLabel"] == args["label"]
        assert session["persistent"] is False
        assert not server.agent_session_is_persistent(session["sessionId"])
        assert server.project_status(session["sessionId"])["projectFolders"] == []
        assert prompts == [
            (args["label"], "Collaborate on the plate", None),
            (args["label"], "Collaborate on the plate", None),
        ]
        monkeypatch.setattr(ts.server_module, "MAX_AGENT_SESSIONS", 1)
        retry = _read_sse(call(args))[-1]["result"]
        assert retry["structuredContent"]["error"]["details"] == {
            "reason": "session_exists",
            "nextAction": "manage_agent_sessions",
        }
        assert "org.freecad-mcp/sessionToken" not in retry["_meta"]
        full = _read_sse(call({**args, "label": "Another session"}))[-1]["result"]
        assert full["structuredContent"]["error"]["code"] == "SERVER_BUSY"
        with pytest.raises(ts.protocol.ToolError, match="Use a distinct name"):
            server.create_agent_session(args["label"])
        assert len(prompts) == 2

        _, listed, _ = _read_json(post("tools/list", credential=token))
        assert "inspect_documents" in {tool["name"] for tool in listed["result"]["tools"]}
        assert tool_name not in {tool["name"] for tool in listed["result"]["tools"]}
        assert _read_json(call(args, credential=token))[0] == 404
        inventory = _read_sse(
            post(
                "tools/call",
                {"name": "inspect_documents"},
                name="inspect_documents",
                credential=token,
            )
        )[-1]["result"]["structuredContent"]
        assert inventory["sessionId"] == session["sessionId"]
        assert inventory["projectFolders"] == inventory["documents"] == []
    finally:
        server.stop()
        waker.join()


def test_only_one_session_request_can_wait_for_local_approval(tmp_path, monkeypatch):
    config = tmp_path / "settings.json"
    config.write_text(json.dumps({"port": 0, "require_agent_sessions": True}), encoding="utf-8")
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    waker = ts._reset_dispatcher_for_tests()
    pending, release = threading.Event(), threading.Event()

    def confirm(*_args, **_kwargs):
        pending.set()
        assert release.wait(5)
        return False, False

    monkeypatch.setattr(ts.server_module.gui_approval, "confirm_agent_session", confirm)

    def enroll(label):
        body, headers = _modern(
            "tools/call",
            1,
            {
                "name": "request_agent_session",
                "arguments": {"label": label, "reason": "Working on a model"},
            },
        )
        headers["Authorization"] = f"Bearer {server.connection_token()}"
        headers["Mcp-Name"] = "request_agent_session"
        return _post(server._http, body, headers)

    try:
        first = enroll("First")
        assert pending.wait(3)
        _, second, _ = _read_json(enroll("Second"))
        assert second["result"]["structuredContent"]["error"]["details"] == {
            "reason": "session_request_pending"
        }
        assert server.pending_operation_count() == 1
        release.set()
        first_result = _read_sse(first)[-1]["result"]
        assert first_result["structuredContent"]["error"]["details"] == {"reason": "declined"}
    finally:
        release.set()
        server.stop()
        waker.join()


@pytest.mark.parametrize("cutoff", ["deadline", "shutdown"])
def test_session_grant_publication_checks_the_enrollment_lifetime(cutoff):
    now = 100.0
    server = ts.server_module.Server(settings={"require_agent_sessions": True}, clock=lambda: now)
    server._state = "running"
    op = server._register_operation(
        "request_agent_session",
        kind="blocking",
        task_id=None,
        principal=ts.protocol.SESSION_REQUEST_PRINCIPAL,
        deadline_s=30.0,
        project=server._session_request_scope,
    )
    if cutoff == "deadline":
        now = op.deadline_mono
    else:
        server._state = "draining"

    with pytest.raises(ts.protocol.ToolError) as refusal:
        server.create_agent_session("Late approval", approved_operation=op)
    if cutoff == "deadline":
        assert refusal.value.code == "CONSENT_DENIED"
        assert refusal.value.details == {"reason": "timeout"}
    else:
        assert refusal.value.code == "SERVER_BUSY"
    assert server.agent_sessions() == []


@pytest.mark.parametrize("revision", ["2025-03-26", "2025-11-25"])
def test_legacy_enrollment_metadata_and_credential_scope(tmp_path, monkeypatch, revision):
    config = tmp_path / "settings.json"
    config.write_text(json.dumps({"port": 0, "require_agent_sessions": True}), encoding="utf-8")
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    waker = ts._reset_dispatcher_for_tests()
    profile_token = server.connection_token()
    monkeypatch.setattr(
        ts.server_module.gui_approval, "confirm_agent_session", lambda *_a, **_kw: (True, False)
    )

    def initialize(token):
        auth = {"Authorization": f"Bearer {token}"}
        status, body, headers = _read_json(_post(server._http, _initialize(revision), auth))
        assert status == 200
        assert ("resources" in body["result"]["capabilities"]) == (token != profile_token)
        session_headers = {**auth, "Mcp-Session-Id": headers["mcp-session-id"]}
        initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        response = _post(server._http, initialized, session_headers)
        assert response.status == 202
        response.read()
        return session_headers

    try:
        request_headers = initialize(profile_token)
        list_call = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        _, listing, _ = _read_json(_post(server._http, list_call, request_headers))
        assert [tool["name"] for tool in listing["result"]["tools"]] == ["request_agent_session"]
        request_call = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "request_agent_session",
                "arguments": {"label": "Legacy modeler", "reason": "Edit a model"},
            },
        }
        response = _post(server._http, request_call, request_headers)
        assert "no-store" in response.getheader("Cache-Control")
        result = _read_sse(response)[-1]["result"]
        token = result["_meta"]["org.freecad-mcp/sessionToken"]
        assert token not in repr(result["content"])
        reused = {**request_headers, "Authorization": f"Bearer {token}"}
        assert _read_json(_post(server._http, list_call, reused))[0] == 404

        model_headers = initialize(token)
        _, listing, _ = _read_json(_post(server._http, list_call, model_headers))
        tool_names = {tool["name"] for tool in listing["result"]["tools"]}
        assert "inspect_documents" in tool_names and "request_agent_session" not in tool_names
    finally:
        server.stop()
        waker.join()


@pytest.mark.parametrize(
    "decision",
    [
        "approve",
        "decline",
        "replaced",
        "overlapping",
        "redirected",
        "redirected_after",
        "unavailable",
        "cancelled",
        "new_grant",
        "removed_grant",
        "roots_changed",
    ],
)
def test_agent_enrollment_and_initial_project_grant_are_atomic(tmp_path, monkeypatch, decision):
    config = tmp_path / "settings.json"
    workspace = tmp_path / "workspace"
    config.write_text(
        json.dumps({"port": 0, "allowed_roots": [str(workspace)], "require_agent_sessions": True}),
        encoding="utf-8",
    )
    project = workspace / "project"
    project.mkdir(parents=True)
    if decision == "unavailable":
        project.rmdir()
    outside = tmp_path / "other"
    if decision in {"redirected", "redirected_after"}:
        outside.mkdir()
        redirect = workspace / "redirect"
        try:
            redirect.symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("Directory symlinks are unavailable")
        if decision == "redirected":
            project.rmdir()
            redirect.rename(project)
    server = ts.server_module.Server(settings_path=config)
    server.bind()
    waker = ts._reset_dispatcher_for_tests()
    profile_token = server.connection_token()
    prompts = []
    if decision in {"overlapping", "new_grant", "removed_grant"}:
        existing = server.create_agent_session("Current owner")
        if decision == "overlapping":
            server.approve_project_folder(str(project), session_id=existing)
        elif decision == "removed_grant":
            other_project = workspace / "other-project"
            other_project.mkdir()
            server.approve_project_folder(str(other_project), session_id=existing)
    before = server.agent_sessions()
    if decision in {"new_grant", "removed_grant", "roots_changed"}:
        check_available = server.check_project_folder_available

        def change_after_check(directory, session_id):
            checked = check_available(directory, session_id)
            if session_id is None and prompts:
                if decision == "new_grant":
                    server.approve_project_folder(str(project), session_id=existing)
                elif decision == "removed_grant":
                    server.revoke_project_folder(session_id=existing)
                else:
                    server.apply_settings(server.settings | {"allowed_roots": []})
            return checked

        monkeypatch.setattr(server, "check_project_folder_available", change_after_check)

    def confirm(_gui, label, reason, *, directory, show_warning, cancel_event, **_kwargs):
        prompts.append((label, reason, directory, show_warning))
        if decision == "replaced":
            project.rename(workspace / "original-project")
            project.mkdir()
        if decision == "redirected_after":
            project.rmdir()
            redirect.rename(project)
        if decision == "cancelled":
            cancel_event.set()
        return decision != "decline", False

    monkeypatch.setattr(ts.server_module.gui_approval, "confirm_agent_session", confirm)
    monkeypatch.setattr(
        ts.server_module, "load_settings", lambda: {"show_project_trust_warning": True}
    )

    def call(tool, arguments, token):
        body, headers = _modern("tools/call", 1, {"name": tool, "arguments": arguments})
        headers["Mcp-Name"] = tool
        headers["Authorization"] = f"Bearer {token}"
        return _read_sse(_post(server._http, body, headers))[-1]["result"]

    try:
        result = call(
            "request_agent_session",
            {"label": "Plate modeler", "reason": "Edit the plate", "path": str(project)},
            profile_token,
        )
        if decision == "unavailable":
            error = result["structuredContent"]["error"]
            assert error["code"] == "VALIDATION_FAILED"
            assert error["details"] == {
                "reason": "enrollment_folder_unavailable",
                "nextAction": "check_project_folder",
            }
            assert str(project) not in repr(error)
            assert not prompts and not server.agent_sessions()
            assert "org.freecad-mcp/sessionToken" not in result["_meta"]
            return
        if decision == "redirected":
            error = result["structuredContent"]["error"]
            assert error["code"] == "PATH_NOT_ALLOWED"
            assert error["details"] == {
                "reason": "project_folder_outside_allowed_roots",
                "nextAction": "select_allowed_project_folder",
            }
            assert str(outside) not in repr(result)
            assert not prompts and not server.agent_sessions()
            return
        if decision not in {"approve", "removed_grant"}:
            error = result["structuredContent"]["error"]
            assert error["code"] == "CONSENT_DENIED"
            assert (
                error["details"]["reason"]
                == {
                    "decline": "declined",
                    "replaced": "folder_target_changed",
                    "redirected_after": "folder_target_changed",
                    "overlapping": "project_overlap",
                    "cancelled": "cancelled",
                    "new_grant": "project_changed",
                    "roots_changed": "allowed_roots_changed",
                }[decision]
            )
            assert server.agent_sessions() == before
            if decision == "redirected_after":
                assert str(outside) not in repr(result)
            assert "org.freecad-mcp/sessionToken" not in result["_meta"]
            if decision == "overlapping":
                assert not prompts
            return

        session = result["structuredContent"]
        token = result["_meta"]["org.freecad-mcp/sessionToken"]
        assert session["persistent"] is False
        assert session["projectRoot"] == str(project)
        assert session["projectFolders"] == [str(project)]
        inventory = call("inspect_documents", {}, token)["structuredContent"]
        assert inventory["sessionId"] == session["sessionId"]
        assert inventory["projectRoot"] == str(project)
        assert inventory["projectFolders"] == [str(project)]
        assert prompts == [("Plate modeler", "Edit the plate", str(project), True)]
    finally:
        server.stop()
        waker.join()

# Repository Guidelines

## Project Overview

FreeCAD add-on that embeds a Model Context Protocol (MCP) server inside FreeCAD's GUI. MCP clients drive FreeCAD over streamable HTTP (JSON-RPC + SSE) at `POST http://127.0.0.1:9876/mcp`, protocol version `2026-07-28`; a legacy adapter (`legacy_protocol.py`) also accepts Streamable HTTP revisions `2025-03-26` (batches), `2025-06-18`, and `2025-11-25`. Both modes require bearer authentication on every request. Local-only mode (default) binds loopback and uses a per-profile credential. With `remote_enabled`, the server binds `0.0.0.0` and uses a separate network credential. An empty `allowed_ips` allows any peer with that credential. The add-on runs inside FreeCAD's bundled Python (3.11+). Startup allows FreeCAD 1.1.3 and later 1.1.x releases, plus stable 26.3.x releases. MIT licensed.

The server builds its tool surface from the registered definitions. `run_script` appears in `tools/list` only when `allow_scripts` is enabled. A disabled call answers `METHOD_NOT_FOUND` before schema validation or dispatch. Each enabled call requires local approval of its exact source and session.

The repository also ships an installable agent skill (`skills/freecad-mcp/`) that teaches the tool contract, and a native-contract probe (`examples/native_contract_probe.py`) that records live FreeCAD behavior.

## Architecture & Data Flow

**Startup (GUI only):** `addon/FreeCADMCP/InitGui.py` (`Init.py` is deliberately empty — console mode gets nothing) puts the add-on on `sys.path` and registers the "MCP Addon" workbench from `mcp_server/workbench.py` (toolbar "FreeCAD MCP": `Toggle_MCP_Server`; menu adds `Manage_Project_Folders`, `End_Project_Access`, `Manage_Agent_Sessions`, `Connection_Details`, and `MCP_Settings` from `mcp_server/commands.py`). Auto-start is deferred via `QtCore.QTimer.singleShot(0, ...)` and starts the server only when the `auto_start` setting is true; failures become a console warning plus a status-bar message. `server.start_server()`: FreeCAD version guard → `load_settings()` (fail closed; bootstrap or migrate the loopback token before binding; provision a missing network token when `remote_enabled` is true) → capture a capabilities snapshot on the GUI thread → `gui_dispatch.initialize()` → construct `McpHTTPServer` (missing bearer token raises in either mode) → `http.start()` → document observer → running. Any failure unwinds everything. `server.py` holds a module-level `_server` singleton; restart is refused while operations or GUI work are still pending; `stop_server` is nonblocking.

**Request path (end to end):**

1. `http_server.py` — ThreadingHTTPServer, never imports FreeCAD. Order: header-structure checks (duplicate single-value headers, any `Transfer-Encoding` → `-32600`) → digits-only `Content-Length`, body cap 8 MiB (413) → peer gate → Host and Origin checks (local mode only) → constant-time bearer compare (401 + `WWW-Authenticate`). POST requires `Content-Type: application/json` and an `Accept` with q>0 for both `application/json` and `text/event-stream`. JSON parsing rejects NaN/Infinity. Era selection: a message carrying the `_meta` protocol marker, or a bare JSON array with no session id, takes the modern path; everything else routes through `legacy_protocol.LegacyProtocol`.

2. `protocol.py` `validate_request` — precedence envelope (`-32600`) → metadata (`-32602`) → routing-header mirroring (`-32020`: `MCP-Protocol-Version` must equal the meta value, `Mcp-Method` must equal the method, `Mcp-Name`/`Mcp-Param-*` must match the body, base64 sentinels decoded strictly) → version check last (`-32022` unless `2026-07-28`). Valid notifications return 202 and are never dispatched.
3. `server.py` `Server.dispatch` — routes 9 methods (`server/discover`, `tools/list`, `tools/call`, `tasks/get`, `tasks/update`, `tasks/cancel`, `subscriptions/listen`, `resources/list`, `resources/read`). `tools/call` validates arguments, honors a pre-set cancel event, runs consent preflight on the GUI thread, and handles client elicitation if supported. It then takes the task or blocking path. Both paths enforce any required FreeCAD approval before entering the handler. Results are validated against `outputSchema` before image conversion. Violations are `-32603`. `resources/list` exposes `freecad://documents`, and `resources/read` returns the live document inventory. `subscriptions/listen` streams acknowledged, task, and resource-update notifications through bounded queues.
4. The handler runs **on the FreeCAD GUI thread** through `gui_dispatch.py` (a `queue.Queue` woken by a Qt signal, 500 ms heartbeat fallback; ticks skip while the mouse is held or a modal is open). Application failures are complete results with `isError: true` and structured `{code, message, details}` — never JSON-RPC errors. Only protocol-level violations become JSON-RPC errors.
5. Task-eligible tools (`run_script`, `run_fem`, `export`, `measure`) may detach under the `io.modelcontextprotocol/tasks` extension (`tasks.py`): the call returns a task id immediately; clients poll `tasks/get` and request `tasks/cancel`.

**Hard rules an editor must preserve:**

- HTTP worker threads never touch FreeCAD. All FreeCAD work goes through `gui_dispatch`.
- Cancellation is cooperative (`threading.Event`). A running CalculiX solve is never killed; a timed-out GUI operation poisons dispatch health (later GUI ops are rejected until healthy — inspect via `discover_capabilities`). Never report a stuck operation as stopped.
- Two security modes only: local (loopback bind, loopback peers, Host/Origin checks, `local_token`) and remote (`remote_enabled`: bind `0.0.0.0`, network `token`, `allowed_ips` empty = open). Require a bearer token on every request. In shared access, use the active mode's profile credential from **Connection Details…**. With `require_agent_sessions`, regular MCP operations require credentials for a live named session. **Connection Details…** shows a distinct request credential for session enrollment and its discovery and transport setup. Shared access accepts only the shared credential. Never add TLS or CORS handling. Keep credential values out of logs, status snapshots and MCP responses, except for the newly issued token in the approved session request result.
- Enrollment has one pending operation at a time. The request principal can discover enrollment, list its tool and call `request_agent_session`. Its credentials derive from a private seed independent of the shared bearers. Its internal scope is identified by instance so it cannot use shared documents. Approval creates a temporary session and optional folder in one publication. Return the issued credential only in result metadata. Legacy enrollment has four transport slots and one call reservation, separate from ordinary transports and calls.
- `allowed_roots` (defaults to `~`) is path containment for file-touching tools and the FEM working directory. Approved `run_script` calls execute with the user's privileges, outside the restrictions of allowed roots and project grants. An absolute `recovery_directory` is implicitly allowed for ordinary operations outside project mode.
- Mutations go through `object_validation.mutation()`: refuses FEM-locked documents and nesting inside a user transaction, opens/commits/aborts its own transaction, recomputes, validates targets and every recomputed dependent against solid-count baselines, and reports rollback separately (`operationState`: `rolled_back` / `rollback_failed` / `may_have_changed`). `create_objects` applies 1–32 entries in one transaction and returns requested-to-actual name mappings. A dependent closure over 256 objects is refused before any effect.
- When `recovery_enabled` is true, expensive feature creation or editing first writes and verifies an FCStd recovery copy in `recovery_directory` in shared mode, or `.freecad-mcp-recovery` in the named session's admitted working folder before the mutation transaction opens. Recovery failures refuse the mutation and never overwrite an existing checkpoint.
- FEM uses the modern `Fem::SolverCalculiX` pipeline only; legacy `SolverCcxTools`, mixed, or duplicate solvers produce explicit errors; missing CalculiX produces an actionable error, never an auto-install.
- **FreeCAD approval** requires an explicit **Allow Once** decision or a session folder grant approved from the native UI. A grant covers structured file effects inside its canonical root, including overwrites and clean reloads. Discarding unsaved work and executing Python require individual approval. The runner rechecks the target and surviving grants before recording `ctx.approved_target`.
- **Project scope** narrows `allowed_roots` and filters live documents against approved folders. Each request keeps its admitted working folder and can use only grants that survive from admission through execution. The first grant cancels work admitted without project restrictions. A queued call that still has some grants rechecks its target before any effect. Active work receives cooperative cancellation if it depended on a revoked path. Untitled documents belong to the working folder that created them. Revoking the working folder leaves any sibling grants active and requires a new selection before new relative-path calls. A server restart clears shared and temporary session grants and keeps the saved warning preference.
- **Named sessions** bind the authenticating principal to disjoint approved folders, native document ownership, tasks, and subscriptions. Legacy transport sessions extend the principal for consent, while folder and document ownership use the original agent identity. Only approved shared-mode Python can run. Named sessions also reject submitted formulas, external links, and files with multiple hard links. Revocation ends the credential and its streams and asks running work to cancel. The desktop retains open models and their ownership until closed.
- **Persistent named sessions** save opted-in credentials and approved directory identities in the FreeCAD profile. Commit scope and persistence updates before publishing the new live state. A full session revocation ends live access first and reports any failure to remove the saved credential. A stale profile snapshot ends persistent credentials and their work until the server reloads the profile. When locks nest, settings precede project changes, then subscription admission, state, operations and capabilities. The legacy adapter receives an in-memory liveness check. Restore grants only after rechecking directory identity and allowed roots.
- **Agent folder nominations** use `request_project_folder`. The local GUI decision applies to the canonical folder, and the server verifies the scope, deadline, and cancellation state before applying it. A nomination under an existing grant only returns the grant inventory.
- **Client elicitation (MRTR)** sends form-capable clients `InputRequired` with an HMAC-signed single-use `requestState` (300 s TTL, fresh in-memory key per server start). Retries carry `requestState` and `inputResponses`. The signed state binds principal, method, args, target fingerprint, and project revision. If a new grant covers a stale retry, require a fresh call without `requestState` or `inputResponses`. A client acceptance advances the request to FreeCAD approval.
- All output floats are finite. No asyncio anywhere. Locks are fine-grained, per-domain, and never held across a GUI dispatch. Detached task calls use the Tasks extension. The native asynchronous path is `tools/fem.py` (QProcess signals on the GUI thread plus a retained `Future` the server flattens).

## Key Directories

- `addon/FreeCADMCP/` — the shipped add-on. `mcp_server/` holds the core server; `mcp_server/tools/` holds one module per tool domain, including `recovery.py` for verified FCStd checkpoints.
- `tests/` — pytest suite mirroring the source; runs headless with stubs (no FreeCAD install needed).
- `examples/cantilever_fem.py` — manual, stdlib-only MCP client demo (not a test).
- `examples/native_contract_probe.py` — stdlib-only probe client that drives live FreeCAD through the server. Default mode verifies the native contract. `--dev` and `--sweep` use macOS crash recovery for development and constraint-form sweeps.
- `skills/freecad-mcp/` — the agent skill (`SKILL.md` + 16 `references/` files). Install it from `https://github.com/kentfrazier/freecad-embedded-mcp/tree/hardened/skills/freecad-mcp`. The skill ships separately from the add-on.
- `.native-contract/` — generated probe journal and artifacts; gitignored, never commit.
- `.github/workflows/test.yml` — CI gate.
- `assets/` — demo images referenced by README.

## Development Commands

```bash
uv sync                                                  # env (dev group = pytest + ruff)
uv run pytest -q                                         # full suite, headless
uv run pytest tests/test_settings.py -q                  # one file
uv run pytest tests/test_settings.py::test_invalid_port_fails_closed   # one test
uv run pytest -k "consent" -q                            # keyword filter
uv run ruff check .                                      # lint gate
uv run ruff check --fix .                                # apply safe lint fixes
uv run ruff format .                                     # format gate
uv run python -m compileall addon                        # CI syntax gate
uv lock --check                                          # lockfile sync gate
```

Live-server tools (need a supported FreeCAD release with the add-on running):

```bash
FREECAD_MCP_TOKEN=... python3 examples/cantilever_fem.py
FREECAD_MCP_TOKEN=... python3 examples/native_contract_probe.py                    # FreeCAD 1.1.x
FREECAD_MCP_TOKEN=... python3 examples/native_contract_probe.py --record tests/native_contract_26_3.json  # FreeCAD 26.3.x
```

Manual run: symlink `addon/FreeCADMCP` into FreeCAD's `Mod/` directory (per-OS paths in README), start FreeCAD, select the "MCP Addon" workbench, then use the **Start MCP Server** toolbar action. Copy the endpoint from **Connection Details…**. Use the shared-mode token from that dialog or, in separate-session mode, the individual token from **Manage Agent Sessions…**. Configure the client to send `Authorization: Bearer <token>` on every request.

Lint and format rules live in `pyproject.toml` under `[tool.ruff]`. Read that file before you change a rule. The configuration selects defect-focused rule families and ignores `SIM105` deliberately: the mutation gate and transport layers attach per-branch diagnostics, and `contextlib.suppress` would hide the failing native call. Per-file-ignores: `examples/*.py` get `T20`/`SIM115` (print-based demo, long-lived journal handle); `tests/*.py` get `E402`/`RUF012`/`PLW1641` for the `sys.path` import preamble and FreeCAD-shaped stub doubles. Do not add `# noqa` to silence a finding; fix the code, or change the rule in `pyproject.toml` when the rule conflicts with a documented design decision. The only inline `# noqa` cases are host-injected names (`Gui` in `InitGui.py`) and a deliberate availability-probe import (`fem.py` `calculixtools`), each with a reason comment.

Every completion MUST pass both ruff gates. Run `uv run ruff check .` and `uv run ruff format --check .` before you report a task as complete. CI enforces the same commands.

## Code Conventions & Common Patterns

- **Tool module pattern** — every `mcp_server/tools/*.py` ends with:
  ```python
  TOOL_DEFINITIONS = [
      {
          "name": "measure",
          "description": ...,
          "inputSchema": _MEASURE_INPUT,
          "outputSchema": _MEASURE_OUTPUT,
      }
  ]
  HANDLERS = {"measure": _handle_measure}
  check_schema(_MEASURE_INPUT)  # every schema validated at registration
  ```
  `documents`, `export`, and `import_model` also export `preflight(ctx, name, args)` for consent targets. `server._register_tools()` consumes each definition, rejects duplicate names, validates finite input/output schemas, and refuses a missing handler. Handler signature: `def handler(ctx, arguments: dict) -> dict`. `ctx` is an `_OpContext` over the `Server` exposing `require_document`, `require_object`, `App`, `Gui`, `settings`, `signer`, `cancel_event`, `approved_target`, and the project scope helpers `project_root`, `require_working_folder`, `document_in_scope`, `track_new_document`, `isolated_session`, and `claim_opened_document`. Module map: `documents` = new/open/save/close/reload; `objects` = inspect/create/create_objects/edit/edit_objects/delete; `geometry` = validate_geometry/measure/inspect_topology; `sketch` = inspect/edit; plus `parameters`, `features` (create_feature + edit_feature), `export`, `view`, `fem`, `script`, `import_model`; `discover_capabilities`, `inspect_documents`, `request_project_folder`, and `request_agent_session` are built into `server.py`.
- **Schemas** use a finite JSON-Schema subset: `additionalProperties: false`, `$ref` only into local `$defs`, no NaN/infinity (`oneOf`/`allOf`/conditionals/patterns/remote refs are rejected at registration). Schemas are checked at registration and per call; an output-schema violation is an infrastructure error (`-32603`).
- **Errors:** raise `ToolError(code, message, details)` with stable codes (`DOCUMENT_NOT_FOUND`, `OBJECT_NOT_FOUND`, `VALIDATION_FAILED`, `GUI_DISPATCH_FAILED`, `GUI_DISPATCH_STUCK`, `SERVER_BUSY`, `CONSENT_DENIED`, `PATH_NOT_ALLOWED`, `UNSUPPORTED_VIEW`, `SOLVER_FAILED` — all defined in `protocol.py`; `server`/`fem`/`script`/`tasks`/`legacy_protocol` import `SERVER_BUSY` from there). `ProtocolError` maps to a JSON-RPC error (`-32700`/`-32600`/`-32602` → 400, `-32601` → 404, `-32603` → 500, `-32020`/`-32021`/`-32022` → 400) on the modern era; the legacy adapter returns JSON-RPC errors in the body with HTTP 200 (deliberate era difference — legacy clients key on the body). Preserve the domain code of a `ToolError` raised by preflight. `details.nextTool` is a tool name that clients can call; `details.nextAction` is not a tool name. `InputRequired` starts the client elicitation round trip.
- **Consent preflight targets** include every `open_document`, `reload_document`, and `import_model` call, `save_document` when saving over a different existing file, `export` when overwriting a destination, and `close_document` for dirty or unsaved nonempty documents. The legacy `untrusted` argument has no effect on approval.
- **Import discipline (what keeps tests headless):** `protocol`, `http_server`, `legacy_protocol`, `tasks`, `subscriptions`, `project_scope`, `agent_documents`, `agent_paths`, `agent_sessions`, `ip_parse`, `object_validation`, `dispatch_health`, and `input_aliases` must not import FreeCAD or Qt; `settings` imports FreeCAD only lazily inside `default_settings_path`. Module-level FreeCAD/Qt imports live in `workbench`, `commands`, `server`, `gui_dispatch`, `gui_approval`, and `tools/{export, objects, view}`; every other tool module imports FreeCAD/Part/Import lazily inside handlers. Tool modules import siblings lazily to stay registration-order independent (known deviations: `import_model` imports `documents._require_approved` at module level; `features` imports `objects` at module level to build its wire schemas from `objects`' schema constants, so importing feature schemas requires FreeCAD).
- **Concurrency:** no asyncio. Locks are per-domain and never held across a GUI dispatch. Blocking responses are produced by short-lived daemon threads that only wait on the dispatcher. Detached task calls use the Tasks extension; the native asynchronous path is `tools/fem.py` (QProcess signals plus a retained `Future`).
- **Numeric limits** (`server.py` unless noted): default deadline 60 s; export/measure 600 s; `run_script` default 90 s; `run_fem` default 600 s; `timeout_s` clamped 1–3600; preflight 30 s; FreeCAD approval 30 s within the operation deadline; resource read 10 s; 32 concurrent operations shared across blocking + tasks (`SERVER_BUSY` beyond); 32 active subscriptions; 32 named agent sessions and 32 script sessions (a 33rd is refused, never evicted); tasks 32 active / 1024 retained / 1 h TTL / 500 ms poll; HTTP requests and responses 8 MiB, stream events 1 MiB, 64 HTTP connections, and 32 streams; subscription queues 256 events and 4 MiB (overflow closes the stream); legacy adapter 32 ordinary transports plus 4 enrollment transports / 32 inflight / 32 batch members / 3600 s idle timeout.
- **JSON safety:** all output floats are finite. Consent targets use SHA-256 over `canonical_json` (sorted keys, `allow_nan=False`). Signed client elicitation state uses a fresh in-memory HMAC key per server start.
- **Naming:** snake_case modules; `_UPPER_SNAKE` module constants; tests use `make_*` factories, `Fake*`/`Stub*` doubles, and `load_*` module loaders.

## Important Files

- `addon/FreeCADMCP/InitGui.py` — GUI entry point; `Init.py` stays empty.
- `mcp_server/workbench.py` — workbench, toolbar/menu, deferred auto-start. `mcp_server/commands.py` — the lifecycle, project access and connection commands and status mapping.
- `mcp_server/agent_sessions.py` — private storage and validation of opted-in credentials and directory identities.
- `mcp_server/project_scope.py` — FreeCAD-independent folder grant identities, containment, and scope transitions.
- `mcp_server/server.py` — orchestrator: tool registry, dispatch, consent choreography, operation registry, deadlines, script-session cap, recovery checkpoints, resources, subscriptions, and lifecycle.
- `mcp_server/http_server.py` — transport, auth, SSE, era routing. `mcp_server/protocol.py` — wire contract, error codes, schema checks, `ConsentSigner`. `mcp_server/legacy_protocol.py` — legacy-revision Streamable HTTP adapter.
- `mcp_server/gui_dispatch.py` — GUI-thread bridge and dispatch health (`dispatch_health.py`: stuck jobs poison the dispatcher until the callable truly returns). `gui_approval.py` owns the timed, cancellable FreeCAD approval dialog.
- `mcp_server/input_aliases.py` — liberal-input normalization: closed alias tables (`build_table`) and the request walker (`normalize_arguments`) that tool normalizers run at dispatch, before schema validation, consent, and task storage (see `TOOL_DESIGN.md`).
- `mcp_server/object_validation.py` — mutation gate and geometry reports. `mcp_server/tasks.py` — task store. `mcp_server/subscriptions.py` — connection-scoped bounded queues. `mcp_server/settings.py` — atomic, fail-closed settings (`port`, `local_token`, `token`, `session_request_seed`, `auto_start`, `remote_enabled`, `allowed_ips`, `allowed_roots`, `recovery_enabled`, `recovery_directory`, `allow_scripts`, `show_project_trust_warning`, `require_agent_sessions`). `mcp_server/ip_parse.py` — strict `allowed_ips` parsing.
- `mcp_server/tools/` — `documents`, `import_model`, `objects`, `geometry`, `sketch`, `features`, `parameters`, `export`, `view`, `fem`, `script`, and `recovery`.
- `pyproject.toml` — pytest config plus the ruff lint/format rules. `package.xml` — Addon Manager manifest (repo `kentfrazier/freecad-embedded-mcp`, branch `hardened`, FreeCAD range 1.1.3–26.3.99). `README.md` — install, handshake, and tool docs. `FORK.md` — upstream comparison and contribution links. `skills/freecad-mcp/SKILL.md` — agent-skill entry point.

## Runtime/Tooling Preferences

- Package manager: **uv** (lockfile committed; keep `uv lock --check` green).
- Python `>= 3.11`; pinned `3.11` locally (`.python-version`) and in CI.
- **Zero runtime dependencies** — the add-on runs inside FreeCAD's bundled Python. Do not add any. The dev group is pytest and ruff only.
- Distribution uses the fork’s `hardened` branch via git and the FreeCAD Addon Manager (`package.xml`). The fork’s `main` mirrors upstream `main`. The `pyproject.toml` is a virtual package with no build system.

## Testing & QA

- pytest only; `testpaths = ["tests"]`; **no conftest.py**. Self-contained test files (own stubs, own `ADDON_DIR` `sys.path` preamble) are the convention, with two documented exceptions:
  - `tests/_native_contract.py` — non-collected shared loader for `tests/native_contract.json` (its docstring records the deviation).
  - `tests/test_server.py` doubles as the shared harness, imported as `ts` by `test_commands.py`, `test_legacy_protocol.py`, and `test_mcp_integration.py`, because `mcp_server.server` binds one set of stub tool modules at first import; `test_mcp_integration.py` removes the fake tool package from `sys.modules` afterward.
- Tests never import real FreeCAD. Stubbing tiers: pure modules imported directly with `FakeClock`; lazy-import tool modules exercised through `FakeCtx`/`FakeDoc` doubles; FreeCAD/Qt-importing modules loaded via `importlib` under unique names with `sys.modules` stubs (`load_*` context managers); `test_http_server.py` runs a real HTTP server on port 0 through `http.client`/raw sockets; `test_server.py` drives the real `Server.dispatch` over contract-shaped fake tool modules.
- Zero-sleep discipline: use `FakeClock` and `threading.Event` barriers, never `time.sleep`. One sanctioned exception: the shared `wait_until` predicate poll in `test_server.py`, a bounded condition-variable wait for cross-thread completion that has no event surface.
- Native contract: after FreeCAD version or native-behavior changes, run `examples/native_contract_probe.py` against live FreeCAD. Preserve `tests/native_contract.json` for 1.1.x and use `--record tests/native_contract_26_3.json` for 26.3.x. A crash in default mode is terminal evidence (journal and available `.ips` copy under gitignored `.native-contract/`). `tests/test_native_contract.py` validates the required probes, schema, and FreeCAD version for both records headlessly with no skips.
- Real sockets appear only in `test_http_server.py` and `test_mcp_integration.py`, both on OS-assigned port 0. No external binaries are required (the CalculiX path is stubbed to `sys.executable`).
- CI gates to keep green (`.github/workflows/test.yml`, single job, Python 3.11): `uv lock --check`; `uv run ruff check .`; `uv run ruff format --check .`; `uv run python -m compileall addon`; `uv run pytest -q`.

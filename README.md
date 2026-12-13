# FreeCAD Embedded MCP

FreeCAD add-on that embeds a Model Context Protocol server inside FreeCAD. MCP clients connect over bearer-authenticated HTTP. FreeCAD listens on loopback by default and supports opt-in network access.

## About this fork

We forked FreeCAD Embedded MCP to address security concerns around local authentication, file access, and approval of sensitive operations. The goal is to contribute these changes upstream. The `hardened` branch is available for users who want to run the changes while that work is in progress.

[Install the maintained fork](#install-the-add-on) · [Compare with the current upstream release](FORK.md) · [Upstream project](https://github.com/bradsjm/freecad-embedded-mcp)

## Contents

- [Original demos](#original-demos)
- [Install the add-on](#install-the-add-on)
- [Work in approved project folders](#work-in-approved-project-folders)
- [Give agents separate sessions](#give-agents-separate-sessions)
- [Endpoint and security](#endpoint-and-security)
- [Protocol surface](#protocol-surface)
- [Connecting an MCP client](#connecting-an-mcp-client)
- [Agent skill](#agent-skill)
- [Tools](#tools)
- [Development](#development)
- [Rewrite summary](#rewrite-summary)

## Rewrite summary

The original [freecad-mcp](https://github.com/neka-nat/freecad-mcp) used two processes: an MCP proxy installed from PyPI (`uvx freecad-mcp`) that an MCP client such as Claude Desktop launched over stdio, and an XML-RPC server inside FreeCAD that handled tool calls.

The upstream rewrite **embeds the MCP server in FreeCAD's own process**, so clients connect to FreeCAD directly. The GUI-thread architecture and workflow concepts from the original project carry over to this fork.

## Original Demos

### Design a flange

![FreeCAD flange design demo](./assets/freecad_mcp4.gif)

### Design a toy car

![FreeCAD toy car design demo](./assets/make_toycar4.gif)

### Design a part from a 2D drawing

#### Input drawing

![Input 2D drawing](./assets/b9-1.png)

#### Demo

![2D drawing workflow demo](./assets/from_2ddrawing.gif)

## Install the add-on

Install the fork’s `hardened` branch through FreeCAD’s Add-on Manager, or copy the add-on into your user `Mod` directory. The server supports FreeCAD 1.1.3 and later 1.1.x releases, plus stable FreeCAD 26.3.x releases. It runs inside FreeCAD’s bundled Python 3.11 or newer.

If you already run upstream FreeCAD MCP or an older fork installation, stop the MCP server and remove that add-on copy before installing `hardened`. Both versions register the same workbench. If you added the old copy as a custom repository, remove that entry and add the source below. Keep your FreeCAD profile and models.

### Install with the Add-on Manager

1. Open **Edit → Preferences → Addon Manager**.
2. Find **Custom repositories**.
3. Click **Add**.
4. Enter the following values:

   | Field | Value |
   | --- | --- |
   | Repository URL | `https://github.com/kentfrazier/freecad-embedded-mcp` |
   | Branch | `hardened` |

5. Confirm with **OK** and close Preferences.
6. Open **Tools → Addon Manager**.
7. Select the fork’s custom repository in the source filter, search for **FreeCAD MCP**, and click **Install**.
8. Restart FreeCAD. Use the same custom repository for Add-on Manager updates.

The Add-on Manager takes the repository URL and branch as separate fields. [FreeCAD custom repository guide](https://freecad.github.io/Website/dev/academy/guides/reference/)

### Install manually

FreeCAD user add-on directories:

| Platform | Directory |
| --- | --- |
| Windows, FreeCAD 1.1 | `%APPDATA%\FreeCAD\v1-1\Mod\` |
| Windows, older unversioned installations | `%APPDATA%\FreeCAD\Mod\` |
| macOS, FreeCAD 1.1 | `~/Library/Application Support/FreeCAD/v1-1/Mod/` |
| Ubuntu | `~/.FreeCAD/Mod/` |
| Ubuntu snap | `~/snap/freecad/common/Mod/` |
| Debian | `~/.local/share/FreeCAD/Mod` |
| Arch / CachyOS (FreeCAD 1.1 from `extra/freecad`) | `~/.local/share/FreeCAD/v1-1/Mod/` |
| Arch / CachyOS (FreeCAD 26.3 from `extra/freecad`) | `~/.local/share/FreeCAD/v26-3/Mod/` |
| Flatpak | `~/.var/app/org.freecad.FreeCAD/data/FreeCAD/v1-1/Mod/` |

Packaging and preferences can alter these paths. To confirm the directory on your installation, open FreeCAD's Python console and run:

```python
import os
print(os.path.join(FreeCAD.getUserAppDataDir(), "Mod"))
```

The returned path takes precedence over the examples above. A manual copy must place `FreeCADMCP/InitGui.py` directly below that `Mod` directory.

Copy or symlink the add-on directory:

```bash
git clone --branch hardened --single-branch https://github.com/kentfrazier/freecad-embedded-mcp.git
cd freecad-embedded-mcp

# Copy (Linux, FreeCAD 26.3)
mkdir -p ~/.local/share/FreeCAD/v26-3/Mod/
cp -r addon/FreeCADMCP ~/.local/share/FreeCAD/v26-3/Mod/

# Symlink (macOS, FreeCAD 1.1)
mkdir -p ~/Library/Application\ Support/FreeCAD/v1-1/Mod/
ln -s "$(pwd)/addon/FreeCADMCP" ~/Library/Application\ Support/FreeCAD/v1-1/Mod/FreeCADMCP
```

Restart FreeCAD after installing. For manual updates, shut down FreeCAD and pull the latest `hardened` commit. If you installed a copy, replace that copy with the updated `addon/FreeCADMCP` directory before restarting. A symlink uses the updated checkout directly.

The Add-on Manager represents compatibility as a single range, so the server checks the supported release families at startup.

Select **MCP Addon** from the workbench list to see the add-on UI.

![FreeCAD workbench list](./assets/workbench_list.png)

The **FreeCAD MCP** toolbar has one contextual action. Its label, icon, and availability follow the confirmed server state:

| Server state | Action |
| --- | --- |
| Fully stopped | **Start MCP Server** — bind the embedded HTTP server |
| Running | **Stop MCP Server** — stop the server cleanly |
| Starting or stopping or draining | The action is disabled and shows the current transition |

The menu also provides:

- **Manage Project Folders…** — approve, revoke or switch working folders in shared mode.
- **Manage Agent Sessions…** — create or revoke individual credentials and manage their folder access in separate-session mode.
- **End Project Access** — revoke all shared-mode folder grants immediately.
- **Connection Details…** — endpoint, access mode, bind address, and allowed IPs. Shared mode shows the shared bearer. Separate-session mode shows the session request token. **Manage Agent Sessions…** lists the credentials for model access.
- **MCP Settings…** — port, auto-start, network access, allowed IPs, allowed roots, verified recovery copies, Python access, the project folder warning, and separate agent sessions. Scripting, allowed roots, recovery settings, and the warning preference apply when saved. Recovery changes that depend on switching to separate sessions take effect with that restart. Port, network access, allowed IPs, and the session setting take effect on the next server start.

A status-bar indicator shows the confirmed state, such as **MCP: Running (Local only)**, **MCP: Running (Network enabled)**, **MCP: Running — GUI blocked**, **MCP: Starting**, **MCP: Stopping (N operations)**, or **MCP: Stopped**, and opens **Connection Details…** when clicked.

## Work in approved project folders

In shared mode, start the server and choose **FreeCAD MCP → Manage Project Folders…**. Use **Add Folder…** and confirm in FreeCAD to approve a directory within `allowed_roots` and its subfolders. Repeat for each folder you want to grant. Use **Use as Working Folder** to choose the base for relative paths. The status indicator shows the working folder. You can leave the folder manager open while FreeCAD handles MCP requests.

When you ask an agent to stop requesting individual approvals for a project, it can call `request_project_folder` with an absolute path and a short reason. FreeCAD shows the proposed folder and reason in the approval dialog. In shared mode, an approved request adds a grant for all authenticated clients of the running server, including clients that connect later. A folder already covered by a grant is reported without another prompt.

Authenticated MCP clients can open, import, edit, save, and export within any approved tree without a prompt for each file. The grants cover overwriting files and reloading clean documents. Discarding unsaved changes and running submitted Python each require separate approval.

The document inventory exposes `projectFolders` for approved directories and `projectRoot` when a working folder is selected. The agent can access saved documents in those trees and untitled documents created in one of the approved folders. Relative paths keep the same working folder for the lifetime of a request. If you revoke that folder while others remain, select a working folder before issuing new relative-path requests. Absolute paths inside the surviving grants remain usable. Creating an untitled document or starting FEM requires a selected working folder while grants are active. Adding a folder selects it as the working folder only when it is the first grant. The document inventory, viewport context, and capability discovery filter document information through the active grants. Discovery checks the probe document’s resolved location before returning its cached name and types. FEM creates its `fem_mcp_*` scratch directories inside the working folder.

Only approve folders you trust. Opening an `.FCStd` file can execute embedded Python with your user permissions. **Don't show this warning again** saves the warning preference across restarts. You can re-enable it in **MCP Settings…**. Each new project grant still requires confirmation in FreeCAD.

Use **Revoke** to remove the selected grant. In shared mode, **Revoke All** returns clients to individual file approvals. If an approved parent also covers a folder, revoking the nested entry leaves access through the parent. The first shared-mode grant narrows access and requests cancellation of work admitted without grants. Losing every grant available to a queued call cancels it. After a partial revocation, queued work rechecks its destination before acting, and active operations that already depend on a revoked path receive a cooperative cancellation request. Narrowing `allowed_roots` removes grants that fall outside the new roots. Widening it again requires fresh approval for those folders. Losing the final shared grant restores ordinary inventory and per-file approval for new requests. A document inventory read that crosses this transition can be retried. Stopping the server or closing FreeCAD clears shared grants and the grants of temporary sessions.

## Give agents separate sessions

1. Enable **Require separate agent sessions** under **FreeCAD MCP → MCP Settings…** and restart the MCP server.
2. Open **FreeCAD MCP → Manage Agent Sessions…**. Choose **New Session…**, give the agent a recognizable name, and use **Copy Token**. Configure that client's existing MCP endpoint with the copied bearer token. Create a different session and credential for each agent.
3. Use the session row’s **Manage Folders…** button to approve or revoke its folders. Use **Revoke All** in that dialog to clear the selected session’s grants. The agent can also call `request_project_folder`. FreeCAD identifies the requesting session in the local approval dialog. Both managers can stay open while agents work and reflect folder grants as you approve them.

A session with no folder grants has an empty document inventory and needs a grant before it can work on files or create documents. Approved folder trees for different sessions must be disjoint. Use one filesystem view per project, since bind mounts can present separate views of the same tree. If FreeCAD cannot verify a folder during the overlap check against other sessions’ grants, it refuses the folder request and identifies the affected folder in the Report view. Restore access before retrying. You can also revoke a grant that still appears in the folder manager and retry after any work admitted under that grant finishes. A session can have several folders and can access the open documents it creates or opens in those folders. A file you opened at the desktop becomes visible to a session when the session opens it through MCP under one of its grants.

`discover_capabilities`, `inspect_documents`, and the documents resource include `sessionId` and `sessionLabel`. The ID remains stable across turns and transport reconnects while the session is active. The bearer token selects the session on every request.

To let an agent request its own session, copy the **Session request token** from **Connection Details…**. This distinct credential works for enrollment only while separate sessions are enabled. The client calls `request_agent_session` with a `label`, a short `reason`, and an optional absolute folder `path`. FreeCAD shows the session name, folder, and reason in one approval prompt. The session is temporary. If you approve a folder in that prompt, FreeCAD sets it as the session’s working folder.

The client reads the issued credential from `result._meta["org.freecad-mcp/sessionToken"]` and uses it as the bearer token for model requests. A legacy Streamable HTTP client closes the enrollment transport with its request token and initializes a new transport with the issued token. For clients that cannot read result metadata or switch bearer tokens, create the session in **Manage Agent Sessions…** and copy its token manually. After connecting, the agent can use `request_project_folder` for additional folder access.

FreeCAD handles one enrollment approval at a time. If approval succeeds and the client misses the result, verify the existing session in **Manage Agent Sessions…** before copying its token or revoking it. For a different request, choose a new name. Legacy enrollment can use up to four transport sessions and reserves at most one tool call across those sessions and their batches. Model transports have their own capacity.

Sessions expire when the server stops by default. Check **Keep after restart** on a row in **Manage Agent Sessions…** to keep that session’s ID, token, approved folders, and working folder. The change applies immediately. Unchecking keeps the current session active until the server stops. FreeCAD stores the selected sessions in its private profile. Startup removes saved grants it cannot verify, including during a filesystem outage, and reports the affected folders in FreeCAD’s Report view. A reboot or remount can change the filesystem’s directory identifiers and require fresh folder approval. A running session loses a grant when its directory is removed or replaced. If the filesystem is temporarily unreachable, the server preserves the grant and checks it again on a later request. Use the restored grants to reopen saved models by path.

The session row’s **Revoke** button disables the token, drops its grants, and requests cooperative cancellation of its work. Its FreeCAD documents stay open. To hand a document to a different session, save and close it in FreeCAD, then grant the new session its folder. Revoking a saved session removes its stored credential and grants. If the profile write fails, FreeCAD revokes the running session and warns that its saved credential may still return after restart. The running server removes it on its next successful saved-session update. An individual folder revocation takes effect when its saved update succeeds. If narrower allowed roots take effect while the running server’s saved profile is stale, restart its MCP server before widening those roots. Every save that widens allowed roots first retires any saved grants excluded by the previous roots. Settings resolve directory aliases when saving allowed roots and record the current destinations when loading an older profile for the first time. Live approval, restart and widening checks use that saved boundary. If a recorded root becomes a link to a different location, select the new destination in Settings before approving folders there.

Separate sessions restrict MCP access inside one FreeCAD process, with the desktop, trusted files, and installed add-ons running under your account. This mode disables `run_script` and new expression and spreadsheet formula submissions. FreeCAD still uses process-wide GUI status and internal document name allocation. It refuses models with cross-document links and files with multiple hard links. Use self-contained models from folders you trust.

## Endpoint and security

The server has two access modes:

| Mode | Bind address | Authentication | Peer restrictions |
| --- | --- | --- | --- |
| **Local only** (default) | `127.0.0.1` on port `9876` by default | Bearer token required on every request | Loopback peers only. Loopback Host/Origin checks reject browser-borne cross-origin requests. |
| **Network access** (opt-in) | `0.0.0.0` | Bearer token required on every request | `allowed_ips` is empty by default (any host with the token); populated addresses and CIDR subnets restrict peers further |

Opted-in sessions use `freecad_mcp_sessions.json` in the FreeCAD profile. On POSIX, FreeCAD requires the file to belong to the current user with access limited to that user. An invalid or non-private session file prevents startup in separate-session mode. If another instance changes the saved sessions, restart the server to reload them. Temporary sessions in the running instance can continue working. Switching between **Local only** and **Network access** preserves opted-in session credentials for the profile. The server applies the new bind address and allowed IPs on restart. Shared mode leaves the saved sessions file available for the next time you enable separate sessions. To forget all saved sessions while the server is stopped, close FreeCAD and remove `freecad_mcp_sessions.json` from the profile. Replace credentials that may have been exposed.

There is no TLS or CORS handling. Network access sends plaintext traffic, so enable it only on networks you trust. Never forward, proxy, or tunnel the endpoint to an untrusted network.

Settings live in `freecad_mcp_settings.json` inside FreeCAD's user application data directory:

- `port`
- `local_token` (Local only)
- `token` (Network access)
- `session_request_seed` (private secret generated for enrollment)
- `auto_start`
- `remote_enabled`
- `allowed_ips`
- `allowed_roots`
- `allowed_roots_resolved` (managed automatically when saving root paths)
- `recovery_enabled`
- `recovery_directory`
- `allow_scripts`
- `show_project_trust_warning`
- `require_agent_sessions` (defaults to `false`)

If you downgrade, back up the profile settings and remove any keys the older version does not support. Versions before enrollment reject `session_request_seed`. Versions before separate sessions reject `require_agent_sessions`, even if it was saved as `false`. Versions before project folders also reject `show_project_trust_warning`. Versions without saved root boundaries reject `allowed_roots_resolved`.

FreeCAD generates a random loopback token on first use, including when upgrading an existing settings file. On POSIX, it writes the settings with user-only permissions and refuses settings owned by another user or writable by a group or other users. Existing network credentials stay valid in Network access mode. If network access is enabled without a network token, FreeCAD generates one before binding the listener.

To rotate the loopback token, stop the MCP server, remove `local_token` from the settings file, then start the server and update your clients.

To rotate the Local and Network session request tokens, stop the MCP server, remove `session_request_seed` from the settings file, then start the server and copy the new request token from **Connection Details…**.

Treat bearer tokens as secrets. Each `run_script` call also requires approval in FreeCAD. Approved code executes with the FreeCAD user's privileges and can access files outside the allowed roots and project grants.

`allowed_roots` defaults to the resolved path of the user's home directory. It contains document paths, export destinations, and FEM working directories. If a recorded root becomes a symlink to a different location outside that root, requests under the new destination receive `allowed_root_redirected` unless another allowed root covers it. To allow the new location, enter it under **Allowed roots** in **MCP Settings…**. Saving the existing list preserves its recorded paths. Approved `run_script` calls execute with the FreeCAD user's privileges.

Shared-mode recovery copies use an absolute `recovery_directory`. With active project grants, it must be within both `allowed_roots` and an approved tree. Outside project mode, the configured directory is implicitly allowed. Separate sessions use the working-folder checkpoint location described below.

## Protocol surface

Current-protocol clients use MCP version `2026-07-28` and send the request-metadata headers `MCP-Protocol-Version` and `Mcp-Method`, plus the mirrored `Mcp-Name` or `Mcp-Param-*` headers required by the request. The server validates the headers against the JSON-RPC body.

The legacy adapter accepts Streamable HTTP revisions `2025-03-26`, `2025-06-18`, and `2025-11-25`. Revision `2025-03-26` also accepts JSON-RPC batches. Legacy clients initialize a session and send its `MCP-Session-Id` on later requests.

The embedded server routes these MCP methods:

- `server/discover` — return the standard MCP `capabilities` (`tools`, `resources`) plus a `freecadSnapshot` of FreeCAD, OCC, exporter, and FEM data, cached or refreshed.
- `tools/list` — return the active tool surface and JSON schemas.
- `tools/call` — validate and run one structured tool.
- `tasks/get`, `tasks/update`, and `tasks/cancel` — manage detached operations when the client declares `io.modelcontextprotocol/tasks`.
- `subscriptions/listen` — open an SSE response stream for acknowledged, task, or document-resource notifications.
- `resources/list` and `resources/read` — expose the live document resource `freecad://documents`.

Subscription filters can select `freecad://documents` updates, task IDs, and tool-list changes (`"toolsListChanged": true`). Task-ID filters require the Tasks extension and same-principal task ownership. A saved change to `allow_scripts` publishes `notifications/tools/list_changed` to streams that requested the filter; prompts- and resources-list-changed filters are not honored.

The server does not provide a standalone GET-based SSE endpoint. `subscriptions/listen` is a POST request that returns an SSE stream.

Protocol failures are JSON-RPC errors. Tool failures are complete results with `isError: true` and a structured error code, message, and details.

The transport accepts up to 64 HTTP connections and 32 active SSE streams. It limits request bodies and responses to 8 MiB and one SSE event to 1 MiB. The server allows up to 32 active subscriptions, with a 1024-character subscription id, and each subscription queue is limited to 256 events and 4 MiB.

## Connecting an MCP client

Start the MCP server and copy the endpoint from **Connection Details…**. In shared mode, copy the profile bearer token there too. In separate-session mode, copy the individual credential from **Manage Agent Sessions…**. The examples use the default Local only endpoint, `http://127.0.0.1:9876/mcp`. With **Network access**, use the displayed network endpoint or the loopback URL from the same machine.

Send `Authorization: Bearer <token>` on every request, including session initialization. For HTTP 401 after upgrading, check that the client uses the credential for the active mode.

### Claude Code

Add the server with the Claude Code CLI:

```bash
claude mcp add --transport http freecad http://127.0.0.1:9876/mcp \
  --header "Authorization: Bearer ${FREECAD_MCP_TOKEN}"
```

Set `FREECAD_MCP_TOKEN` in your shell before running the command. Run `claude mcp list` to check the connection.

### Codex

Set `FREECAD_MCP_TOKEN` in the environment that launches Codex. Add a Streamable HTTP server to `config.toml` (`~/.codex/config.toml` or a project-scoped `.codex/config.toml`):

```toml
[mcp_servers.freecad]
url = "http://127.0.0.1:9876/mcp"
bearer_token_env_var = "FREECAD_MCP_TOKEN"
```

Then run `codex mcp list` to verify the configuration. Codex also shares this configuration with its desktop app and IDE extension.

### Other MCP clients with HTTP support

Choose **Streamable HTTP** (sometimes named `HTTP` or `streamable-http`) and use:

```text
http://127.0.0.1:9876/mcp
```

Configure the request header `Authorization: Bearer YOUR_TOKEN` in the client.

```json
{
  "mcpServers": {
    "freecad": {
      "type": "streamable-http",
      "url": "http://127.0.0.1:9876/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_TOKEN"
      }
    }
  }
}
```

Use the client’s HTTP or Streamable HTTP setting when it provides one. Do not configure this URL as a local command or an SSE endpoint.

### Clients without HTTP support

Use `mcp-remote` to bridge a STDIO-only client to the embedded HTTP server. Pass the bearer header to the bridge. Prefer supplying `FREECAD_MCP_TOKEN` through the client's environment or a private `--header-file` when supported.

```json
{
  "mcpServers": {
    "freecad": {
      "command": "npx",
      "args": [
        "-y", "mcp-remote", "http://127.0.0.1:9876/mcp",
        "--header", "Authorization: Bearer ${FREECAD_MCP_TOKEN}"
      ],
      "env": {
        "FREECAD_MCP_TOKEN": "YOUR_TOKEN"
      }
    }
  }
}
```

`mcp-remote` is the HTTP-to-STDIO bridge required for this use case. The similarly named `mcp-proxy` package provides the opposite direction: it starts a STDIO server and exposes it over HTTP.

## Tools

The `tools/list` response is the source of truth for the enabled tool
surface. `run_script` is hidden unless the `allow_scripts` setting is enabled.

| Tool | Purpose |
| --- | --- |
| `discover_capabilities` | Report FreeCAD/OCC versions, workbenches, supported types, exporter and FEM availability, and GUI dispatch health. |
| `inspect_documents` | List open documents with `name`, `label`, `fileName`, `objectCount`, `generation`, `dirty`, `active`, `transactionOpen`, and `editObject`, plus the `activeDocument`. |
| `request_agent_session` | With a session request token, ask FreeCAD to create a temporary agent session and optionally approve its first folder. |
| `request_project_folder` | Ask for approval of a project folder in FreeCAD. Returns the approved folder and the session's active folder grants. |
| `new_document` | Create an empty document and return its actual sanitized `Name`, `Label`, and object count. |
| `open_document` | Open an FCStd file. |
| `import_model` | Import a STEP or STL file behind file consent, reporting created objects, bounds, validity, and units. |
| `save_document` | Save to the existing path or save as a new path. |
| `close_document` | Close a document and report its prior path and whether unsaved changes were discarded. |
| `reload_document` | Close and reopen a saved document from its file. |
| `inspect_objects` | List document objects, or a 1–64 object selection, with placement, bounds, shape validity, and solid counts. Results are paginated with a signed cursor and support compact/full detail and property pages. Full spreadsheet rows include bounded cells, aliases, formulas, values, and errors. |
| `inspect_user_context` | Read-only snapshot of the user's context: active document, active and edit objects, workbench, foreground view (type, camera, viewport), and the GUI selection as explicit targets (at most 64 rows) that other tools accept directly. Optional `include_image` adds one unchanged PNG of the current viewport. Failed reads become `unavailable` markers; nothing is framed, activated, or changed. |
| `create_object` | Create a supported Part/App type or FEM object through an explicit factory mapping, including modern analysis, `Fem::SolverCalculiX`, materials, and constraints. |
| `create_objects` | Create 1–32 objects of supported types atomically in one transaction with optional per-object expectations and a requested-to-actual `nameMapping`; sibling links use a later edit because names are resolved after creation. |
| `edit_object` | Assign properties with prevalidation so an invalid property leaves earlier properties unchanged. `Spreadsheet::Sheet` cell contents use `properties.cells`, and the change summary reports `cellContentsPersisted` after recompute readback. Supports canonical link targets — a whole object (`{object}`), a signed reference (`{object, subelement}`), or a one-result query (`{object, query}`) — an optional `expected_generation` guard, optional commit-time bounds expectations, and `response_detail: "compact"` or `"full"` change reports. |
| `edit_objects` | Edit 1–32 existing objects atomically in one transaction with an optional top-level `expected_generation` guard, optional per-object expectations, and compact/full change reports. |
| `delete_object` | Remove an object, refusing objects that still have dependents instead of cascading silently. A PartDesign dependent whose only link is the target's `BaseFeature` is rerouted by the native removal and reported in `rerouted` (its cleared link reports `baseFeature: null`). |
| `validate_geometry` | Report per-object state and shape validity, solid count, volume, bounds, and tolerance diagnostics, optionally against expected bounds. |
| `measure` | Measure distance, interference, difference (`a.cut(b)` — the material of `a` that `b` does not cover; an empty result reports `difference_volume` 0 with null bounds), planar section, and face relationships between shared targets: a whole object (`{object}`), a signed reference (`{object, subelement}`), or a declarative query (`{object, query}`) that must resolve to exactly one subshape (`selection_empty` or `selection_ambiguous` otherwise). Query selectors use the shared CadQuery-style grammar; results carry `document` and `generation`, and `a`/`b` echo canonical targets. |
| `inspect_topology` | Page through the topology of one shared target: a whole object enumerates its faces, a query target evaluates the shared selector chain and reports the final-stage set (a final `edge` step reports edges), and a signed reference returns its one referenced subshape. Items carry native 1-based indices, bounds, native type names, and signed references; full detail adds sampled centers, normals, radii, axes, and lengths. The signed cursor is bound to identity, generation, object, role, page size, and the canonical target. |
| `edit_parameters` | Add, rename, bind expressions on, and clear expressions from dynamic properties with full validation and rollback. Results include a post-state `bodyReport` and explicit `units`; `response_detail: "full"` also returns the pre-edit report. Native dotted targets such as `Placement.Base.y` are supported when their root property exists. |
| `inspect_sketch` | Report sketch geometry and constraint rows in native index order with the solver degree-of-freedom summary and expression bindings. |
| `edit_sketch` | Apply one atomic batch of sketch operations: add geometry (including `rectangle`, `polyline`, `regularPolygon`, `slot`, and `rounded_rectangle` profiles), add constraints, set datums, bind constraint expressions, and delete geometry or constraints. `slot` requires an overall end-to-end `length` and a `diameter` with `length > diameter > 0` and expands to 4 geometry elements plus 5 constraints; `rounded_rectangle` requires `width`, `height`, and `corner_radius` (`0 < corner_radius < min(width, height)/2`) and expands to 8 plus 15. Both close their chain with endpoint-specific four-argument `Tangent` joins (`Tangent(geoA, 2, geoB, 1)`), which the FreeCAD 1.1.3 solver accepts without redundancy. |
| `create_feature` | Create one of 24 PartDesign feature kinds inside a Body — `datum_plane`, `datum_line`, `sketch`, `pad`, `pocket`, `hole`, `revolve`, `groove`, `fillet`, `chamfer`, `thickness`, `draft`, `linear_pattern`, `polar_pattern`, `mirrored`, `loft`, `pipe`, the involute `gear_profile`, `helix` (additive or subtractive, pitch/height/turns driven), the eight `primitive` shapes (additive or subtractive), a same-document `subshape_binder` reference holder, an atomic `multi_transform` composite, `scaled` features, and `datum_point`s — wiring profile and support and validating the Body's final geometry. Semantic `parameters` map onto native properties; lengths are mm and angles are degrees. |
| `edit_feature` | Edit the native parameters of one existing PartDesign feature in the named Body: `pad`, `pocket`, `hole` (including cut, depth-type, and thread parameters), `gear_profile`, `fillet` (`radius`), `chamfer` (`size`), `linear_pattern` (`count` 2–32, `length`), `polar_pattern` (`count` 2–32, `angle`), or `revolve` (`angle` in (0, 360], `reversed`). Parameters are validated against the selected kind's semantic names; positivity and angle limits hold after expression resolution, and a resolved value outside range refuses and rolls back. `parameterValues` reports each requested parameter's persisted expression and actual native value (`after` always, `before` with `response_detail: "full"`), and `bodyReport` always carries the post-state verdict. Unsupported feature types report the nine supported kinds and point to `edit_object`. |
| `export` | Write STL, STEP, 3MF, or a native FCStd copy, verifying every file by reading it back. |
| `capture_view` | Capture exactly one labeled PNG per inspection intent: `overview` (default) is a labeled 4x2 sheet of the seven named orientations plus a legend, `detail` is one enlarged view of a focus target, `interior` is mid-plane sections plus an x-ray panel, and `fit` is two objects uncut plus a section through their mating axis. The caller's selection, active document, camera, clipping plane, and focus transparency are restored. The PNG is published once in the image content block; structuredContent carries metadata only. |
| `run_fem` | Run a FEM analysis through the modern `Fem::SolverCalculiX` pipeline and return the loaded VTK result summary (`.vtm` and `.vtu` blocks, point/cell counts, and finite result ranges). |
| `run_script` (opt-in) | Execute approved FreeCAD Python code in a persistent per-session namespace. Review the submitted source under **Show Details** before choosing **Allow Once** in FreeCAD. |

`inspect_user_context` reports selection rows in native order (not click chronology) with explicit targets — whole-object targets or signed face/edge references — that the shared target positions of `measure`, `inspect_topology`, `capture_view`, and the edit tools accept directly; an observation that cannot become a safe target keeps a diagnostic reason and its readable facts instead of a guessed target. `include_image: true` adds one unchanged PNG of the current active 3D viewport, published once in the image content block while `structuredContent` keeps `mimeType`, `width`, and `height` metadata. A failed native read becomes an entry in `unavailable` (`activeDocument`, `activeObject`, `editObject`, `workbench`, `activeView`, `camera`, `viewport`, `selection`, `image`) while verified facts stay usable; the result describes state at call time, not at message time.

`capture_view` is organized by inspection intent, not by camera names. `mode: "overview"` (the default) captures a labeled 4x2 sheet (2048x1104) of the `Isometric`, `Front`, `Back`, `Left`, `Right`, `Top`, and `Bottom` orientations plus a legend cell; without `focus` it frames the whole visible document and reports `captured_objects`, with `focus` it frames that shared target (a whole object, a signed reference, or a query resolved to one subshape). `mode: "detail"` captures one enlarged view of the focus target; without `view_name` the orientation derives from a planar face target (camera direction opposite the face normal), and `view_name` is accepted only with `mode: "detail"`, where it selects the explicit single-view capture — another mode carrying `view_name` is refused with `invalid_parameter_for_mode`. `mode: "interior"` captures a labeled 2x2 sheet (1024x1104): three mid-plane sections through a whole-object focus via the native clipping plane plus one x-ray `Isometric` panel (focus `Transparency` 75 for that panel only); a subshape focus is refused. `mode: "fit"` captures a labeled 2x1 sheet (1024x552): two shared targets framed uncut plus a section through their mating axis, derived from one coaxial cylindrical face pair or given as `section_axis`/`section_point`; fit refuses `focus`. For sheets, explicit `width`/`height` scale the panels with the label strips constant (up to 4096 per side); single-panel captures honor explicit sizes and otherwise follow the active viewport scaled to a 768-pixel longest edge. The `views` manifest in `structuredContent` is authoritative for panel identity, camera direction/up, section planes, and panel rects, and the result reports resolved `focus`/`a`/`b` targets plus document generation. Section and x-ray panels are qualitative: occlusion and cut-surface appearance are not guaranteed, and `measure`/`inspect_topology` remain the authoritative evidence.

### Placement and bounds conventions

`App::PropertyPlacement` values use `{"position": [x, y, z], "axis": [x, y, z], "angle_deg": n}`. The legacy `{"Base": ..., "Rotation": ...}` form is also accepted. Object bounds and `expected_bounds` use document-space `[xmin, ymin, zmin, xmax, ymax, zmax]` order.

Document lifecycle results carry a `generation`; creation, opening, and reloading also return `name`, `label`, and `objectCount`. Use the returned `name` as the `document` argument and the `generation` as freshness evidence for later calls.

Structured object, parameter, sketch, and feature edits use MCP-owned transactions and refuse to nest inside a user's active transaction. A failed edit aborts and recomputes the restored document; rollback failures are reported separately. New volumetric geometry defaults to one solid unless `expected_solids` specifies otherwise. Existing valid dependent solid counts are preserved when their inputs change.

Writes can prove their own result without an image: `expected_volume` and `expected_topology_counts` roll the write back on a miss and report passed checks as `expectationResults` ([contract](skills/freecad-mcp/references/mcp-tools.md#write-time-expectations)).

`include_material_change` on the edit tools adds `materialChanges`: the volume and bounds of the material a write added and removed ([contract](skills/freecad-mcp/references/mcp-tools.md#material-change-evidence)).

`create_objects` applies 1–32 entries in one transaction and one recompute. It returns a `nameMapping` because FreeCAD sanitizes and de-duplicates names. Sibling links inside the same batch are not supported because the actual names do not exist until creation finishes; use `edit_objects` after the batch.

`response_detail` defaults to `"compact"` on object and feature mutations; pass `"full"` explicitly for before/after deltas. Compact changes omit before-state property and geometry deltas and dependent counts, but keep the post-state validation report.

### Recovery checkpoints

Enable `recovery_enabled` to write verified checkpoints. Separate sessions create `.freecad-mcp-recovery` in the requesting session’s admitted working folder and use that location for checkpoints. The `recovery_directory` setting applies in shared mode, where it must be absolute. Changes that rely on switching to separate-session recovery take effect with the required server restart. With active grants, the recovery directory must be inside an approved tree. Otherwise the configured recovery directory is implicitly allowed. The server checks the document is idle, writes a temporary FCStd copy, reopens it, compares it with the live document, and publishes it without overwriting an existing file before an expensive feature mutation starts.

Recovery covers `create_feature` kinds `fillet`, `chamfer`, `thickness`, `draft`, `linear_pattern`, `polar_pattern`, `mirrored`, `loft`, `pipe`, `helix`, `multi_transform`, and `scaled`. It also covers an `edit_feature` operation when the affected Body's feature chain contains an expensive feature.

The mutation is refused when the checkpoint cannot be verified. A directory or verification failure reports `VALIDATION_FAILED` with `reason: checkpoint_failed` and `nextAction: inspect_recovery_directory`. If a named session needs a working folder, FreeCAD returns `working_folder_required` with `nextAction: select_working_folder`. Checkpoints accumulate in the selected recovery location until the operator removes them.

### Consent

Under individual approvals, opening an FCStd file, importing STEP or STL, saving over a different existing file, overwriting an export destination, closing a dirty or unsaved nonempty document, and reloading a document require **Allow Once** in the FreeCAD window. A [project grant](#work-in-approved-project-folders) can cover the file operations in that tree. The individual prompt expires after 30 seconds or at the operation deadline, whichever comes first. A decline, cancellation, unavailable dialog, or target change during approval prevents the operation from starting. The legacy `open_document` argument `untrusted` has no effect on consent.

A client that declares `elicitation.form` first answers the fixed `confirm` boolean form. The signed, single-use `requestState` binds the principal, method, arguments, and target fingerprint, and expires after 300 seconds or a server restart. Clients without form support go directly to the same FreeCAD approval prompt.

### Long-running operations and cancellation

`run_fem`, `run_script`, `export`, and `measure` can run as detached tasks under the `io.modelcontextprotocol/tasks` extension:

1. The tool call returns a task ID immediately.
2. `tasks/get` polls for the terminal result.
3. `tasks/cancel` requests cooperative cancellation.

The task store allows 32 active tasks and retains up to 1024 task records for one hour. The advertised polling interval is 500 ms. A client without the Tasks extension receives a blocking final result.

A running CalculiX solver keeps running after a timeout or cancel request. Completed results can still load with `cancellation_requested: true` if the admitted scope and scratch directory remain valid. FreeCAD skips loading the results if access to the scope or the scratch directory is lost. When `run_script` exceeds its deadline after starting, the code continues running to completion. An export task may wait for overwrite approval in FreeCAD. Use `tasks/update` to acknowledge a task and `tasks/cancel` to cancel a pending approval.

### GUI dispatch timeouts

FreeCAD GUI-thread operations cannot be force-cancelled safely. If a GUI-thread operation exceeds its timeout after starting, the server reports `GUI_DISPATCH_STUCK` and rejects later GUI operations immediately.

Waiting in the GUI queue consumes the operation deadline; there is no fresh execution budget at task start. A queued deadline means the callable never ran and will not run later. A running timeout does not stop native work.

`GUI_DISPATCH_STUCK` carries `reason: deadline_exceeded` and `stillRunning: true` for the original running call. A later refusal carries `reason: dispatcher_stuck` and `started: false`.

Poll `tasks/get` for a detached operation's real terminal result. A blocking response already returned to its caller is not replaced by a later result. Retained work and health clear only on true completion.

Mouse deferral is bounded to five seconds; popup and modal deferral is not bypassed. Use the returned blocker guidance and `discover_capabilities` health rather than resubmitting mutations blindly.

Use `discover_capabilities` to inspect dispatch health. Document queries run on the GUI thread alongside modelling operations. If health does not return to normal after the operation finishes, restart FreeCAD.

### `run_script` sessions

`run_script` executes on the GUI thread inside a namespace seeded with `FreeCAD`/`App` and `Gui` aliases. Variables survive between calls to the same `session_id` for the server's lifetime.

At most 32 sessions are kept. New sessions are refused rather than evicting live state. An exception in executed code returns captured stdout, stderr, and the traceback. Code execution still has FreeCAD's full privileges; it is not sandboxed.

Prefer structured mutation tools when they cover the operation. Successful script execution does not certify geometry validity. After a geometry-changing script finishes, call `validate_geometry` for the affected objects; use `inspect_objects` first if their names or state are unknown. Validation follows actual completion, including late completion after a timeout. A reported deadline does not mean the code stopped, so wait for actual completion before validating. For detached calls, poll `tasks/get` for the real terminal result.

## Agent skill

The repository ships an [agent skill](skills/freecad-mcp/SKILL.md). It teaches coding agents how to drive this server: the tool contract, FreeCAD modeling patterns, geometry validation, FEM, and export. It complements the MCP connection: the agent still talks to `http://127.0.0.1:9876/mcp`, while the skill explains how to use the tools effectively.

The examples use the fork’s `hardened` branch directly. The installer supports Claude Code, Codex, and other agents. Check its current Node.js requirement before running it. [Skills CLI reference](https://github.com/vercel-labs/skills/blob/main/docs/commands.md)

```bash
skill_source=https://github.com/kentfrazier/freecad-embedded-mcp/tree/hardened/skills/freecad-mcp

# List the skill without installing
npx skills add "$skill_source" --list

# Install interactively (auto-detects installed agents; symlinks by default)
npx skills add "$skill_source"

# Install globally to specific agents, non-interactive
npx skills add "$skill_source" -g -a claude-code -a codex -y
```

Project installs land in `./<agent>/skills/` (for example `.claude/skills/`). Global installs use `~/<agent>/skills/` for all projects when `-g` is set. The CLI symlinks to one canonical copy by default; pass `--copy` when symlinks are not available.

To use the skill once without installing:

```bash
npx skills use kentfrazier/freecad-embedded-mcp@freecad-mcp --agent claude-code
```

Manage an installed skill with:

```bash
npx skills list
npx skills update freecad-mcp
npx skills remove freecad-mcp
```

Start the server then connect the agent to the endpoint described above, and the skill supplies the operating procedure.

## Development

The Python code lives in `addon/FreeCADMCP/mcp_server` and `tests/`. Tests use stubs so they run without a FreeCAD installation.

```bash
uv sync
uv lock --check
uv run ruff check .
uv run ruff format --check .
uv run python -m compileall addon
uv run pytest -q
uv run pytest tests/test_settings.py -q
```

The project targets Python 3.11 and newer and has no runtime dependencies. The add-on runs with FreeCAD's bundled Python; the `uv` environment is for development checks only.

The CI workflow runs the lock check, Ruff lint, Ruff format check, add-on compile check, and the full headless pytest suite on Python 3.11. The tests use FreeCAD-shaped stubs and do not require a FreeCAD installation.

[`examples/cantilever_fem.py`](examples/cantilever_fem.py) is a dependency-free client example for this handshake and a full FEM run. Approve the example document's dirty close in FreeCAD at the end.

[`examples/native_contract_probe.py`](examples/native_contract_probe.py) verifies native behavior against a live FreeCAD server. Approve sensitive probe calls in FreeCAD when prompted. It writes `tests/native_contract.json` by default for FreeCAD 1.1.x. To refresh the FreeCAD 26.3.x record, run `python3 examples/native_contract_probe.py --record tests/native_contract_26_3.json` against that release family. The `--dev` and `--sweep` modes use macOS crash recovery. `--dev` resumes after recorded crashes, and `--sweep` also records deliberately invalid constraint forms.

### What was carried over

- **GUI-thread dispatch:** A queue ferries every FreeCAD operation to the main thread. A Qt signal wakes the queue with a 500 ms heartbeat fallback. Ticks are skipped while a popup or modal dialog is open. Mouse deferral is bounded to five seconds, after which queued MCP work runs and can interrupt an ongoing drag.
- **Dispatch health:** A GUI operation that overruns its timeout fails fast and blocks later GUI operations until the dispatcher is healthy. `dispatch_health.py` moved across almost unchanged and is now reported through `discover_capabilities`.
- **Persistent script namespace:** `run_script` keeps a namespace with `FreeCAD`/`App` and `Gui` aliases for each `session_id`.
- **Add-on UX:** The “MCP Addon” workbench, the “FreeCAD MCP” toolbar and menu, status indicator, connection details, and settings in `freecad_mcp_settings.json` under FreeCAD's user app-data directory.
- **HTTP authentication and allowed IPs** — Local and network connections require a bearer token. The network mode CIDR allow-list defaults to “any host” (`ip_parse.py`).
- **Recovery copies:** Optional verified FCStd checkpoints protect expensive feature mutations before their transactions open.
- **Resources and subscriptions:** The server exposes a live documents resource and bounded SSE notification subscriptions for document updates and detached tasks.
- **CalculiX FEM, view screenshots, and the cantilever FEM example:** CalculiX FEM with a summary result, view screenshots with named orientations, and the cantilever FEM example all survive in their new tool forms.
- **Demos:** The demos below were produced with the original add-on and still show the workflow this rewrite serves.

### What was rewritten

| Area | Changes |
| --- | --- |
| **Architecture** | One embedded server speaks MCP over Streamable HTTP (JSON-RPC + SSE) at `http://127.0.0.1:9876/mcp`. **Connection Details…** shows the endpoint and the applicable shared or enrollment credential. **Manage Agent Sessions…** shows the credentials for individual sessions. |
| **Protocol** | XML-RPC with ad-hoc dictionaries became the MCP JSON-RPC wire protocol, version `2026-07-28`, with request-metadata headers, capability negotiation, and session-based support for the 2025 Streamable HTTP revisions. |
| **Tools** | Fifteen loosely typed tools became a structured surface validated against JSON input and output schemas, with structured error codes and paginated results. `run_script` is opt-in through the `allow_scripts` setting. `execute_code` became `run_script`; `get_view` became `capture_view`; `get_rpc_status` became `discover_capabilities`; `inspect_documents` was added for live document inventory; `create_objects` adds atomic 1–32 object creation. |
| **Security** | Both modes require bearer authentication. Local mode binds loopback and checks Host/Origin. Network mode binds all interfaces and has an optional CIDR allow-list. Shared mode uses the profile credential, and separate-session mode uses individual session credentials. File paths follow `allowed_roots` and active grants. Recovery writes to the configured directory in shared mode and the session working folder in separate-session mode. |
| **Document safety** | Unvalidated success/error dictionaries became MCP-owned transactions with prevalidation, rollback, dependent-object checks, and solid-count baselines. |
| **Long-running work** | Blocking calls with client-side timeouts became detached tasks under the `io.modelcontextprotocol/tasks` extension, with polling and cooperative cancellation. |
| **Consent** | Opening or importing files, overwriting destinations, reloading documents, and closing dirty documents require approval in FreeCAD. |
| **FEM** | The legacy `SolverCcxTools` auto-create became the modern `Fem::SolverCalculiX` pipeline, which returns a VTK result summary. Legacy solvers are refused with an explicit error. |
| **Testing and packaging** | The original proxy and RPC tests were replaced with a larger headless suite that runs without a FreeCAD install. CI dropped the MCP SDK compatibility job and now runs the lock check, ruff lint and format gates, a compile check of the add-on, and the pytest suite on Python 3.11. No wheel is built or published; the add-on ships from this repository through the Addon Manager. |

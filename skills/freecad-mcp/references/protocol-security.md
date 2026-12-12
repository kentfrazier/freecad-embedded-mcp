# Protocol and security

Read this file for connection, authentication, path access, consent, limits, tasks, resources, and GUI dispatch behavior. Do not load it for ordinary modeling calls.

## Contents

- [Connection](#connection)
- [Security modes](#security-modes)
- [Settings and path access](#settings-and-path-access)
- [Consent](#consent)
- [Tasks and cancellation](#tasks-and-cancellation)
- [Resources and subscriptions](#resources-and-subscriptions)
- [Limits and deadlines](#limits-and-deadlines)
- [GUI dispatch health](#gui-dispatch-health)

## Connection

Connect to the embedded Streamable HTTP endpoint at `http://127.0.0.1:9876/mcp` by default. The server runs inside FreeCAD's GUI process.

Use protocol version `2026-07-28` for the current contract. The legacy adapter accepts `2025-03-26`, `2025-06-18`, and `2025-11-25`.

HTTP worker threads never touch FreeCAD. The server sends every document and GUI operation to FreeCAD's GUI thread.

## Security modes

Use local mode by default. It binds loopback, accepts loopback peers, and checks Host and Origin. Copy the endpoint from **Connection Details…**. That dialog shows the shared bearer in shared mode and the enrollment credential in separate-session mode. For model access in separate-session mode, use an individual session token. Send the applicable credential in the Authorization header on every request.

Use network mode only when the task requires it. It binds `0.0.0.0`. Shared mode uses the profile’s network token. Separate-session mode uses individual session tokens for model access and a distinct request token for enrollment. An empty `allowed_ips` list lets any peer present the applicable credential.

The server does not provide TLS or CORS. Never forward, proxy, or tunnel the endpoint to an untrusted network.

Keep the token private. Once a `run_script` call is locally approved, it executes with the FreeCAD user's full privileges.

## Settings and path access

The settings file accepts:

- `port`
- `local_token` (Local only)
- `token` (Network access)
- `auto_start`
- `remote_enabled`
- `allowed_ips`
- `allowed_roots`
- `recovery_enabled`
- `recovery_directory`
- `allow_scripts`
- `show_project_trust_warning`
- `require_agent_sessions`

Invalid settings fail closed. The settings loader generates and stores a loopback token on first use or upgrade. Network mode without a network token creates and stores one before startup.

Use absolute paths under `allowed_roots` for document, import, export, and FEM file operations. With project grants, use paths relative to the working folder in `projectRoot` or absolute paths inside any of the `projectFolders` trees. Keep any recovery directory inside an approved tree. Approved Python runs with the FreeCAD user's permissions.

Scripting, allowed roots, recovery, and the project trust warning settings take effect when saved. Recovery changes that need a new session mode take effect after the restart for that mode. Port, network access, allowed IPs, and separate session mode also take effect after a server restart.

## Consent

Expect individual consent by default for these calls:

- Every `open_document` call.
- Every `import_model` call.
- `save_document` over a different existing file.
- `close_document` for a dirty or unsaved nonempty document.
- Every `reload_document` call.
- `export` over an existing destination.
- Every `run_script` call. FreeCAD shows the source under **Show Details**.

The operator selects **Allow Once** in FreeCAD. The local prompt expires after 30 seconds or at the operation deadline, whichever comes first. The tool refuses the effect when approval is unavailable, declined, cancelled, expired, or the target changes. A form-capable client first answers the fixed confirmation form. The signed `requestState` is single-use, target-bound, and valid for 300 seconds. A project change invalidates it. If the server returns `project_grant_covers_target`, send a fresh tool call without `requestState` or `inputResponses`.

In shared mode, the operator uses **Manage Project Folders…** to approve or revoke trees and choose a working folder. In separate-session mode, they choose **Manage Folders…** for the session in **Manage Agent Sessions…**. `inspect_documents` returns `projectRoot`, `projectFolders`, and the scoped document inventory. Grants cover opening and importing files, reloading clean documents, and overwrites in approved trees. Discarding unsaved changes and executing Python still need individual approval. Shared-mode grants apply to all authenticated clients. In separate-session mode they belong to the selected session. Stopping the server clears temporary grants.

If the user asks for a folder grant, call `request_project_folder` with the absolute folder path and a short reason for the operator. Local approval in FreeCAD creates the grant. Use the returned `projectFolders` and `projectRoot` before proceeding. If a working folder is no longer selected, use an absolute path inside a surviving grant or have the operator select a working folder first. `new_document` and `run_fem`
also need a working folder while grants are active. For
`reason: working_folder_required`, ask the operator to select one in FreeCAD. A path covered by an existing grant returns `alreadyApproved: true` without a prompt.

In separate agent session mode, the FreeCAD operator creates a named session and provides a dedicated bearer token for the client configuration. `discover_capabilities` and `inspect_documents` return the authenticated `sessionId` and `sessionLabel`. Keep document names, grants, and results tied to that session. If the ID changes, call `inspect_documents` again before reusing a document name from an earlier turn. When the operator checks **Keep after restart**, the session keeps its identity and valid folder grants across server restarts. Reopen saved models by path if they are missing from the inventory.

An empty `projectFolders` list in this mode means the session needs an approved folder before it can open or create documents. Use `request_project_folder` when the user authorizes work on a project. If the model is missing from the scoped inventory and its file is in one of the session's approved folders, open it by path. Use structured tools for self-contained models. This mode disables submitted Python, new FreeCAD expressions and spreadsheet formulas, and models with cross-document links.

When recovery is enabled, each named session writes checkpoints to
`.freecad-mcp-recovery` inside its selected working folder. Shared mode uses
the configured `recovery_directory`.

### Session enrollment

If the client lists only `request_agent_session`, it is connected with a session request token. This credential works only for enrollment in separate-session mode. Call the tool with an agent `label` and a short `reason`. If the user has authorized a project, include its absolute folder `path` so FreeCAD can approve the session and folder together.

After FreeCAD approves, use `result._meta["org.freecad-mcp/sessionToken"]` as the bearer for model calls. For legacy transport, close the enrollment connection using its request credential and initialize a new session with the issued credential. The agent session starts temporary. The result includes `projectRoot` and `projectFolders` if the operator granted a folder. If the client cannot use result metadata or switch credentials, the operator can create a session and copy its token in **Manage Agent Sessions…**.

Only one enrollment approval can be pending. If a retry reports `session_exists`, ask the operator to verify the intended session in **Manage Agent Sessions…** before copying its token or revoking it. Choose a different name for a new request. Legacy enrollment transports use a separate pool of four transport slots and one tool call reservation.

If enrollment reports `project_folder_outside_allowed_roots`, ask the operator to choose a folder within **Allowed roots** or update that setting in FreeCAD. For `enrollment_folder_unavailable`, check that the requested folder exists and FreeCAD can access it before retrying `request_agent_session`. The refusal leaves canonical folder paths private.

## Tasks and cancellation

The server can detach `measure`, `export`, `run_fem`, and `run_script` when the client declares Tasks support.

1. Read the returned task ID.
2. Poll `tasks/get` at the advertised interval.
3. Treat only a terminal task result as completion.
4. Use `tasks/cancel` to request cooperative cancellation.

Use `tasks/update` to acknowledge a task. An export task that would overwrite a file waits for approval in FreeCAD. Use `tasks/cancel` to cancel the wait.

CalculiX can finish after cancellation and load its results while the solve scope and scratch directory remain valid. The result records `cancellation_requested`. Cancellation and deadline expiry do not stop a `run_script` call that already started.

The store allows 32 active tasks. It retains at most 1024 records for one hour and advertises a 500 ms poll interval.

## Resources and subscriptions

Use `resources/list` to discover `freecad://documents`. Use `resources/read` to get the live document inventory.

Use `subscriptions/listen` for acknowledged events, document-resource changes, same-principal task updates, and tool-list changes (`"toolsListChanged": true`). Toggling `allow_scripts` publishes `notifications/tools/list_changed` to streams that requested the filter. Prompt-list and resource-list changed filters are not honored.

The server allows 32 active subscriptions. Each queue allows 256 events and 4 MiB. One event can be at most 1 MiB.

## Limits and deadlines

The transport allows 64 HTTP connections and 32 active SSE streams. Request and response bodies can be at most 8 MiB.

The default tool deadline is 60 seconds. `measure` and `export` use 600 seconds. `run_fem` and `run_script` accept `timeout_s` from 1 through 3600 seconds.

The server allows 32 concurrent operations across blocking and detached calls. Do not use concurrency for dependent document mutations.

## GUI dispatch health

Call `discover_capabilities` without `refresh` to inspect health without using the GUI thread.

If `gui.state` is `busy`, wait before dependent GUI calls. If it is `stuck`, stop GUI-thread calls.

If a started GUI operation exceeds its deadline, the server reports `GUI_DISPATCH_STUCK` and rejects later GUI work.

Do not force-cancel a stuck GUI operation. Wait for it to finish. Restart FreeCAD only if health does not return.

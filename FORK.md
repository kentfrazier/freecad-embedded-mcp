# How this fork differs from upstream

The `hardened` branch is the maintained version of this fork. This comparison uses upstream **v2.0.1** at commit `3e43955`, also the head of upstream’s default `embedded-mcp` branch when this comparison was written. The fork’s `main` tracks upstream’s branch of the same name. [Upstream release](https://github.com/bradsjm/freecad-embedded-mcp/releases/tag/v2.0.1) · [Full code comparison](https://github.com/kentfrazier/freecad-embedded-mcp/compare/3e43955dddb2b26ac6a0e73b3d843915b8b896b7...hardened)

| Area | Upstream v2.0.1 | This fork’s `hardened` branch |
| --- | --- | --- |
| FreeCAD compatibility | FreeCAD 1.1.3 and later 1.1.x releases. | Adds stable FreeCAD 26.3.x. The toolbar’s status-bar hint also follows the Start/Stop action. |
| Local connections | Loopback connections use peer, Host, and Origin checks. The network listener requires a bearer token. | Loopback requests also require a generated bearer token. Network access remains opt-in and supports an IP allow-list. |
| Sensitive operations | The server uses MCP consent for sensitive file operations. Python execution is opt-in. | FreeCAD owns the approval prompts. Project grants cover eligible file operations within the tree. Discarding unsaved changes and running submitted Python still require individual approval. |
| File-backed properties | Structured model edits use FreeCAD’s native property setters. | Object and parameter tools refuse writes and expressions that would drive file I/O through protected properties. |
| Project folders | File access follows configured allowed roots and individual operation checks. | Operators can approve or revoke multiple directory trees and choose a working folder. An agent can request approval in FreeCAD. Recorded boundaries keep file tools and FEM scratch paths within scope when directory aliases change. |
| Agent sessions | Authenticated clients use the server’s shared access model. | Optional named sessions have independent credentials, folder grants, and document visibility. An operator can keep specific sessions across restarts. A distinct request token lets an agent ask FreeCAD for a temporary session and an optional initial folder. |

The add-on still runs inside FreeCAD and uses the same MCP endpoint by default. In the fork’s shared mode, copy the bearer from **Connection Details…**. For named sessions, use the credential for that session. Approved Python in shared mode runs with the FreeCAD user’s privileges. [Connection instructions](README.md#connecting-an-mcp-client) · [Session controls](README.md#give-agents-separate-sessions)

The agent skill includes the fork’s access and consent workflow. It guides agents to reuse an open document across turns and to request a project grant when the operator wants a directory tree managed together. [Install the skill](README.md#agent-skill)

## Upstream contribution

The goal is to contribute these changes upstream. The existing upstream issues describe the compatibility and hardening proposals. [FreeCAD 26.3](https://github.com/bradsjm/freecad-embedded-mcp/issues/3) · [Loopback authentication](https://github.com/bradsjm/freecad-embedded-mcp/issues/4) · [File-backed properties](https://github.com/bradsjm/freecad-embedded-mcp/issues/5) · [File-operation consent](https://github.com/bradsjm/freecad-embedded-mcp/issues/6) · [Python approval](https://github.com/bradsjm/freecad-embedded-mcp/issues/7)

The fork’s review stack describes the project and session work in dependency order. Start with shared folder grants, then session isolation, persistence, and enrollment. [Folder grants](https://github.com/kentfrazier/freecad-embedded-mcp/pull/1) · [Session isolation](https://github.com/kentfrazier/freecad-embedded-mcp/pull/2) · [Persistence](https://github.com/kentfrazier/freecad-embedded-mcp/pull/3) · [Enrollment](https://github.com/kentfrazier/freecad-embedded-mcp/pull/4)

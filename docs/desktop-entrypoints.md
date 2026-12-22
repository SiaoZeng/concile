# Opening Concile on desktop

Open Concile in a supported host or ask it to open Concile for the current project. Check the room title and project selector before sending a message. The selector shows the full path on hover and distinguishes folders whose last two path components match. To switch rooms, use the room list. Changing the project selector moves the current room to another workspace.

## What each host can display

| Host | Direct launch | From a chat |
| --- | --- | --- |
| ChatGPT / Codex Desktop | A sidebar app (`global`) or a tab in a conversation (`thread`) where the host exposes [OpenAI entrypoints](https://github.com/openai/mcp-extensions/blob/main/docs/spec.md#mcp-app-entrypoints) | Model calls keep the inline preference. Direct launches use the full view. |
| Claude Desktop with local stdio | [Anthropic excludes local servers](https://claude.com/docs/connectors/building/mcp-apps/entry-points#conditions-for-showing-an-app-on-the-artifacts-page) from Artifacts and sidebar pins. | Ask Claude to open Concile. Concile requests a [side panel](https://claude.com/docs/connectors/building/mcp-apps/display-modes). Claude may keep it inline, for example when the panel is occupied or the window is narrow. |
| Antigravity | The full-page sidebar tab and the auxiliary pane remain available through the Antigravity extension. | Ask Antigravity to open Concile for the current project. |

A [remote Claude connector](https://claude.com/docs/connectors/building/mcp-apps/entry-points) would need a qualifying account and a verified or custom connector. The local browser API serves Concile's own UI. Keep it local.

## Selecting a room

The [opener](../concile_server.py) resolves the room on the server. A direct launch supplies `{}` without a workspace or a Concile room ID. Opening another tab can therefore show the same room. Once a view opens, it polls by room ID.

| Arguments to `concile_open` | Selection |
| --- | --- |
| None | The most recently updated unarchived room across projects. If all rooms are archived, the most recent archived room opens. An empty store gets its first room. |
| `workspace` | The latest unarchived room for that existing absolute directory, after path resolution. If there is no match, Concile creates a room in that project. It preserves other projects' sessions and extra directories. |
| `room_id` | That exact room. Unknown IDs fail, including IDs of deleted rooms. |
| Both | An explicit workspace change for the named room. Pending runs, unresolved goals and active worktrees can block the change. A change clears prior provider sessions and extra directories. |

Pins affect the list order only. Opening a view sends no prompt. [Room selection](../concile/services/catalog.py) uses a [transactional recheck](../concile/event_log_rooms.py) when two tabs try to create the first room for a project at once. The text result includes the resolved room ID so a host that omits structured results can still load the correct room.

## Discovery and verification

[The tool descriptor](../concile/mcp_protocol.py) keeps `ui.resourceUri` and advertises `global` and `thread` under both `_meta["openai/ui"].entrypoints` and the [MCP Apps draft](https://github.com/modelcontextprotocol/ext-apps/blob/main/specification/draft/apps.mdx#entrypoints) key `_meta.ui.entrypoints`. Antigravity retains `global` and `aux_pane` under `com.google.antigravity/ui`. Only `concile_open` exposes these entrypoints.

The HTML returned by `resources/read` requests Claude's `fullscreen` display mode, which also covers its side panel. The UI advertises `inline` and `fullscreen` during initialization. It uses the full viewport in fullscreen and reserves space above a floating OpenAI composer when the host reports its bounds.

After an [update](INSTALLATION.md#updating-the-desktop-plugins), reconnect the host after the worker is idle so it can read the updated tool list and resource. A host decides where to show an entry. Direct MCP registration in `config.toml` may differ from an installed plugin. OpenAI's [local plugin guide](https://developers.openai.com/plugins/build/plugins#how-local-marketplaces-work) and [stdio example](https://github.com/openai/mcp-extensions/blob/main/plugins/bits-and-bolts/.mcp.json) describe the packaged route. Use the installed plugin folder with resolved paths for a separate test profile. Avoid registering the same server twice.

The [protocol](../tests/test_mcp_protocol.py), [room access](../tests/test_concile_room_access.py) and [embedded Chromium](../tests/test_concile_ui_redesign.py) tests exercise the server and the built view. Native menus and account rollout still need host-specific verification.

- [ ] Record the client version and installation method. On OpenAI Desktop check sidebar and thread launches independently.
- [ ] In Claude Desktop check a wide view, an occupied panel and a narrow view after opening from chat.
- [ ] In Antigravity open both the sidebar and the auxiliary pane.
- [ ] With two projects, verify the displayed room and project before sending, then verify that opening another tab leaves the first one on its original room.

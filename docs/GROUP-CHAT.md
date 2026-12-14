# Group chat in Concile 1.4

A turn is one agent reply. A conversation can contain many turns after a single user message. Group chat is the default for new rooms, including the first room. Existing and forked rooms retain their mode. Imported rooms still open in quarantine with manual replies and read-only access.

| Input | Who answers |
|---|---|
| Plain user message or leading `@all` | Each enabled seat once, in room order |
| User message starting with one or more exact handles | Those seats in the specified order |
| Agent reply starting with one exact peer handle | That peer once, after any speakers already waiting |
| Agent reply starting with `@user` | The human sees the message. It implies no approval, decision or further model call. |
| Any other agent reply | Everyone can read it. No new speaker is requested. |
| Invalid or disabled recipient | No fallback to all seats. Correct the address and resend. |

An address must come first, followed by message text. Handles are case-insensitive and may end in a comma or colon. Later mentions, indented code and quotations in agent replies do not request a turn. Write “I agree with @beta” to acknowledge. Starting with “@beta is right” would request another reply. The parser has no language-specific interpretation of intent.

The first round covers all initially selected seats. Each additional round calls one seat. Each call may incur provider charges. New group chats default to ∞ (stored as 0). Explicit peer requests can continue until the queue empties, you press Stop, or a permission, provider or other error ends the run. Repeated requests can incur repeated charges. For a fixed limit choose 1, 3, 6, 12, 30, 60 or 120 before sending. The setting persists in the room and applies to the next run. Existing rooms and forks keep their stored values. A limit notice means that another turn was requested but did not start. Review the last message and send a new request if needed.

```mermaid
flowchart TD
  U[User message] --> Q[Select initial speakers]
  Q --> A[Next speaker reads settled messages]
  A --> B[Save reply and delivery receipt]
  B --> C{Opening address}
  C -->|Peer| D[Queue peer once and retain all requests]
  C -->|Human or none| E{More speakers?}
  D --> E
  E -->|No| F[Idle]
  E -->|Yes| G{Allowed and in budget?}
  G -->|Yes| A
  G -->|No| H[Show reason and await new input]
  A -->|Stop or interruption| I[Preserve available checkpoint]
```

## Long work, permissions and recovery

- The current speaker can keep working. A user can add guidance for a waiting speaker. It is included with the prior settled replies. A long first turn delays subsequent speakers. Use manual parallel chat or `/discuss` for independent simultaneous answers. The timer and progress settings in [installation](INSTALLATION.md) still apply. An active tool can keep an ACP turn open.
- Invitations are public. The next turn receives the corresponding stored messages in full after secret filtering, including beyond the normal history window. Other history remains incremental. A provider can still reject input beyond its own limit.
- A peer cannot enlist a seat with a higher level of access than the initial selection. Target identity, enabled state, workspace and effective policy are rechecked. A permission request still belongs to the human. Group chat reads existing work as evidence and never creates work from control footers.
- Stop prevents automatic follow-ups. A newer conversation supersedes pending handoffs. A reconnect to a live worker reads its state. After a worker crash, the worker reconciles orphaned claims and preserves available partial output. It does not replay an interrupted action. Verify external results before continuing explicitly.
- For one round without automatic peer calls choose Manual. Consensus and Complete remain available for explicit use. Slash commands, workflows, goals, scheduled runs and isolated status checks retain their own routing rules.

## Verification and rollback

[Production tests](../tests/test_group_chat.py) cover routing, rights, failure, cost bounds, queued guidance, abrupt process loss and delivery beyond 100,000 characters. [Browser tests](../tests/test_concile_ui_group_chat.py) cover preview, dispatch, reload and failed sends. The [earlier experiment](GRUPPENCHAT-PROTOTYP-2026-12-15.md) records the motivation and its limitations. The live comparison now uses the production group dispatcher.

A room can switch to Manual immediately for future messages. To roll back the release, wait until the worker is idle, stop it, restore the prior runtime and plugin together, then verify the worker version. No database schema change is required. Earlier versions treat the unrecognized group setting as off.

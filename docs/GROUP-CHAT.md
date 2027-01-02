# Conversation modes in Concile

Select the mode above the conversation. **Providers → Room settings** controls the room design and whether seats write in parallel or serially. Changing the design or switching between Chat and Split preserves the draft and leaves the conversation mode unchanged.

New rooms, including the first room, start in **Auto: Until Done** with ∞. A turn is one agent reply. One message can lead to several rounds and several paid calls. Review the selected agents, their effective access and the limit before sending. Existing and forked rooms keep their settings. Imported rooms open in quarantine with manual replies and read-only access.

| Mode | What starts another round? | When does it end? |
|---|---|---|
| Auto: Until Done | An agent signals that it can continue, or requests another participant. An agent can work alone across rounds without using `@`. | All participants finish and no handoffs remain. Human input, lack of progress or a failure can pause the run. |
| Group chat | An agent starts a reply with one exact peer address. | The speaker queue empties. That can happen after one round at ∞. |
| Manual | Another user message. | After one round. |

**Next run** sets a maximum of 3, 6, 12, 30, 60 or 120 rounds. Choose ∞ to remove that limit. Group chat also offers 1. Manual hides the selector. Older custom limits and the current mode in saved Consensus rooms remain visible. After switching away from Consensus, the composer offers the three modes above.

The room shares the mode, round limit and execution order across clients. If another window changes the mode, limit or Group chat execution order before a send, review the updated selection and resend the preserved draft. A new limit applies to the next run. Changing mode can prevent further automatic turns in a running conversation. Use Stop to interrupt a running speaker.

## Auto: Until Done

Suppose you ask one agent to check an export. It can inspect the output, request another turn to compare the result against the source, then finish. It can also address a peer with “@editor Check the audio at frame 75”. You do not need to send a separate “continue” between these steps. A plain answer without a continuation signal or a direct request finishes that speaker. A human question pauses the run for your response.

```mermaid
flowchart TD
  A[Send a message] --> B[Selected agents answer]
  B --> C{Human input needed?}
  C -->|Yes| D[Show the question and wait for a reply]
  D --> A
  C -->|No| E{All done and no handoffs pending?}
  E -->|Yes| F[End conversation]
  E -->|No| G{Another turn ready?}
  G -->|No| H[Wait for an active speaker]
  H --> C
  G -->|Yes| I{Allowed, making progress and within limit?}
  I -->|Yes| B
  I -->|No| J[Pause and show reason]
  B -->|Stop or failure| K[Preserve available output]
```

A peer request such as “@editor Please confirm the frame rate” goes to the editor. An explicit request for a human decision takes priority. Once the editor finishes, an opening address can pass a new question back. A plain acknowledgment closes that part of the conversation. New evidence in the response can sustain a review without local file edits. Repeated requests and changing only a round counter can pause it. A different answer alone cannot start another round.

**Discuss together.** Use `/discuss` or the Discuss button to collect independent replies in parallel. The next round starts only after everyone in this round has finished. A slow reply is available to the next speakers even if a faster participant already requested another step. A request for your decision pauses the session before that step. The barrier applies throughout this discussion and leaves your selected round limit, including ∞, unchanged. Ordinary parallel Auto chat can still advance independent work while another participant is busy. [Discussion tests](../tests/test_discussion_rounds.py) cover both finish orders.

**Acknowledge a peer.** In Auto chat, a short standalone thank-you such as “@editor Thanks!” or “@editor Danke, passt.” stays in the transcript without starting another turn. Adding a request or an explicit destination in the status line still addresses the peer. A leading name followed by a real assignment still works when the sender marks its own work done. These rules only affect agent replies. Your own opening address always selects the intended recipient.

**Reply** on a pause focuses the composer. It leaves the draft intact. Select the recipient and use **Send** when ready. This is a new message in the room.

## Group chat

In the agent settings choose how the first round runs. The composer previews the selection when several agents will reply.

- **Parallel** starts the chosen agents together as capacity allows. Each sees the question without any of the other replies from that round. A request from one agent to another is queued for a separate turn after all the replies arrive. Requests are processed in the order you selected the speakers, regardless of completion time.
- **Serial** runs the speakers in order. A later speaker sees earlier replies and can answer an earlier request in its scheduled turn. Use this for dependent work or edits to the same files. A shared workspace does not isolate concurrent edits by peers.

For example, if Alex asks Bea for a review in a two-person broadcast, Parallel requires a second round for Bea to see that request. With a limit of 1, the request stops at the limit. In Serial, if Alex speaks first, Bea can review in round one. A direct message to Bea starts only Bea in either setting.

Each room has one queue for new Group chat messages. If you send a broadcast while an agent is working, the current round finishes with its selected speakers. Concile then takes your next message in arrival order, ahead of any further automatic handoffs from the previous message. A waiting message holds no workspace or agent lease. The composer previews this even when the recipient is free but a different agent is speaking.

Existing targeted guidance still goes to the waiting speaker, and a supported live steer can reach an active speaker. The preview distinguishes these actions from starting another round. If you stop a whole request before any speaker starts, the transcript keeps the question and notes, and subsequent prompts omit those instructions. Stopping one speaker leaves the other selected speakers queued. Each room has its own queue. The workspace protection still applies across rooms sharing the same folder.

| Input | Who answers |
|---|---|
| Plain user message or leading `@all` | Each enabled seat once, using the selected execution order |
| User message starting with one or more exact handles | Only those seats, in parallel or in the specified sequence |
| Agent reply starting with one exact peer handle | That peer once, after any speakers already waiting |
| Agent reply starting with `@user` | The human sees the message. It implies no approval, decision or further model call. |
| Any other agent reply | Everyone can read it. No new speaker is requested. |
| Invalid or disabled recipient | No fallback to all seats. Correct the address and resend. |

An address must come first, followed by message text. Handles are case-insensitive and may end in a comma or colon. Later mentions, indented code and quotations in agent replies do not request a turn. A short [list of standalone courtesies](../concile/turns/group.py) also ends the exchange. For other acknowledgments write “I agree with @beta”. Starting with “@beta is right” would request another reply.

The first round covers all initially selected seats. Each additional round calls one seat. Each call may incur provider charges. Explicit peer requests can continue until the queue empties, you press Stop, or a permission, provider or other error ends the run. Repeated requests can incur repeated charges. For a fixed limit choose 1, 3, 6, 12, 30, 60 or 120 before sending. The setting persists in the room and applies to the next run. A limit notice means that another turn was requested but did not start. Review the last message and send a new request if needed.

```mermaid
flowchart TD
  U[New group request] --> Q[Enter the room queue]
  Q -->|Withdrawn| X[Keep transcript only]
  Q -->|Previous round finished| A{Room setting}
  A -->|Parallel| B[Start selected agents on the same question]
  A -->|Serial| C[Pass earlier replies to each next speaker]
  B --> D[Wait for selected speakers to finish]
  C --> D
  D --> E{New user message waiting?}
  E -->|Yes| Q
  E -->|No| F{Undelivered peer request?}
  F -->|No| G[Idle]
  F -->|Yes| H{Allowed and within limit?}
  H -->|Yes| I[One addressed agent replies]
  I --> D
  H -->|No| J[Show reason and await new input]
  D -->|Stop or failure| K[Preserve available output]
```

## Long tasks, permissions and recovery

- In Serial a long first turn delays the next speaker. In Parallel other opening speakers can work while it runs. Both settings wait for the round to finish before starting a new message or a peer follow-up. Active tools can keep a provider turn open. See [installation](INSTALLATION.md).
- In Group chat, invitations are public. The next turn receives the corresponding stored messages in full after secret filtering, including beyond the normal history window. Other history remains incremental. A provider can still reject input beyond its own limit.
- A Group chat peer cannot enlist a seat with higher access than the initial selection. Target identity, enabled state, workspace and effective policy are rechecked. A permission request still belongs to the human.
- Stop prevents automatic follow-ups. It may leave an external process running. Verify its status and any output before requesting another attempt. A reconnect to a live worker reads its state. After a worker crash the worker reconciles orphaned claims and preserves available partial output. It does not replay an interrupted action.
- If an external process finishes after the conversation ends, send a message with its existing reference. For example, “Check the existing export for revision 42. Do not start another export.” External completion alone does not prompt a model.
- Slash commands, workflows, goals and scheduled runs keep their own routing rules.

### A Codex thread is open elsewhere

If another client holds the thread, Concile can continue ordinary chat in a native copy through the last verified turn. The room keeps its delivery receipts and identifies the change in the transcript. The original stays with its owner. If the histories differ, a native goal exists or the provider cannot verify the copy, review the latest turn in the other client. Release the original thread there before sending another request. Never remove a live writer lock.

## After upgrading from 1.4

Older Work entries are available in **Work archive** under provider settings in rooms that contain records. Opening the archive uses no model credits. The recorded state is historical. It cannot grant permission, start another agent or prevent the current conversation from finishing. Old Work pauses remain visible in history. Send your next message in the same room to resume the conversation. Previously authorized one-off checks remain separate.

## Verification and rollback

[Auto tests](../tests/test_auto_chat.py) cover continuation and direct handoffs. [Group tests](../tests/test_group_chat.py) cover routing, rights, failure, Stop and delivery. [Browser tests](../tests/test_concile_ui_group_chat.py) cover the preview, settings and recovery. [Archive tests](../tests/test_work_archive.py) check retrieval and stale clients.

Choose Manual immediately to limit future messages to one round. For a software rollback, wait for the worker to go idle, back up the database, stop the worker and restore the previous runtime and plugin together. Verify the version and reopen the client. Version 1.5 uses the same database schema as 1.4.2. An older client can apply its earlier Work rules to stored entries again.

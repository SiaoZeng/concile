# Continuing a chat after a Codex error

If the provider connection fails, check its availability before sending a new
message. A failed turn may already contain the original question. Continue in
the same room. If the new message is still queued for another participant,
let that participant finish before deciding whether to send more instructions.

## What the status means

- **Checking the thread** means Concile is verifying the previous delivery and
  the current state. No new input has been sent yet.
- **Message not sent** means Concile could not establish that the thread was
  safe to use. The question stays in the room. Check for active work or goals.
- **Turn not confirmed** means the app-server response was missing or ambiguous.
  Check the thread before sending again. Concile does not replay this input.

Codex can retain [a system error until the next turn](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/app-server/src/thread_status.rs#L613-L639)
even after a turn ends. Repeated reads alone cannot clear it. A generic
conversion to idle could allow automatic compaction or let a second start
[steer an existing turn](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/app-server/tests/suite/v2/turn_start.rs#L657-L767).

## When a new input is allowed

Only an explicit plain chat question on its first delivery attempt is eligible.
This excludes scheduled sends, automatic follow-ups, attachments, commands,
workflows and goals. The old question must have a confirmed delivery for the
same room, participant, thread and failed turn. The new question must be in
the current projection. Other previously unsent room events may accompany it.

The adapter compares two complete histories on the same connection. Both
must identify the same thread and the same ordered sequence of distinct,
terminal turns ending in a failure. The adapter requires an explicit absence
of a goal, checks outstanding requests and conflicting activity, and holds
the admission reservation through the start acknowledgment. Session and seat
leases protect the writer. The normal pre-send journal, Stop checks and
delivery receipt still apply. Other threads on the shared connection continue.

The app-server has no atomic idle precondition on `turn/start`. These checks
depend on exclusive session ownership. An independent writer outside those
controls cannot be made safe by polling. Do not run another writer on that
native thread. A new connection, a fork and a replay are unnecessary here.

## Verification

The worker records `thread_recovery` with fixed categories for the decision,
without prompts or native IDs. The orchestration, race and delivery tests
run with the normal suite. The following opt-in test uses the installed
Codex app-server, a temporary home and a loopback Responses fixture. It
requires no real model, credentials or existing room.

```sh
uv run --python 3.9 --no-project --with pytest pytest --run-live tests/test_codex_error_recovery_cli.py -q
```

The test checks that one failed turn and one new successful turn share a
thread and connection, with exactly one copy of each user input in context.

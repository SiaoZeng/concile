"""Only an explicit, undelivered chat question may recover a failed provider turn."""

from types import SimpleNamespace

import pytest

from concile.codex_adapter import CodexAdapter, CodexTurnError
from concile.dispatch_models import SendRequest
from concile.event_log import EventLog
from concile.orchestrator import ConcileOrchestrator
from concile.providers.base import SeatRef, TurnInput
from concile.providers.retry import Retry
from concile.turns.seat_turn import SeatTurn


@pytest.fixture
def chat(tmp_path, monkeypatch):
    log = EventLog(tmp_path / "recovery.db")
    orch = ConcileOrchestrator(log, codex=CodexAdapter(codex_bin="/bin/false"))
    try:
        seat = {"handle": "astra", "provider": "codex", "label": "Astra", "model": "gpt-6.3-astra",
                "access_mode": "full-access", "effort": "medium", "enabled": True}
        rid = log.create_room(title="Chat", workspace_path=str(tmp_path), seat_configs=[seat],
                              default_access_mode="full-access", auto_max_rounds=3)["room_id"]

        def send(prompt, run=None, **options):
            if run is not None:
                monkeypatch.setattr(orch.codex, "run_turn", run)
            return orch.send_message(SendRequest(room_id=rid, prompt=prompt, wait_seconds=5, **options))["run"]

        yield log, rid, send, orch
    finally:
        orch.close()
        log.close()


def _answer(status="done"):
    return {"response": f'Work done.\n[CONCILE_STATUS status={status} reason="step"]',
            "thread_id": "thread", "transport": "codex_app_server_stdio"}


def test_new_message_after_failed_turn_preserves_delivery_and_only_enables_root_wave(chat):
    log, rid, send, _ = chat
    calls = []

    def run(prompt, **kw):
        calls.append((kw.get("allow_error_recovery", False), kw["thread_id"], prompt))
        kw["on_session_bound"]("thread", "codex_app_server_stdio")
        kw["on_mutating_send"]("turn/start")
        kw["on_context_delivered"]()
        if len(calls) == 1:
            raise CodexTurnError("Failure after acceptance", thread_id="thread", turn_id="t1")
        return _answer("continue" if len(calls) == 2 else "done")

    assert send("initial-projection", run)["status"] == "error"
    assert send("fresh-projection", run, auto_mode="complete")["status"] == "completed"
    assert [enabled for enabled, _, _ in calls] == [False, True, False]
    assert calls[1][1] == "thread"
    assert "initial-projection" not in calls[1][2] and calls[1][2].count("fresh-projection") == 1
    assert log.get_seat_session(rid, "astra")["external_thread_id"] == "thread"


@pytest.mark.parametrize("prompt, options", [
    ("scheduled", {"scheduled_limits": {}, "explicit_targets": ["astra"]}),
    ("/compact", {}),
    ("", {"mode": "discuss"}),
])
def test_non_chat_requests_never_authorize_recovery(chat, prompt, options):
    log, rid, send, _ = chat
    log.upsert_seat_session(rid, "astra", external_thread_id="thread", transport="codex_app_server_stdio")
    flags = []

    def run(prompt, **kw):
        flags.append(kw.get("allow_error_recovery", False))
        return _answer()

    send(prompt, run, **options)
    assert flags == [False]


def test_only_projected_question_can_authorize_recovery(chat, monkeypatch):
    log, rid, send, _ = chat
    log.upsert_seat_session(rid, "astra", external_thread_id="thread", transport="codex_app_server_stdio")
    project = log.build_projection
    flags = []

    def without_question(*args, **kwargs):
        return {**project(*args, **kwargs), "projected_seqs": [], "text": "Only peer context"}

    def run(prompt, **kw):
        flags.append(kw.get("allow_error_recovery", False))
        return _answer()

    monkeypatch.setattr(log, "build_projection", without_question)
    send("excluded input", run)
    assert flags == [False]


def test_session_cancellation_guard_is_not_a_send_fence(chat):
    _, rid, _, orch = chat
    session = orch.instances.instance("codex").open_session(SeatRef(rid, "astra"))
    turn = TurnInput(room_id=rid, seat="astra", run_id="run", run_key="run", prompt="input",
                     workspace_path="", access_mode="full-access", native_session_id="thread",
                     extras={"allow_error_recovery": True, "confirm_failed_turn": lambda turn_id: True})
    assert not session._turn_kwargs(turn).get("allow_error_recovery")


def test_retry_does_not_inherit_new_input_authorization(chat, monkeypatch):
    log, rid, send, _ = chat
    log.upsert_seat_session(rid, "astra", external_thread_id="thread", transport="codex_app_server_stdio")
    flags = []

    def run(prompt, **kw):
        flags.append(kw.get("allow_error_recovery", False))
        if len(flags) == 1:
            raise CodexTurnError("Pre-send error")
        return _answer()

    monkeypatch.setattr(SeatTurn, "_retry_decision", lambda self, exc, n: Retry(0, 2, "provider_error") if n == 1 else None)
    assert send("new request", run)["status"] == "completed"
    assert flags == [True, False]


@pytest.mark.parametrize("lost", ["seat", "workspace", "session"])
def test_recovery_rechecks_fences_at_send(chat, lost):
    log, rid, send, _ = chat
    log.upsert_seat_session(rid, "astra", external_thread_id="thread", transport="codex_app_server_stdio")
    changed, sent = [], []

    def run(prompt, **kw):
        assert kw.get("allow_error_recovery")
        kw["on_session_bound"]("thread", "codex_app_server_stdio")
        with log._write() as conn:
            changed.append(conn.execute("UPDATE seat_leases SET generation=generation+1 "
                                        "WHERE lease_key LIKE ? AND run_id=?", (lost + ":%", kw["run_id"])).rowcount)
        kw["on_mutating_send"]("turn/start")
        sent.append(prompt)
        return _answer()

    assert send("new request", run)["status"] == "error"
    assert changed == [1] and not sent


@pytest.fixture
def failed_room(chat, monkeypatch):
    log, rid, send, orch = chat
    client = orch.codex._client
    methods, inputs = [], []
    state = SimpleNamespace(lose_ack=False)
    failed = {"id": "first", "status": "failed", "error": {"message": "Provider rejected request"}}

    def rpc(method, params, *, timeout, on_response, key=None):
        methods.append(method)
        if method == "thread/start":
            return {"thread": {"id": "thread", "status": {"type": "idle"}, "turns": []}}
        assert params["threadId"] == "thread"
        if method in ("thread/resume", "thread/read"):
            return {"thread": {"id": "thread", "status": {"type": "systemError"}, "historyMode": "paginated"}}
        if method == "thread/turns/list":
            return {"data": [failed], "nextCursor": None}
        if method == "thread/goal/get":
            assert key == "thread"
            return {"goal": None}
        assert method == "turn/start"
        inputs.append(params["input"][0]["text"])
        if state.lose_ack:
            raise TimeoutError("Lost ACK")
        final = failed if len(inputs) == 1 else {
            "id": "second", "status": "completed", "items": [{"type": "agentMessage", "text": "Done."}]}
        ack = {"turn": {"id": final["id"], "status": "inProgress"}}
        on_response(ack, None)
        client._handle_notification("turn/started", {"threadId": "thread", **ack})
        client._handle_notification("turn/completed", {"threadId": "thread", "turn": final})
        return ack

    connection = SimpleNamespace(is_alive=lambda: True, request=rpc, close=lambda: None)
    monkeypatch.setattr(client, "_conn", connection)
    monkeypatch.setattr(client, "_transport_name", "codex_app_server_stdio")
    first = send("first-message")
    assert first["status"] == "error"
    assert methods == ["thread/start", "turn/start"]
    methods.clear()
    return SimpleNamespace(log=log, rid=rid, send=send, client=client, first=first, methods=methods,
                           inputs=inputs, state=state)


def test_recovery_from_room_to_rpc_retains_session_and_sends_only_new_projection(failed_room):
    room = failed_room
    log, rid, send, inputs, methods = room.log, room.rid, room.send, room.inputs, room.methods
    assert send("second-message")["status"] == "completed"
    assert methods == ["thread/resume", "thread/turns/list", "thread/read", "thread/turns/list",
                       "thread/goal/get", "turn/start"]
    assert len(inputs) == 2 and "first-message" not in inputs[1] and inputs[1].count("second-message") == 1
    events = log.list_events(rid)
    first, second = [e["seq"] for e in events if e["kind"] == "question"]
    delivered = next(e["metadata"]["delivered_seqs"] for e in events if e["kind"] == "proposal")
    assert second in delivered and first not in delivered
    assert log.get_seat_session(rid, "astra")["external_thread_id"] == "thread"


def test_recovery_looks_past_unsent_followup_and_keeps_queued_note(failed_room, monkeypatch):
    room = failed_room
    original = SeatTurn._on_mutating_send

    def change_owner(self, method):
        original(self, method)
        room.client._turns_by_thread["thread"].recovery_changed = True

    with monkeypatch.context() as patch:
        patch.setattr(SeatTurn, "_on_mutating_send", change_owner)
        held = room.send("held-message")
    assert held["status"] == "error" and len(room.inputs) == 1
    seat = held["seat_states"]["astra"]
    assert seat["outcome_unknown"] and not seat.get("turn_id") and not seat.get("mutating_sent")
    note = room.log.append_event(
        room.rid, author_seat="user", kind="system_note", content="[Queued-Note → @astra] extra-guidance",
        target_seats=["astra"], metadata={"queued_guidance": True, "target_run_id": held["run_id"],
                                         "seat_handles": ["astra"], "note_body": "extra-guidance"})
    assert room.send("fresh-message")["status"] == "completed"
    assert len(room.inputs) == 2
    assert "first-message" not in room.inputs[1]
    assert all(room.inputs[1].count(text) == 1 for text in ("held-message", "extra-guidance", "fresh-message"))
    events = room.log.list_events(room.rid)
    delivered = next(e["metadata"]["delivered_seqs"] for e in events if e["kind"] == "proposal")
    assert note["seq"] in delivered


def test_lost_ack_without_turn_id_blocks_replay_of_ambiguous_message(failed_room):
    room = failed_room
    room.state.lose_ack = True
    lost = room.send("ambiguous-message")
    assert lost["status"] == "error" and len(room.inputs) == 2
    seat = lost["seat_states"]["astra"]
    assert seat["outcome_unknown"] and seat["mutating_sent"] and not seat.get("turn_id")
    room.state.lose_ack = False
    assert room.send("next-message")["status"] == "error"
    assert len(room.inputs) == 2


@pytest.mark.parametrize("case", ["missing_receipt", "unknown", "status", "thread", "turn", "duplicate", "newer"])
def test_recovery_needs_exact_confirmed_failure(failed_room, case):
    room = failed_room
    with room.log._write() as conn:
        if case == "missing_receipt":
            conn.execute("UPDATE seat_sessions SET last_projected_seq=0, delivered_seqs_json='[]'")
        elif case in ("duplicate", "newer"):
            conn.execute(
                """INSERT INTO runs (room_id, round_id, run_id, mode, status, created_at, seat_states_json)
                   SELECT room_id, round_id, 'later', mode, status, created_at + 1,
                          json_set(seat_states_json, '$.astra.turn_id', ?) FROM runs WHERE run_id=?""",
                ("first" if case == "duplicate" else "different", room.first["run_id"]))
        else:
            field, value = {"unknown": ("outcome_unknown", 1), "status": ("status", "completed"),
                            "thread": ("thread_id", "other-thread"), "turn": ("turn_id", "other-turn")}[case]
            conn.execute("UPDATE runs SET seat_states_json=json_set(seat_states_json, ?, ?) WHERE run_id=?",
                         ("$.astra." + field, value, room.first["run_id"]))
    assert room.send("next-message")["status"] == "error"
    assert room.methods == ["thread/resume", "thread/turns/list"]
    assert len(room.inputs) == 1


def test_sparse_receipt_also_proves_delivery(failed_room):
    room = failed_room
    seq = next(e["seq"] for e in room.log.list_events(room.rid) if e["kind"] == "question")
    with room.log._write() as conn:
        conn.execute("UPDATE seat_sessions SET last_projected_seq=0, delivered_seqs_json=json_array(?)", (seq,))
    assert room.send("next-message")["status"] == "completed"
    assert len(room.inputs) == 2 and "first-message" not in room.inputs[1]

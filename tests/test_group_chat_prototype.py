"""Isolated routing probes. No provider binaries or user data."""
import json

import pytest

from scripts.group_chat import Chat, RoutingError, recipients


@pytest.mark.parametrize("text", ["@unknown Hi", "@codex @missing Hi", "@code hello", "@all hello",
                                  "@codex@claude Hello", "@codex", "@codex @user hello"])
def test_never_guess_a_recipient_or_expand_a_bad_address(text):
    with pytest.raises(RoutingError):
        recipients("user", text, ("codex", "claude"))


@pytest.mark.parametrize("text", ["See @claude?", "person@claude.test", "> @claude check",
                                  "```\n@claude check\n```", "    @claude example", "Done.",
                                  "[CONCILE_STATUS status=handoff to=@claude]"])
def test_public_agent_message_is_visible_without_automatic_reply(text):
    assert recipients("codex", text, ("codex", "claude")) == ()


def test_only_first_line_prefix_and_exact_peer_names_route():
    room = ("gpt-6.3-astra", "claude")
    assert recipients("user", "Topic about @claude", room) == room
    assert recipients("user", "@GPT-6.3-astra, @claude: check", room) == room
    assert recipients("claude", "@gpt-6.3-astra check @other", room) == room[:1]
    assert recipients("claude", "@user Need approval", room) == ("user",)
    with pytest.raises(RoutingError):
        recipients("claude", "@claude again", room)


def test_final_reply_keeps_evidence_but_does_not_prompt_another_ack():
    proof = "  start\n" + 'a"\\b' * 30000 + "\nsha=FA43\n"
    calls = []

    def invoke(who, prompt):
        calls.append(who)
        if who == "alpha":
            return "@beta Verify this\n" + proof
        assert proof in json.loads(prompt.split("\n")[-1])["text"]
        return "@user Verified"

    chat = Chat(("alpha", "beta"), invoke)
    assert chat.send("@alpha review") == "idle"
    assert calls == ["alpha", "beta"]
    assert [m["author"] for m in chat.messages] == ["user", "alpha", "beta"]


def test_group_turns_are_sequential_and_a_pending_address_is_served_once():
    calls = []

    def invoke(who, prompt):
        calls.append(who)
        if who == "a":
            return "@b Check revision seven"
        assert "revision seven" in prompt
        return "Verified"

    chat = Chat(("a", "b"), invoke)
    assert chat.send("Compare") == "idle"
    assert calls == ["a", "b"]


def test_agents_can_hold_a_conversation_without_another_user_message():
    replies = ["@beta Please check X", "@alpha X fails. Try Y", "@beta Check Y", "Y succeeds"]
    chat = Chat(("alpha", "beta"), lambda *_: replies.pop(0))
    assert chat.send("@alpha Solve", limit=4) == "idle"
    assert [m["author"] for m in chat.messages] == ["user", "alpha", "beta", "alpha", "beta"]


def test_user_address_does_not_cancel_another_speakers_existing_turn():
    with pytest.raises(RoutingError):
        recipients("a", "@b @c check", ("a", "b", "c"))
    chat = Chat(("a", "b"), lambda who, _: "@user Which format?" if who == "a" else "Ready")
    assert chat.send("Prepare") == "idle"
    assert [m["author"] for m in chat.messages] == ["user", "a", "b"]


@pytest.mark.parametrize("reply", ["@user Confirmed, 323.", "@user Which format?"])
def test_addressing_a_person_makes_no_claim_about_work_or_approval(reply):
    chat = Chat(("a", "b"), lambda *_: reply)
    assert chat.send("@a Check") == "idle"
    assert chat.messages[-1]["text"] == reply
    assert len(chat.messages) == 2


def test_bad_target_and_cycle_stop_without_more_billed_calls():
    chat = Chat(("a", "b"), lambda who, prompt: "@missing help")
    assert chat.send("@a check") == "invalid_target"
    assert len(chat.messages) == 2
    chat = Chat(("a", "b"), lambda who, prompt: "@b next" if who == "a" else "@a next")
    assert chat.send("@a check", limit=3) == "limit"
    assert len(chat.messages) == 4


def test_a_single_turn_at_a_time_does_not_bound_a_chain_of_direct_addresses():
    def reply(author, prompt):
        return "@beta Please check" if author == "alpha" else "@alpha Check again"

    chat = Chat(("alpha", "beta"), reply)
    assert chat.send("@alpha Hallo", limit=4) == "limit"
    assert [r["author"] for r in chat.messages] == ["user", "alpha", "beta", "alpha", "beta"]
    chat = Chat(("alpha", "beta"), lambda *_: "Danke, @beta.")
    assert chat.send("@alpha Hallo") == "idle"
    assert len(chat.messages) == 2


def test_scope_and_current_user_message_are_preserved_across_three_turns():
    calls = []

    def reply(who, prompt):
        calls.append((who, prompt))
        return "First public answer" if who == "a" else "OK"

    chat = Chat(("a", "b"), reply)
    with pytest.raises(RoutingError):
        chat.send("  @misspelled Do not send")
    assert not calls and not chat.messages
    chat.send("  @a One")
    chat.send("@b Two")
    assert [who for who, _ in calls] == ["a", "b"]
    assert "First public answer" in calls[1][1] and "Do not send" not in calls[1][1]
    assert "Only the FIRST word" in calls[0][1]


def test_single_seat_and_budget_smaller_than_broadcast():
    chat = Chat(("a",), lambda *_: "OK")
    assert chat.send("One") == "idle"
    chat = Chat(("a", "b"), lambda *_: pytest.fail("partial broadcast"))
    assert chat.send("Both", limit=1) == "limit"


def test_comparison_uses_the_real_coordinator_and_never_calls_live_providers():
    from scripts.live_group_chat import baseline, CASES
    prompts = []

    def reply(prompt):
        prompts.append(prompt)
        return "8 Sekunden.\n[CONCILE_STATUS status=done]"

    messages, stop = baseline(CASES["public"], reply)
    assert stop == "quorum_done"
    assert len(prompts) == 2 and all("CONCILE_STATUS" in p for p in prompts)
    assert {m["author"] for m in messages} == {"user", "alpha", "beta"}

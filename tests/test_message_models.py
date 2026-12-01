"""Messages come back from ouro-py as models; the agent works on plain rows."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from ouro.models import Message, Page

from ouro_agents.cli.conversations import list_messages
from ouro_agents.cli.widgets.transcript import message_text
from ouro_agents.publisher import OuroReplyPublisher
from ouro_agents.utils.conversation import (
    load_conversation_turns_from_db,
    message_row,
    resolve_conversation_turns,
)
from tests.sdk_models import uid

AGENT, HUMAN, CONV = uid("agent"), uid("human"), uid("conv")


def row(name: str, user: str, **fields):
    return {
        "id": uid(name),
        "conversation_id": CONV,
        "user_id": user,
        "type": "message",
        "text": "",
        "seq": 0,
        "turn_id": uid(f"turn-{name}"),
        "metadata": {},
        # As pydantic spells it; the backend sends the same instant with milliseconds.
        "created_at": "2026-12-01T19:35:56.869000Z",
        # A field this ouro-py doesn't know about yet.
        "added_later": {"a": 1},
        **fields,
    }


ROWS = [
    row("q", HUMAN, text="Hello"),
    row("r", AGENT, type="reasoning", text="hm", turn_id=uid("turn-a")),
    row(
        "t",
        AGENT,
        type="tool_call",
        seq=1,
        turn_id=uid("turn-a"),
        json={"name": "search", "arguments": {"q": "x"}, "result": "3"},
    ),
    row(
        "a",
        AGENT,
        seq=2,
        turn_id=uid("turn-a"),
        text="Three.",
        metadata={"turn_final": True},
        json={"type": "doc", "content": []},
    ),
    row("now", HUMAN, text="And now?"),
    row("no-turn", HUMAN, text="Old row", turn_id=None),
]


def models():
    return [Message.model_validate(r) for r in ROWS]


def _fetching():
    page = Page[Message].model_validate({"data": models(), "hasMore": False})
    return patch("ouro.resources.conversations.Messages.list", return_value=page)


def test_row_is_exactly_what_the_backend_sent():
    for sent, model in zip(ROWS, models()):
        assert message_row(model) == sent


def test_row_passes_dicts_through():
    assert message_row(ROWS[0]) is ROWS[0]


def test_history_from_models_matches_history_from_rows():
    from ouro_agents.utils.conversation import messages_to_turns

    assert messages_to_turns(models(), agent_user_id=AGENT) == messages_to_turns(
        ROWS, agent_user_id=AGENT
    )


def test_history_loads_from_the_platform():
    with _fetching():
        turns = load_conversation_turns_from_db(
            MagicMock(), CONV, agent_user_id=AGENT, exclude_turn_ids={uid("turn-now")}
        )
    assert [(t["role"], t["content"]) for t in turns] == [
        ("user", "Hello"),
        ("assistant", "Three."),
        ("user", "Old row"),
    ]
    # ``json`` is a method on a pydantic model, not the message's content.
    assert turns[1]["tool_summary"] == [
        {"tool": "search", "args": {"q": "x"}, "result": "3"}
    ]
    # Turns are written to JSONL.
    json.dumps(turns)


def test_history_does_not_fall_back_to_the_local_file(tmp_path, caplog):
    with _fetching():
        turns = resolve_conversation_turns(
            tmp_path, CONV, ouro_client=MagicMock(), agent_user_id=AGENT
        )
    assert len(turns) == 4
    assert "Failed to load" not in caplog.text


@pytest.mark.parametrize("as_model", [True, False])
def test_end_event_carries_the_stored_row(as_model):
    client = MagicMock()
    sent = {}
    # As the real websocket client does: encode, or fail.
    client.websocket.emit_llm_response_end.side_effect = (
        lambda **kw: sent.update(json.loads(json.dumps(kw)))
    )
    OuroReplyPublisher(client=client).emit_llm_response_end(
        conversation_id=CONV,
        message_id=ROWS[3]["id"],
        message=models()[3] if as_model else ROWS[3],
    )
    assert sent["message"] == ROWS[3]


def test_end_event_without_a_message():
    client = MagicMock()
    OuroReplyPublisher(client=client).emit_llm_response_end(
        conversation_id=CONV, message_id="m", message=None
    )
    assert client.websocket.emit_llm_response_end.call_args.kwargs["message"] is None


def test_terminal_chat_reads_rows():
    with _fetching():
        rows = list_messages(MagicMock(), CONV)
    assert rows == ROWS
    assert message_text(rows[0]) == "Hello"

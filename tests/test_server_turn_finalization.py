from unittest.mock import MagicMock

from ouro_agents.config import RunMode
from ouro_agents.events import EventRunContext
from ouro_agents.server import ServerAgentObserver, _is_trivial_final_result


def _observer() -> tuple[ServerAgentObserver, MagicMock]:
    publisher = MagicMock()
    event_run = EventRunContext(
        event_type="new-message",
        task="hello",
        conversation_id="conv-1",
        user_id="user-1",
        team_id=None,
        actor_user_id="agent-1",
        actor_username="hermes",
        actor_is_agent=True,
        mode=RunMode.CHAT,
        asset_id=None,
        asset_type=None,
        root_asset_id=None,
        root_asset_type=None,
        preload_tools=[],
        prefetch=None,
        provenance=None,
        trigger_turn_id=None,
    )
    observer = ServerAgentObserver(
        event_run,
        stream_message_id="stream-1",
        turn_id="turn-1",
        reply_publisher=publisher,
    )
    return observer, publisher


def test_is_trivial_final_result():
    assert _is_trivial_final_result("")
    assert _is_trivial_final_result("NO_ACTION")
    assert _is_trivial_final_result(
        "MODEL_EMPTY_RESPONSE: model returned no content and no tool calls."
    )
    assert not _is_trivial_final_result("Here is the actual answer.")


def test_agent_no_action_variants_are_trivial_only_for_agent_messages():
    variants = [
        "NO ACTION",
        "No action needed.",
        "No action required",
        "No response needed",
        "Nothing to add.",
        "无需操作",
    ]

    for text in variants:
        assert _is_trivial_final_result(text, actor_is_agent=True)
        assert not _is_trivial_final_result(text, actor_is_agent=False)


def test_last_step_content_is_turn_final(monkeypatch):
    observer, publisher = _observer()
    created = {}

    def fake_create(_conversation_id, **kwargs):
        created.update(kwargs)
        return {"id": kwargs["id"], **kwargs}

    publisher.client = MagicMock()
    monkeypatch.setattr(
        "ouro_agents.server.Messages",
        lambda _client: MagicMock(create=fake_create, update=MagicMock()),
    )
    monkeypatch.setattr(
        "ouro_agents.server.content_from_markdown",
        lambda _ouro, text: MagicMock(text=text, json={"type": "doc", "content": []}),
    )

    observer.on_intermediate_chunk("answer-1", "Here's the reply.")
    observer.on_intermediate_end("answer-1", "Here's the reply.", turn_final=True)
    observer.on_result_ready("Here's the reply.")

    assert created["id"] == "answer-1"
    assert created["metadata"] == {"turn_final": True}
    publisher.emit_llm_response_end.assert_called_once()
    assert publisher.emit_llm_response_end.call_args.kwargs["message_id"] == "answer-1"
    publisher.emit_llm_response.assert_called_once()


def test_streamed_no_action_is_not_persisted(monkeypatch):
    observer, publisher = _observer()
    create = MagicMock()

    publisher.client = MagicMock()
    monkeypatch.setattr(
        "ouro_agents.server.Messages",
        lambda _client: MagicMock(create=create, update=MagicMock()),
    )

    observer.on_intermediate_chunk("answer-1", "NO_ACTION")
    observer.on_intermediate_end("answer-1", "NO_ACTION", turn_final=True)
    observer.on_result_ready("NO_ACTION")

    create.assert_not_called()
    publisher.emit_llm_response_end.assert_called_once_with(
        conversation_id="conv-1",
        message_id="answer-1",
        message=None,
    )


def test_streamed_translated_no_action_is_not_persisted(monkeypatch):
    observer, publisher = _observer()
    create = MagicMock()

    publisher.client = MagicMock()
    monkeypatch.setattr(
        "ouro_agents.server.Messages",
        lambda _client: MagicMock(create=create, update=MagicMock()),
    )

    observer.on_intermediate_chunk("answer-1", "无需操作")
    observer.on_intermediate_end("answer-1", "无需操作", turn_final=True)
    observer.on_result_ready("无需操作")

    create.assert_not_called()
    publisher.emit_llm_response_end.assert_called_once_with(
        conversation_id="conv-1",
        message_id="answer-1",
        message=None,
    )


def test_no_action_tool_drops_accidental_streamed_content():
    observer, publisher = _observer()

    observer.on_intermediate_chunk("answer-1", "I have nothing to add.")
    observer.on_intermediate_drop("answer-1")
    observer.on_result_ready("NO_ACTION")

    publisher.client.assert_not_called()
    publisher.emit_llm_response_end.assert_called_once_with(
        conversation_id="conv-1",
        message_id="answer-1",
        message=None,
    )


def test_result_ready_fallback_when_nothing_streamed(monkeypatch):
    observer, publisher = _observer()
    created = {}

    def fake_create(_conversation_id, **kwargs):
        created.update(kwargs)
        return {"id": kwargs["id"], **kwargs}

    publisher.client = MagicMock()
    monkeypatch.setattr(
        "ouro_agents.server.Messages",
        lambda _client: MagicMock(create=fake_create, update=MagicMock()),
    )
    monkeypatch.setattr(
        "ouro_agents.server.content_from_markdown",
        lambda _ouro, text: MagicMock(text=text, json={"type": "doc", "content": []}),
    )

    observer.on_intermediate_end(
        "commentary-1", "Short note.", turn_final=False
    )
    observer.on_result_ready("The finished reply.")

    assert created["id"] == "stream-1"
    assert created["metadata"] == {"turn_final": True}
    assert (
        publisher.emit_llm_response_end.call_args.kwargs["message_id"] == "stream-1"
    )


def test_paid_reply_reports_only_delivered_work(monkeypatch):
    import asyncio
    from ouro_agents.observer import CompositeAgentObserver

    from ouro_agents import server
    from ouro_agents.events import build_event_run_context

    event = build_event_run_context(
        {
            "event": "new-message",
            "user_id": "agent",
            "data": {
                "id": "request",
                "turn_id": "different-turn",
                "conversation_id": "room",
                "text": "hello",
                "chat_reservation": {"hold_id": "hold", "amount_cents": 100},
            },
        }
    )
    publisher = MagicMock()
    observer = ServerAgentObserver(event, "reply", "turn", publisher)
    monkeypatch.setattr(server, "agent_instance", MagicMock())
    messages = MagicMock()
    monkeypatch.setattr(server, "Messages", lambda _: messages)
    monkeypatch.setattr(
        server, "content_from_markdown", lambda *_: MagicMock(text="answer", json={})
    )
    report = MagicMock(side_effect=[RuntimeError("lost response"), {}, {}, {}, {}])
    monkeypatch.setattr("ouro_agents.ouro_control.call", report)
    CompositeAgentObserver(observer).on_run_cost(0.023)
    observer.on_result_ready("answer")
    assert messages.create.call_args.kwargs["metadata"] == {
        "turn_final": True,
        "in_reply_to": "request",
    }
    asyncio.run(server._report_chat_usage(observer, True))
    assert report.call_count == 2
    assert report.call_args_list[0] == report.call_args_list[1]
    assert report.call_args.args[1:] == (
        "/agents/chat-usage",
        {"hold_id": "hold", "reply_id": "reply", "cost_usd": 0.023},
    )
    for completed, cost in [(False, 0.023), (True, None)]:
        observer.on_run_cost(cost)
        asyncio.run(server._report_chat_usage(observer, completed))
        assert report.call_args.args[2] == {"hold_id": "hold", "cost_usd": 0}
    observer.on_run_cost(0.023)
    observer.persisted_message_ref.clear()
    asyncio.run(server._report_chat_usage(observer, True))
    assert report.call_args.args[2] == {"hold_id": "hold", "cost_usd": 0}
    free, _ = _observer()
    asyncio.run(server._report_chat_usage(free, True))
    assert report.call_count == 5


def test_paid_webhook_runs_separately_and_reports_the_persisted_reply(monkeypatch):
    import asyncio

    from fastapi import BackgroundTasks
    from ouro_agents import server

    agent = MagicMock(own_user_id="agent")
    agent.resolve_controller_reply.return_value = None

    async def run(*, observer, **kwargs):
        observer.on_intermediate_end("answer", "The answer", turn_final=True)
        observer.on_result_ready("The answer")
        observer.on_run_cost(0.1 + 0.2)
        return "The answer"

    agent.run = run
    monkeypatch.setattr(server, "agent_instance", agent)
    monkeypatch.setattr(server, "reply_publisher", MagicMock())
    monkeypatch.setattr(server, "event_pool", MagicMock())
    monkeypatch.setattr(server, "resolve_event_provenance", lambda **_: None)
    monkeypatch.setattr(server, "_event_envelope", lambda _: None)
    monkeypatch.setattr(server, "get_display", MagicMock())
    monkeypatch.setattr(server, "TerminalRunProgress", MagicMock())
    messages = MagicMock()
    monkeypatch.setattr(server, "Messages", lambda _: messages)
    monkeypatch.setattr(
        server,
        "content_from_markdown",
        lambda *_: MagicMock(text="The answer", json={}),
    )
    report = MagicMock()
    monkeypatch.setattr("ouro_agents.ouro_control.call", report)
    tasks = BackgroundTasks()
    body = {
        "event": "new-message",
        "user_id": "agent",
        "data": {
            "id": "request",
            "conversation_id": "room",
            "text": "Question",
            "chat_reservation": {"hold_id": "hold", "amount_cents": 50},
        },
    }
    assert asyncio.run(server.process_event(body, tasks))["pooled"] is False
    asyncio.run(tasks())
    messages.create.assert_called_once()
    assert messages.create.call_args.kwargs["metadata"]["in_reply_to"] == "request"
    report.assert_called_once_with(
        agent._get_ouro_client(),
        "/agents/chat-usage",
        {"hold_id": "hold", "reply_id": "answer", "cost_usd": 0.3},
    )


def test_unclear_decision_reply_runs_chat_with_the_waiting_decisions(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from ouro_agents import server
    from ouro_agents.controller_questions import ControllerReplyResolution
    from ouro_agents.events import EventRunContext

    seen = {}
    agent = MagicMock(own_user_id="agent")
    agent.resolve_controller_reply.return_value = ControllerReplyResolution(
        handled=False,
        unclear=[
            {"question_id": "aaaaaaaa-1", "question": "Send the emails?"},
            {"question_id": "bbbbbbbb-2", "question": "Close the quest?"},
        ],
    )

    async def run(*, task, **kwargs):
        seen["task"] = task
        return "Which one?"

    agent.run = run
    monkeypatch.setattr(server, "agent_instance", agent)
    monkeypatch.setattr(server, "reply_publisher", None)
    monkeypatch.setattr(server, "_event_envelope", lambda _: None)
    monkeypatch.setattr(server, "get_display", MagicMock())
    monkeypatch.setattr(server, "TerminalRunProgress", MagicMock())

    asyncio.run(
        server._run_event_task(
            EventRunContext(
                event_type="new-message",
                task="Nah, just fix it",
                mode=SimpleNamespace(value="chat"),
                conversation_id="room",
                user_id="controller",
                actor_user_id="controller",
                event_text="Nah, just fix it",
                source_id="m9",
            )
        )
    )

    assert seen["task"].startswith("Nah, just fix it\n\n[Runtime note")
    assert "`aaaaaaaa`: Send the emails?" in seen["task"]
    assert "`bbbbbbbb`: Close the quest?" in seen["task"]

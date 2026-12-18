from types import SimpleNamespace
from unittest.mock import MagicMock

from ouro_agents.config import RunMode
from ouro_agents.events import EventRunContext
from ouro_agents.observer import ProgressEvent
from ouro_agents.server import ServerAgentObserver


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


def test_subagent_started_emits_realtime_start():
    observer, publisher = _observer()

    observer.on_progress(
        ProgressEvent(
            "subagent_started",
            "research",
            detail={"name": "research", "run_id": "run-1"},
        )
    )

    publisher.emit_subagent_start.assert_called_once()
    kwargs = publisher.emit_subagent_start.call_args.kwargs
    assert kwargs["conversation_id"] == "conv-1"
    assert kwargs["subagent_name"] == "research"
    assert kwargs["turn_id"] == "turn-1"
    assert "run-1" in observer._subagent_runs


def test_subagent_step_updates_existing_run():
    observer, publisher = _observer()
    observer._subagent_runs["run-1"] = {
        "message_id": "msg-1",
        "name": "research",
        "started_at": 0.0,
    }

    observer.on_progress(
        ProgressEvent(
            "subagent_step",
            "research: using web_search_exa",
            detail={"name": "research", "run_id": "run-1", "tool": "web_search_exa"},
        )
    )

    publisher.emit_subagent_step.assert_called_once()
    kwargs = publisher.emit_subagent_step.call_args.kwargs
    assert kwargs["message_id"] == "msg-1"
    assert kwargs["detail"] == "web_search_exa"
    publisher.emit_activity.assert_not_called()


def test_subagent_completed_persists_duration_and_emits_end(monkeypatch):
    observer, publisher = _observer()
    created = {}

    def fake_create(_conversation_id, **kwargs):
        created.update(kwargs)
        return {"id": kwargs["id"], **kwargs}

    publisher.client = MagicMock()
    monkeypatch.setattr(
        "ouro_agents.server.Messages",
        lambda _client: MagicMock(create=fake_create),
    )

    observer._subagent_runs["run-1"] = {
        "message_id": "msg-1",
        "name": "research",
        "started_at": 0.0,
    }

    observer.on_progress(
        ProgressEvent(
            "subagent_completed",
            "research",
            state="complete",
            detail={
                "name": "research",
                "run_id": "run-1",
                "usage": {"wall_time_ms": 4500, "steps": 3},
            },
        )
    )

    assert created["type"] == "subagent"
    assert created["json"]["name"] == "research"
    assert created["json"]["duration_s"] == 4.5
    assert created["json"]["steps"] == 3
    assert created["json"]["status"] == "completed"
    publisher.emit_llm_response_end.assert_called_once()
    assert "run-1" not in observer._subagent_runs


def test_delegate_tool_call_is_not_persisted_or_streamed(monkeypatch):
    observer, publisher = _observer()
    create = MagicMock()
    publisher.client = MagicMock()
    monkeypatch.setattr(
        "ouro_agents.server.Messages",
        lambda _client: MagicMock(create=create),
    )

    observer.on_step_persist(
        SimpleNamespace(
            is_final_answer=False,
            error=None,
            observations="subagent result",
            tool_calls=[
                {
                    "name": "delegate",
                    "arguments": {"tasks": [{"subagent": "research"}]},
                }
            ],
        )
    )

    publisher.emit_tool_start.assert_not_called()
    publisher.emit_tool_result.assert_not_called()
    create.assert_not_called()


def test_conversation_workspace_is_bound_to_its_own_receipt(monkeypatch, tmp_path):
    import json

    from ouro_agents import Actions, Ask, Column, ResultWorkspace, Table
    from ouro_agents.result_workspace import load_result_workspaces

    spec = ResultWorkspace(
        title="Run review",
        tools=["read_run"],
        match={"/status": "success"},
        rows="/results",
        fields={"trial": "/id", "value": "/values/0"},
        blocks=[
            Table(
                label="Trials",
                columns=[Column(field="trial", label="ID")],
                selectable=True,
            ),
            Actions(
                items=[
                    Ask(label="Explain", prompt="Explain this trial", min_selected=1)
                ]
            ),
        ],
    )
    directory = tmp_path / "workspaces"
    directory.mkdir()
    (directory / "invalid.json").write_text("{}")
    (directory / "large.json").write_text(" " * 65537)
    (directory / "review.json").write_text(spec.model_dump_json())
    (directory / "link.json").symlink_to(directory / "review.json")
    observer, publisher = _observer()
    observer.workspace_templates = load_result_workspaces(tmp_path)
    assert observer.workspace_templates == [spec]
    create = MagicMock()
    monkeypatch.setattr(
        "ouro_agents.server.Messages", lambda _: MagicMock(create=create)
    )
    result = json.dumps(
        {
            "status": "success",
            "results": [{"id": "A", "values": [0], "other": "private"}],
        }
    )
    step = SimpleNamespace(
        is_final_answer=False,
        error=None,
        observations="parallel",
        tool_calls=[{"name": "read_run", "id": i, "arguments": {}} for i in ("a", "b")],
        ouro_tool_results={"a": result, "b": "Error: failed"},
    )
    observer.on_step_persist(step)
    first, second = [call.kwargs for call in create.call_args_list]
    snapshot = first["metadata"]["result_workspace"]
    assert first["type"] == "tool_call"
    assert first["json"]["result"] == result
    assert snapshot["rows"] == [{"trial": "A", "value": 0}]
    assert "private" not in json.dumps(snapshot)
    assert "metadata" not in second
    assert publisher.emit_tool_result.call_count == 2
    assert spec.bind("read_run", result[:-1]) is None
    assert (
        spec.bind(
            "read_run",
            {"status": "success", "results": [{"id": "X", "values": [1]}] * 1025},
        )
        is None
    )


def test_unreadable_workspace_directory_does_not_block_startup(monkeypatch, tmp_path):
    from ouro_agents.result_workspace import load_result_workspaces

    (tmp_path / "workspaces").mkdir()
    monkeypatch.setattr(
        "ouro_agents.result_workspace.os.listdir",
        MagicMock(side_effect=PermissionError),
    )
    assert load_result_workspaces(tmp_path) == []

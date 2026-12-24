import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError

from ouro_agents import AssetDraft, DocumentDraft, FileDraft, Workspace
from ouro_agents.cancellation import RunCancellationToken
from ouro_agents.config import ServerConfig
from ouro_agents.delegated import ModelRequest, server


@pytest.mark.parametrize(
    "role,name,view",
    [
        ("creator", "propose_asset", AssetDraft()),
        ("creator", "update_quest_item", AssetDraft()),
        ("creator", "write_file", FileDraft(view="edit")),
        ("mentor", "propose_document", DocumentDraft(view="compact")),
    ],
)
def test_declared_view_is_bound_to_one_requested_tool(role, name, view):
    workspace = Workspace(tools={name: view})
    config = ServerConfig.model_validate_json(
        json.dumps(
            {"delegated_role": role, "conversation_workspace": workspace.model_dump()}
        )
    )
    app = server.create_app(role, "Write drafts.", config.conversation_workspace)
    run = server.DelegatedRun.model_validate(
        {
            "profile": role,
            "model": "test",
            "model_token": "ouro_model_turn_sample",
            "context": {
                "system": "Draft",
                "history": [{"role": "user", "content": "Draft"}],
                "tools": [
                    {"name": tool, "parameters": {}}
                    for tool in (name, "read", "unused")
                ],
            },
        }
    )

    def gateway(request):
        data = json.loads(request.content)
        assert data["messages"] == [{"role": "user", "content": "Draft"}]
        draft, read = data["tools"]
        assert draft["workspace"] == {"version": 1, **view.model_dump()}
        assert draft["function"]["name"] == name
        assert "workspace" not in draft["function"]
        assert "workspace" not in read
        return httpx.Response(200, json={"choices": [{"message": {"content": "Done"}}]})

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(gateway), base_url="http://test"
        ) as http:
            host = server._DirectHost(run, http, None, app.state.workspace)
            request = ModelRequest(
                messages=[{"role": "user", "content": "Draft"}], tools=[name, "read"]
            )
            result = await asyncio.to_thread(
                host.complete, request, None, RunCancellationToken()
            )
            assert result.content == "Done"

    asyncio.run(check())


def test_invalid_or_unauthorized_views_are_rejected():
    for spec in (
        {},
        {"component": "html"},
        {"component": "file", "action": "save"},
        {"component": "document", "view": "edit"},
    ):
        with pytest.raises(ValidationError):
            Workspace.model_validate({"tools": {"write_file": spec}})
    with pytest.raises(ValidationError):
        Workspace.model_validate({"version": 2, "tools": {"write_file": FileDraft()}})
    with pytest.raises(ValidationError):
        ServerConfig(
            conversation_workspace=Workspace(tools={"write_file": FileDraft()})
        )
    for name in ("write_file", "read_skill", "propose_document"):
        with pytest.raises(ValueError, match="Unsupported workspace"):
            server.create_app("mentor", "Draft.", Workspace(tools={name: FileDraft()}))

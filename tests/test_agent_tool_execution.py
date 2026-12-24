"""Direct calls to deferred tools, and final answers sent in the wrong shape."""

import json

import pytest
from smolagents import tool
from smolagents.utils import AgentToolCallError, AgentToolExecutionError

from ouro_agents.tools.agent_base import (
    SanitizedToolCallingAgent,
    _parse_xml_tool_call_recovery,
)
from ouro_agents.tools.mcp_tools import make_load_tool


@tool
def get_team_feed(team_id: str) -> str:
    """Read a team feed.

    Args:
        team_id: Team id.
    """
    return f"feed for {team_id}"


class _Model:
    model_id = "test"

    def parse_tool_calls(self, message):
        return message


def _agent(with_load_tool=True):
    agent_ref = {}
    index = [
        {
            "tool": "ouro:get_team_feed",
            "server": "ouro",
            "raw_name": "get_team_feed",
            "description": "Read a team feed.",
            "inputs": get_team_feed.inputs,
            "output_type": "string",
        }
    ]
    load_tool = make_load_tool({"ouro:get_team_feed": get_team_feed}, index, agent_ref)
    agent = SanitizedToolCallingAgent(
        tools=[load_tool] if with_load_tool else [], model=_Model()
    )
    agent_ref["agent"] = agent
    return agent


@pytest.mark.parametrize("name", ["get_team_feed", "ouro:get_team_feed"])
def test_direct_call_loads_the_deferred_tool_and_runs_it(name):
    agent = _agent()
    assert agent.execute_tool_call(name, {"team_id": "t1"}) == "feed for t1"
    assert agent.tools["get_team_feed"] is get_team_feed


@pytest.mark.parametrize("name", ["made_up_tool", "ouro"])
def test_unknown_names_still_fail(name):
    with pytest.raises(AgentToolExecutionError, match="Unknown tool"):
        _agent().execute_tool_call(name, {})


def test_no_autoload_when_the_run_has_no_load_tool():
    agent = _agent(with_load_tool=False)
    with pytest.raises(AgentToolExecutionError, match="Unknown tool"):
        agent.execute_tool_call("get_team_feed", {"team_id": "t1"})


def test_final_answer_accepts_result_fields_and_a_misnamed_argument():
    agent = _agent()
    summary = {"action": "none", "details": "quiet"}
    assert json.loads(agent.execute_tool_call("final_answer", summary)) == summary
    assert agent.execute_tool_call("final_answer", {"response": "Done."}) == "Done."
    assert agent.execute_tool_call("final_answer", {"answer": "ok"}) == "ok"


def test_empty_final_answer_says_how_to_finish():
    with pytest.raises(AgentToolCallError, match="as your message text"):
        _agent().execute_tool_call("final_answer", {})


@pytest.mark.parametrize(
    "body",
    ['{"action": "none"}', '<parameter=answer>\n{"action": "none"}'],
)
def test_xml_fallback_keeps_an_answer_outside_parameter_tags(body):
    recovery = _parse_xml_tool_call_recovery(
        f"<tool_call>\n<function=final_answer>\n{body}\n</function>\n</tool_call>"
    )
    assert recovery.tool_calls[0].function.arguments == {"answer": '{"action": "none"}'}

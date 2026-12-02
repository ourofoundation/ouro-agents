"""Token-driven history fold, overflow retry, and the closing-tool nudge."""

from types import SimpleNamespace

import pytest
from smolagents import ActionStep
from smolagents.memory import ToolCall
from smolagents.monitoring import Timing, TokenUsage
from smolagents.utils import AgentGenerationError

from ouro_agents.provider_errors import is_context_overflow_error
from ouro_agents.tools.agent_base import SanitizedToolCallingAgent
from ouro_agents.tools.observation_policy import (
    ARGUMENT_FOLD_MARKER,
    RUN_COMPACT_MARKER,
    ObservationPolicy,
)

POLICY = ObservationPolicy(
    run_compact_ceiling=20_000,
    keep_recent_steps=2,
    excerpt_chars=200,
    compact_fraction=0.8,
)


def _steps(count, observation_chars=5_000, argument_chars=0, tokens=0):
    steps = []
    for i in range(count):
        step = ActionStep(
            step_number=i + 1,
            timing=Timing(start_time=0.0, end_time=0.0),
            observations=f"step-{i} " + "x" * observation_chars,
        )
        if argument_chars:
            step.tool_calls = [
                ToolCall(
                    name="write_workspace_doc",
                    arguments={"path": "NOTES.md", "content": "c" * argument_chars},
                    id=f"call-{i}",
                )
            ]
        steps.append(step)
    if tokens:
        steps[-1].token_usage = TokenUsage(input_tokens=tokens, output_tokens=0)
    return steps


def _agent(steps, *, context_tokens=0, prompt_cached=False, policy=POLICY):
    fake = SimpleNamespace(
        memory=SimpleNamespace(steps=steps),
        model=SimpleNamespace(context_tokens=context_tokens, prompt_cached=prompt_cached),
        _observation_policy=policy,
        _observation_compact_done=False,
    )
    for name in ("_maybe_one_shot_compact_observations", "_fold_old_steps"):
        setattr(fake, name, getattr(SanitizedToolCallingAgent, name).__get__(fake))
    return fake


def _folded(steps):
    return [RUN_COMPACT_MARKER in (s.observations or "") for s in steps]


def test_token_trigger_folds_observations_and_arguments_near_the_window():
    steps = _steps(6, observation_chars=1_000, argument_chars=4_000, tokens=85_000)
    agent = _agent(steps, context_tokens=100_000)

    agent._maybe_one_shot_compact_observations()

    assert _folded(steps) == [True, True, True, True, False, False]
    assert ARGUMENT_FOLD_MARKER in steps[0].tool_calls[0].arguments["content"]
    assert steps[0].tool_calls[0].arguments["path"] == "NOTES.md"
    assert ARGUMENT_FOLD_MARKER not in steps[-1].tool_calls[0].arguments["content"]


def test_under_the_window_nothing_is_rewritten_even_past_the_char_ceiling_when_cached():
    # 30k observation chars is over the 20k ceiling, but the prefix is cached
    # and the prompt is far from the window: folding would only cost a rewrite.
    steps = _steps(6, tokens=40_000)
    agent = _agent(steps, context_tokens=100_000, prompt_cached=True)

    agent._maybe_one_shot_compact_observations()

    assert not any(_folded(steps))


def test_char_ceiling_still_applies_without_prompt_caching():
    steps = _steps(6, tokens=40_000)
    agent = _agent(steps, context_tokens=0, prompt_cached=False)

    agent._maybe_one_shot_compact_observations()

    assert _folded(steps) == [True, True, True, True, False, False]


def test_token_fold_waits_for_material_growth_before_folding_again():
    steps = _steps(6, tokens=95_000)
    agent = _agent(steps, context_tokens=100_000)
    agent._maybe_one_shot_compact_observations()
    assert _folded(steps)[:4] == [True] * 4

    # Next step: still over 80% after the fold (a prompt that cannot shrink).
    steps.extend(_steps(1))
    steps[-1].token_usage = TokenUsage(input_tokens=90_000, output_tokens=0)
    agent._maybe_one_shot_compact_observations()
    assert RUN_COMPACT_MARKER not in steps[4].observations

    # Small growth stays under the new floor (90k + 5% of the window).
    steps.extend(_steps(1))
    steps[-1].token_usage = TokenUsage(input_tokens=93_000, output_tokens=0)
    agent._maybe_one_shot_compact_observations()
    assert RUN_COMPACT_MARKER not in steps[4].observations

    steps.extend(_steps(1))
    steps[-1].token_usage = TokenUsage(input_tokens=96_000, output_tokens=0)
    agent._maybe_one_shot_compact_observations()
    assert RUN_COMPACT_MARKER in steps[4].observations


@pytest.mark.parametrize(
    "message",
    [
        "Error code: 400 - prompt is too long: 1048576 tokens > 1000000 maximum",
        "This endpoint's maximum context length is 131072 tokens. However, you requested 140000",
        "context_length_exceeded",
        "Input is too long for requested model.",
    ],
)
def test_context_overflow_errors_are_recognized(message):
    assert is_context_overflow_error(RuntimeError(message))


@pytest.mark.parametrize(
    "message",
    [
        "429 rate limit: too many input tokens per minute",
        "tool_choice: type \"tool\" and \"any\" are not supported for this model.",
        "Bad gateway",
    ],
)
def test_other_errors_are_not_context_overflow(message):
    assert not is_context_overflow_error(RuntimeError(message))


class _Model:
    """Rejects the first call as too long, then answers."""

    model_id = "test/model"

    def __init__(self, fail_times=1, error="prompt is too long: 250000 tokens > 200000 maximum"):
        self.calls = 0
        self.fail_times = fail_times
        self.error = error

    def generate(self, messages, **kwargs):
        from smolagents.models import ChatMessage, MessageRole

        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError(self.error)
        from smolagents.models import (
            ChatMessageToolCall,
            ChatMessageToolCallFunction,
        )

        return ChatMessage(
            role=MessageRole.ASSISTANT,
            content="All done.",
            tool_calls=[
                ChatMessageToolCall(
                    id="final",
                    type="function",
                    function=ChatMessageToolCallFunction(
                        name="final_answer", arguments={"answer": "All done."}
                    ),
                )
            ],
        )

    def parse_tool_calls(self, message):
        return message


def _real_agent(model, **kwargs):
    from smolagents import tool

    @tool
    def sample_tool() -> str:
        """Sample tool that exists so the agent can be constructed."""
        return "ok"

    agent = SanitizedToolCallingAgent(
        tools=[sample_tool],
        model=model,
        max_steps=20,
        observation_policy=POLICY,
        **kwargs,
    )
    return agent


def _run_step(agent, step_number):
    step = ActionStep(
        step_number=step_number, timing=Timing(start_time=0.0, end_time=0.0)
    )
    outputs = list(agent._step_stream(step))
    return step, outputs


def test_overflow_error_folds_history_and_retries_the_step_once():
    model = _Model(fail_times=1)
    agent = _real_agent(model)
    agent.memory.steps.extend(_steps(5))

    step, _ = _run_step(agent, 6)

    assert model.calls == 2
    assert step.model_output == "All done."
    # Everything but the most recent prior step was folded.
    assert _folded(agent.memory.steps[:5]) == [True, True, True, True, False]


def test_overflow_error_stands_when_nothing_is_left_to_fold():
    model = _Model(fail_times=5)
    agent = _real_agent(model)
    agent.memory.steps.extend(_steps(5))

    with pytest.raises(AgentGenerationError):
        _run_step(agent, 6)
    assert model.calls == 2  # the original call and exactly one retry


def test_other_generation_errors_are_not_retried():
    model = _Model(fail_times=1, error="tool_choice is not supported for this model")
    agent = _real_agent(model)
    agent.memory.steps.extend(_steps(5))

    with pytest.raises(AgentGenerationError):
        _run_step(agent, 6)
    assert model.calls == 1
    assert not any(_folded(agent.memory.steps[:5]))


def _budget_step(agent, step_number):
    step = SimpleNamespace(
        step_number=step_number, observations=None, is_final_answer=False
    )
    agent._inject_step_budget_observation(step)
    return step.observations or ""


def test_step_budget_reserves_the_last_step_for_the_closing_tool():
    agent = _real_agent(_Model(fail_times=0), closing_tool="write_dream_report")

    early = _budget_step(agent, 17)
    last = _budget_step(agent, 19)

    assert "call `write_dream_report` within the next 3 steps" in early
    assert "Call `write_dream_report` now as the only tool call" in last
    assert "no tool calls" not in last


def test_step_budget_reverts_to_plain_finish_once_the_closing_tool_ran():
    agent = _real_agent(_Model(fail_times=0), closing_tool="write_dream_report")
    done = ActionStep(step_number=18, timing=Timing(start_time=0.0, end_time=0.0))
    done.tool_calls = [ToolCall(name="write_dream_report", arguments={}, id="c1")]
    agent.memory.steps.append(done)

    last = _budget_step(agent, 19)

    assert "write_dream_report" not in last
    assert "Prefer ending with plain final assistant content" in last

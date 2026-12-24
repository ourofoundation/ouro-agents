"""Role limits remain authoritative even if a repository changes its instructions."""

from dataclasses import dataclass, field
from typing import Literal

from ...modes.profiles import ModeProfile
from ...security.policy import Capability
from .search import FINAL_NUDGE, SEARCH_TOOLS

Role = Literal["search", "mentor", "creator"]


@dataclass(frozen=True)
class RolePolicy:
    history: int
    rounds: int
    final_nudge: str
    direct: frozenset[str]
    session: frozenset[str]
    views: dict[str, str] = field(default_factory=dict)


# ouro-mcp's create and update tools, which the host turns into drafts. They are
# session tools, so none of these calls ever reaches MCP.
CREATOR_VIEWS = {
    "create_post": "asset",
    "update_post": "asset",
    "create_quest": "asset",
    "update_quest": "asset",
    "create_quest_items": "asset",
    "update_quest_item": "asset",
    "delete_quest_item": "asset",
    "create_file": "file",
    "update_file": "file",
    # Older hosts and agent.json files
    "propose_asset": "asset",
    "write_file": "file",
}

POLICIES: dict[Role, RolePolicy] = {
    "search": RolePolicy(20, 8, FINAL_NUDGE, SEARCH_TOOLS, frozenset()),
    "mentor": RolePolicy(
        30,
        6,
        "Reply now, without another draft.",
        frozenset(),
        frozenset({"propose_document", "read_skill"}),
        views={"propose_document": "document"},
    ),
    "creator": RolePolicy(
        24,
        9,
        "Reply briefly about what you made or still need. Only claim work confirmed by a successful tool result.",
        SEARCH_TOOLS - {"get_asset"},
        frozenset({"get_asset", "get_action", *CREATOR_VIEWS}),
        views=CREATOR_VIEWS,
    ),
}


def role_profile(role: Role) -> ModeProfile:
    return ModeProfile(
        name=role,
        conversational=True,
        max_steps=POLICIES[role].rounds,
        lightweight=True,
        allowed_capabilities=frozenset({Capability.READ_PLATFORM}),
        restricted_servers=True,
        allow_delegation=False,
        include_scheduler_tools=False,
        append_conversation_turns=False,
        skip_post_reflection=True,
        memory_tool_filter=[],
    )

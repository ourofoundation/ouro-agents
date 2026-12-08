"""Skill loading and resolution for the Ouro agent framework.

Skills are reusable knowledge/instruction fragments stored as markdown files
with optional YAML frontmatter. Built-in skills ship with the package (this
directory). Workspace skills live in ``workspace/skills/`` and override
built-in skills of the same name.

An agent-authored skill may declare ``extends: <parent>`` to attach as an
addendum. Valid addenda inherit the parent's load behavior and are rendered
after the parent body (parent wins on conflict). See ``docs/skills.md``.

Two consumption patterns share the same underlying index:

1. **Main agent** — ``load_startup_skills(config)`` inlines the body of every
   skill tagged ``load: always`` into the system prompt (plus any attached
   addenda). ``get_skill_directory(config)`` produces a one-line-per-skill
   listing so the agent knows what else is available to read on demand.

2. **Subagents** — ``resolve_skills(names, workspace)`` returns the body text
   for an explicit list of skill names referenced by a SubAgentProfile.
"""

import logging
from pathlib import Path
from typing import Optional

import yaml

from ..config import OuroAgentsConfig

logger = logging.getLogger(__name__)

_BUILTIN_DIR = Path(__file__).parent

_index_cache: dict[str, "dict[str, SkillEntry]"] = {}
# Before skills turned off from Ouro are removed (see set_disabled_skills)
_full_index_cache: dict[str, dict[str, "SkillEntry"]] = {}
_disabled: dict[str, frozenset[str]] = {}

# Runtime capabilities per workspace (see ``set_skill_capabilities``). Skills
# whose ``requires:`` is not a subset are dropped from the index entirely.
_capabilities: dict[str, frozenset[str]] = {}

# Soft cap on total addendum body characters per parent (across all children).
_ADDENDUM_CHAR_CAP = 8000
_ADDENDUM_TRUNCATION_MARKER = "[addendum truncated — compact this file]"


# ---------------------------------------------------------------------------
# Frontmatter parsing
# ---------------------------------------------------------------------------


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    """Split optional YAML frontmatter from markdown body.

    Returns ``(metadata_dict, body_text)``. If no frontmatter is found or the
    block fails to parse as YAML, metadata is empty and body is the full text.
    """
    if not text.startswith("---"):
        return {}, text

    end = text.find("\n---", 3)
    if end == -1:
        return {}, text

    raw = text[3:end].strip()
    try:
        parsed = yaml.safe_load(raw) if raw else {}
    except yaml.YAMLError as exc:
        logger.warning("Failed to parse skill frontmatter as YAML: %s", exc)
        return {}, text

    meta = parsed if isinstance(parsed, dict) else {}
    body = text[end + 4 :].lstrip("\n")
    return meta, body


# ---------------------------------------------------------------------------
# SkillEntry
# ---------------------------------------------------------------------------


class SkillEntry:
    """A single skill file with parsed frontmatter."""

    __slots__ = ("name", "meta", "body", "full_text")

    def __init__(self, name: str, full_text: str):
        self.name = name
        self.full_text = full_text
        self.meta, self.body = _parse_frontmatter(full_text)

    @property
    def description(self) -> str:
        return str(self.meta.get("description", "") or "")

    @property
    def load(self) -> str:
        return str(self.meta.get("load", "stub") or "stub")

    @property
    def extends(self) -> str:
        """Parent skill name when this entry is an addendum, else ``""``."""
        return str(self.meta.get("extends", "") or "").strip()

    @property
    def requires(self) -> frozenset[str]:
        """Capability tokens that must all be present for this skill to exist."""
        raw = self.meta.get("requires") or []
        if isinstance(raw, str):
            raw = [raw]
        return frozenset(str(r).strip() for r in raw if str(r).strip())


# ---------------------------------------------------------------------------
# Core index (shared by main agent and subagents)
# ---------------------------------------------------------------------------


def _workspace_key(workspace: Optional[Path]) -> str:
    return str(Path(workspace).resolve()) if workspace else "__builtins_only__"


def managed_skills_dir(workspace: Path | str) -> Path:
    """Where skills pulled from Ouro are kept (see ``instructions``).

    Under the protected directory, which the agent's own tools can't write to.
    """
    from ..tools.workspace_paths import protected_root

    return protected_root(workspace) / "instructions" / "skills"


def _local_entries(workspace: Optional[Path] = None) -> dict[str, SkillEntry]:
    """The agent's own skills: built-in ones, then its workspace's on top."""
    index: dict[str, SkillEntry] = {}

    for f in sorted(_BUILTIN_DIR.glob("*.md")):
        index[f.stem] = SkillEntry(f.stem, f.read_text())

    if workspace:
        ws_dir = Path(workspace) / "skills"
        if ws_dir.exists():
            for f in sorted(ws_dir.glob("*.md")):
                index[f.stem] = SkillEntry(f.stem, f.read_text())
    return index


def local_skill_files(workspace: Optional[Path] = None) -> dict[str, str]:
    """Name → file text for the agent's own skills, ignoring ones from Ouro."""
    return {name: entry.full_text for name, entry in _local_entries(workspace).items()}


def compose_managed_skill(
    workspace: Optional[Path], name: str, description: str, body: str
) -> str:
    """A skill from Ouro as a skill file: frontmatter, then the body.

    Ouro holds the description and the body. How the skill loads (``load``,
    ``requires``, ``extends``) stays with the agent's own file of that name,
    so a controller rewriting a skill can't change what it is allowed to need.
    """
    local = _local_entries(workspace).get(name)
    meta = {
        key: value
        for key, value in (local.meta if local else {}).items()
        if key in ("load", "requires", "extends")
    }
    meta["description"] = " ".join(description.split())
    front = yaml.safe_dump(meta, sort_keys=True, allow_unicode=True).strip()
    return f"---\n{front}\n---\n\n{body.strip()}\n"


def _build_index(workspace: Optional[Path] = None) -> dict[str, SkillEntry]:
    """Build a name → SkillEntry mapping, merging built-in + workspace.

    Workspace skills override built-in skills of the same name.
    Cached per workspace path.
    """
    cache_key = _workspace_key(workspace)
    if cache_key in _index_cache:
        return _index_cache[cache_key]

    index = _local_entries(workspace)

    # Skills the agent's controllers keep on Ouro win over its own files
    for f in sorted(managed_skills_dir(workspace).glob("*.md")) if workspace else []:
        try:
            index[f.stem] = SkillEntry(f.stem, f.read_text())
        except OSError:
            continue

    available = _capabilities.get(cache_key, frozenset())
    index = {
        name: entry
        for name, entry in index.items()
        if entry.requires <= available
    }
    _full_index_cache[cache_key] = index

    disabled = _disabled.get(cache_key, frozenset())
    if disabled:
        index = {
            name: entry for name, entry in index.items() if name not in disabled
        }

    _index_cache[cache_key] = index
    return index


# ---------------------------------------------------------------------------
# Addenda (extends:)
# ---------------------------------------------------------------------------


def _attach_children(
    index: dict[str, SkillEntry],
) -> tuple[dict[str, list[SkillEntry]], set[str]]:
    """Resolve valid ``extends:`` children from an index.

    Returns ``(children_by_parent, valid_child_names)``. Invalid ``extends``
    declarations are logged and left as standalone skills.
    """
    children_by_parent: dict[str, list[SkillEntry]] = {}
    valid_child_names: set[str] = set()

    for name, entry in sorted(index.items()):
        parent_name = entry.extends
        if not parent_name:
            continue

        expected_stem = f"{parent_name}-addendum"
        if name != expected_stem:
            logger.warning(
                "Skill '%s' extends '%s' but is not named '%s'; "
                "honoring the extends link anyway",
                name,
                parent_name,
                expected_stem,
            )

        parent = index.get(parent_name)
        if parent is None:
            logger.warning(
                "Skill '%s' extends unknown parent '%s'; treating as standalone",
                name,
                parent_name,
            )
            continue

        if parent.extends:
            logger.warning(
                "Skill '%s' extends '%s' which itself has extends='%s' "
                "(no chaining); treating as standalone",
                name,
                parent_name,
                parent.extends,
            )
            continue

        children_by_parent.setdefault(parent_name, []).append(entry)
        valid_child_names.add(name)

    for parent_name, children in children_by_parent.items():
        children.sort(key=lambda e: e.name)
        if len(children) > 1:
            logger.warning(
                "Multiple addenda extend '%s' (%s); appending in name order",
                parent_name,
                ", ".join(c.name for c in children),
            )

    return children_by_parent, valid_child_names


def _render_with_addenda(
    parent: SkillEntry, children: list[SkillEntry]
) -> str:
    """Render parent body followed by labeled, capped addendum sections."""
    parent_body = parent.body.strip()
    if not children:
        return parent_body

    parts = [parent_body]
    remaining = _ADDENDUM_CHAR_CAP

    for child in children:
        body = child.body.strip()
        header = (
            f'## Agent addendum: {child.name}\n'
            f'(Extends the "{parent.name}" skill. Where this conflicts with '
            f"the skill above, the skill above wins.)\n\n"
        )
        if remaining <= 0:
            parts.append(header + _ADDENDUM_TRUNCATION_MARKER)
            continue

        if len(body) > remaining:
            body = body[:remaining] + "\n" + _ADDENDUM_TRUNCATION_MARKER
            remaining = 0
        else:
            remaining -= len(body)

        parts.append(header + body)

    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Main-agent API
# ---------------------------------------------------------------------------


def invalidate_skill_cache(workspace: Optional[Path] = None) -> None:
    """Drop the cached skill index after workspace skill files change."""
    _index_cache.pop(_workspace_key(workspace), None)
    _full_index_cache.pop(_workspace_key(workspace), None)


def set_disabled_skills(
    workspace: Optional[Path], names: frozenset[str] | set[str] | list[str]
) -> None:
    """Turn skills off for a workspace (see ``managed_settings``).

    A disabled skill is left out of the prompt and the directory and can't be
    loaded, exactly as if its file weren't there.
    """
    key = _workspace_key(workspace)
    _disabled[key] = frozenset(names)
    _index_cache.pop(key, None)


def list_skills_with_state(workspace: Optional[Path] = None) -> list[dict]:
    """Every skill the workspace has, with whether it is turned on."""
    _build_index(workspace)
    key = _workspace_key(workspace)
    full = _full_index_cache.get(key, {})
    _, valid_child_names = _attach_children(full)
    disabled = _disabled.get(key, frozenset())
    return [
        {
            "name": name,
            "description": entry.description
            or entry.body.strip().split("\n")[0].lstrip("# ").strip(),
            "enabled": name not in disabled,
        }
        for name, entry in full.items()
        if name not in valid_child_names
    ]


def set_skill_capabilities(
    workspace: Optional[Path], capabilities: frozenset[str] | set[str]
) -> None:
    """Record runtime capabilities that gate skills declaring ``requires:``."""
    key = _workspace_key(workspace)
    _capabilities[key] = frozenset(capabilities)
    _index_cache.pop(key, None)


def load_startup_skills(config: OuroAgentsConfig) -> str:
    """Build prompt text for skills tagged ``load: always``.

    Valid addenda ride with their parent (a child's own ``load:`` is ignored).
    Everything else stays stub-only; the agent can pull a specific skill on
    demand via :func:`resolve_skill` / the ``load_skill`` tool.
    """
    index = _build_index(config.agent.workspace)
    children_by_parent, valid_child_names = _attach_children(index)

    always_parts: list[str] = []
    for name, entry in index.items():
        if name in valid_child_names:
            continue
        if entry.load != "always":
            continue
        always_parts.append(
            _render_with_addenda(entry, children_by_parent.get(name, []))
        )
    return "\n\n---\n\n".join(always_parts)


def get_skill_directory(
    config: OuroAgentsConfig, *, include_always: bool = False
) -> str:
    """One-line-per-skill directory for system prompts.

    Valid addenda are excluded — loading the parent brings the addendum.
    """
    index = _build_index(config.agent.workspace)
    _, valid_child_names = _attach_children(index)
    lines = []
    for name, entry in index.items():
        if name in valid_child_names:
            continue
        if entry.load == "always" and not include_always:
            continue
        desc = entry.description or entry.body.strip().split("\n")[0].lstrip("# ").strip()
        lines.append(f"- {name}: {desc}")
    return "\n".join(lines)


def list_skill_names(
    workspace: Optional[Path] = None, *, include_always: bool = True
) -> list[str]:
    """Return available skill names for a workspace.

    Valid addenda are excluded (they are not independently loadable targets).
    """
    index = _build_index(workspace)
    _, valid_child_names = _attach_children(index)
    return sorted(
        name
        for name, entry in index.items()
        if name not in valid_child_names
        and (include_always or entry.load != "always")
    )


# ---------------------------------------------------------------------------
# Subagent API (explicit names → body text)
# ---------------------------------------------------------------------------


def resolve_skill(name: str, workspace: Optional[Path] = None) -> Optional[str]:
    """Resolve a single skill name to its body text, or None if not found.

    Parents with addenda return parent + addenda. Valid children return their
    own body as-is (still directly resolvable for debugging).
    """
    index = _build_index(workspace)
    entry = index.get(name)
    if entry is None:
        logger.warning("Skill '%s' not found in workspace or builtins", name)
        return None

    children_by_parent, valid_child_names = _attach_children(index)
    if name in valid_child_names:
        return entry.body.strip()
    return _render_with_addenda(entry, children_by_parent.get(name, []))


def resolve_skills(
    names: list[str], workspace: Optional[Path] = None
) -> list[str]:
    """Resolve a list of skill names to their body text.

    Skips any skills that can't be found. Returns content in input order.
    Parents include attached addenda (same as :func:`resolve_skill`).
    """
    sections: list[str] = []
    for name in names:
        content = resolve_skill(name, workspace=workspace)
        if content is not None:
            sections.append(content)
    return sections


def list_builtin_skills() -> list[str]:
    """Return names of all available built-in skills."""
    return sorted(p.stem for p in _BUILTIN_DIR.glob("*.md"))

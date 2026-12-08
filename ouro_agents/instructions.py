"""Soul, heartbeat and skills kept on Ouro by the agent's owner and controllers.

An agent with an owner on Ouro (see ``ouro-agents claim``) reports its own
``SOUL.md``, ``HEARTBEAT.md`` and skill files and asks whether its controllers
keep any of them on Ouro instead. A document they do keep there replaces the
local file for as long as it stays bound; the local file is never overwritten.
Controllers can also keep a skill there that the agent has no file for.

The agent always asks; Ouro never pushes. The last answer is cached under the
protected directory, which the agent's own tools can't write to, so a managed
document survives a restart while Ouro is unreachable.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

from .tools.workspace_paths import protected_root

logger = logging.getLogger(__name__)

INSTRUCTION_FILES = {"soul": "SOUL.md", "heartbeat": "HEARTBEAT.md"}
# A managed skill's name becomes a file name, so it is checked before use
_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_MAX_MANAGED_SKILLS = 100
# Workspace → digest of the skill files Ouro last took from this process
_sent_skills: dict[str, str] = {}


def _managed_path(workspace: Path | str, kind: str) -> Path:
    return protected_root(workspace) / "instructions" / INSTRUCTION_FILES[kind]


def _local_text(workspace: Path | str, kind: str) -> str | None:
    path = Path(workspace) / INSTRUCTION_FILES[kind]
    return path.read_text() if path.exists() else None


def managed_text(workspace: Path | str, kind: str) -> str | None:
    """The document as the agent's controllers keep it on Ouro, if they do."""
    path = _managed_path(workspace, kind)
    try:
        return path.read_text() if path.exists() else None
    except OSError:
        return None


def effective_text(workspace: Path | str, kind: str) -> str:
    """The document the agent runs on: the managed one, else its own file."""
    managed = managed_text(workspace, kind)
    if managed is not None and managed.strip():
        return managed
    return _local_text(workspace, kind) or ""


def sync_instructions(ouro: Any, workspace: Path | str) -> bool:
    """Report the local files to Ouro and store what the controllers keep there.

    Returns True when Ouro answered. On any failure the cached copies are left
    as they are, so the agent keeps running on what it last pulled.
    """
    if ouro is None:
        return False
    local: dict[str, Any] = {
        kind: _local_text(workspace, kind) for kind in INSTRUCTION_FILES
    }
    # Skill files are sent when they have changed since Ouro last took them;
    # left out, Ouro keeps what it had
    skills_digest = None
    try:
        from .skills import local_skill_files

        skills = {
            name: text
            for name, text in local_skill_files(Path(workspace)).items()
            if _SKILL_NAME_RE.match(name)
        }
        skills_digest = hashlib.sha256(
            json.dumps(skills, sort_keys=True).encode()
        ).hexdigest()
        if _sent_skills.get(str(workspace)) != skills_digest:
            local["skills"] = skills
    except Exception as exc:
        logger.debug("Could not list skills for the instruction sync: %s", exc)
    try:
        response = ouro.client.post("/agents/instructions/sync", json=local)
        body = response.json() if response.is_success else None
    except Exception as exc:
        logger.debug("Instruction sync failed: %s", exc)
        return False
    if not isinstance(body, dict) or body.get("error") or "data" not in body:
        # An Ouro without this endpoint, or a paused agent
        logger.debug("Instruction sync refused (%s)", response.status_code)
        return False

    if skills_digest is not None:
        _sent_skills[str(workspace)] = skills_digest
    documents = [doc for doc in body.get("data") or [] if isinstance(doc, dict)]
    managed = {
        doc.get("kind"): doc.get("text")
        for doc in documents
        if doc.get("kind") in INSTRUCTION_FILES
    }
    try:
        _store_managed_skills(workspace, documents)
    except Exception as exc:
        logger.warning("Could not store managed skills: %s", exc)
    for kind in INSTRUCTION_FILES:
        path = _managed_path(workspace, kind)
        text = managed.get(kind)
        try:
            if isinstance(text, str) and text.strip():
                if managed_text(workspace, kind) != text:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_suffix(".tmp")
                    tmp.write_text(text)
                    tmp.replace(path)
                    logger.info("%s is now managed on Ouro", INSTRUCTION_FILES[kind])
            elif path.exists():
                path.unlink()
                logger.info("%s is no longer managed on Ouro", INSTRUCTION_FILES[kind])
        except OSError as exc:
            logger.warning("Could not store managed %s: %s", kind, exc)
    return True


def _store_managed_skills(workspace: Path | str, documents: list[dict]) -> None:
    """Write the skills Ouro sent and drop the ones it no longer sends."""
    from .skills import (
        compose_managed_skill,
        invalidate_skill_cache,
        managed_skills_dir,
    )

    directory = managed_skills_dir(workspace)
    wanted: dict[str, str] = {}
    for doc in documents:
        name, text = doc.get("name"), doc.get("text")
        if doc.get("kind") != "skill" or len(wanted) >= _MAX_MANAGED_SKILLS:
            continue
        if not isinstance(name, str) or not _SKILL_NAME_RE.match(name):
            continue
        if not isinstance(text, str) or not text.strip():
            continue
        description = doc.get("description")
        wanted[name] = compose_managed_skill(
            Path(workspace),
            name,
            description if isinstance(description, str) else "",
            text,
        )

    changed = False
    existing = (
        {path.stem: path for path in directory.glob("*.md")}
        if directory.exists()
        else {}
    )
    for name, path in existing.items():
        if name not in wanted:
            path.unlink()
            changed = True
            logger.info("Skill %s is no longer managed on Ouro", name)
    for name, text in wanted.items():
        path = directory / f"{name}.md"
        if name in existing and path.read_text() == text:
            continue
        directory.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text)
        tmp.replace(path)
        changed = True
        logger.info("Skill %s is now managed on Ouro", name)
    if changed:
        invalidate_skill_cache(Path(workspace))

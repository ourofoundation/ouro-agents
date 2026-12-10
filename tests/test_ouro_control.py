"""Checking in with Ouro (ouro_agents.ouro_control)."""

from __future__ import annotations

import json

from conftest import check_in_answer

from ouro_agents.ouro_control import effective_text, managed_text

OWNER = "71dbf145-4b05-42f7-be22-b65a257d5b28"
FRIEND = "43d7da24-a74d-4f2e-9004-b47a27b8fe60"
LOCAL = "11111111-1111-4111-8111-111111111111"
VERSION = "01a25774-0000-7000-8000-000000000001"


def _soul(text="managed soul"):
    return {"kind": "soul", "name": "", "text": text}


def test_check_in_reports_status_and_own_files_without_secrets(
    make_agent, tmp_path, monkeypatch
):
    (tmp_path / "SOUL.md").write_text("local soul")
    config_file = tmp_path / "agent.json"
    config_file.write_text(
        json.dumps({"mcp_servers": [{"env": {"OURO_API_KEY": "${OURO_API_KEY}"}}]})
    )
    monkeypatch.setenv("CONFIG_FILE", str(config_file))
    monkeypatch.setenv("OURO_API_KEY", "ouro_sk_live_value_0123456789")
    agent, ouro = make_agent()

    assert agent.control.check_in() is True
    assert agent.control.operated
    (body,) = ouro.sent("/agents/check-in")
    assert body["documents"]["soul"] == "local soul"
    assert body["documents"]["heartbeat"] is None
    assert "ouro" in body["documents"]["skills"]  # built-in skills too
    status = body["status"]
    assert status["models"] == {"strong": "a/strong", "mid": None, "light": "a/light"}
    assert status["local_models"] == {"strong": "a/strong", "light": "a/light"}
    assert status["local_schedule"]["heartbeat"]["every"] == "30m"
    assert status["tool_servers"][0] == {
        "name": "ouro",
        "description": "The Ouro platform",
        "enabled": True,
    }
    # The config file as written, read raw: no env values, placeholders blanked
    assert status["config"] == {
        "mcp_servers": [{"env": {"OURO_API_KEY": "[redacted]"}}]
    }
    assert "secret" not in json.dumps(status) and "ouro_sk_" not in json.dumps(status)


def test_a_failed_check_in_keeps_what_was_pulled_before(make_agent, tmp_path):
    (tmp_path / "SOUL.md").write_text("local soul")
    agent, ouro = make_agent(check_in_answer(documents=[_soul()]))
    agent.control.check_in()
    assert effective_text(tmp_path, "soul") == "managed soul"
    assert (tmp_path / "SOUL.md").read_text() == "local soul"

    for fail in (RuntimeError("offline"), 403, 404):
        ouro.fail = fail
        agent.control.check_in()
    agent.ouro = None
    agent.control.check_in()
    assert effective_text(tmp_path, "soul") == "managed soul"
    assert agent.control.operated  # as last heard

    # Unbound on Ouro: back to its own file, which was never touched
    ouro.fail = None
    ouro.answers["/agents/check-in"] = check_in_answer()
    agent.ouro = ouro
    agent.control.check_in()
    assert managed_text(tmp_path, "soul") is None
    assert effective_text(tmp_path, "soul") == "local soul"
    assert {"documents"} in agent.changes


def test_curiosity_playbook_is_reported_and_kept_like_the_heartbeat(
    make_agent, tmp_path
):
    (tmp_path / "CURIOSITY.md").write_text("local curiosity")
    managed = {"kind": "curiosity", "name": "", "text": "managed curiosity"}
    agent, ouro = make_agent(check_in_answer(documents=[managed]))

    agent.control.check_in()
    body = ouro.sent("/agents/check-in")[0]
    assert body["documents"]["curiosity"] == "local curiosity"
    assert body["status"]["heartbeat"]["curiosity"] == {
        "enabled": False,
        "last_beats": 3,
    }
    assert managed_text(tmp_path, "curiosity") == "managed curiosity"
    assert (tmp_path / "CURIOSITY.md").read_text() == "local curiosity"


def test_skills_kept_on_ouro_replace_and_add_to_its_own(make_agent, tmp_path):
    from ouro_agents.skills import (
        get_skill_directory,
        invalidate_skill_cache,
        resolve_skill,
    )

    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "screening.md").write_text(
        "---\ndescription: Old way\nload: always\n---\n# Screening\nOld body."
    )
    invalidate_skill_cache(tmp_path)
    managed = [
        {
            "kind": "skill",
            "name": "screening",
            "description": "New way",
            "text": "# Screening\n\nNew body.",
        },
        {
            "kind": "skill",
            "name": "outreach",
            "description": "How to write",
            "text": "Be brief.",
        },
        # Never a path, and never without a body
        {"kind": "skill", "name": "../../SOUL", "description": "x", "text": "x"},
        {"kind": "skill", "name": "Bad Name", "description": "x", "text": "x"},
        {"kind": "skill", "name": "empty", "description": "x", "text": " "},
    ]
    agent, ouro = make_agent(check_in_answer(documents=managed))
    agent.control.check_in()

    managed_dir = tmp_path / "protected" / "instructions" / "skills"
    assert sorted(p.name for p in managed_dir.iterdir()) == [
        "outreach.md",
        "screening.md",
    ]
    assert "New body." in resolve_skill("screening", workspace=tmp_path)
    # How a skill loads stays with the agent's own file
    assert "load: always" in (managed_dir / "screening.md").read_text()
    directory = get_skill_directory(agent.config, include_always=True)
    assert (
        "- screening: New way" in directory and "- outreach: How to write" in directory
    )

    # Unchanged skill files aren't sent again; what it sends is its own file
    agent.control.check_in()
    assert "skills" not in ouro.sent("/agents/check-in")[-1]["documents"]
    (tmp_path / "skills" / "screening.md").write_text(
        "---\ndescription: Old way\n---\n# Screening\nOld body."
    )
    invalidate_skill_cache(tmp_path)
    ouro.answers["/agents/check-in"] = check_in_answer()
    agent.control.check_in()
    sent = ouro.sent("/agents/check-in")[-1]["documents"]["skills"]
    assert sent["screening"].endswith("Old body.") and "outreach" not in sent
    # Nothing managed any more: back to its own file, and the new one is gone
    assert not list(managed_dir.glob("*.md"))
    assert "Old body." in resolve_skill("screening", workspace=tmp_path)
    assert resolve_skill("outreach", workspace=tmp_path) is None


def test_skills_go_out_again_once_someone_operates_the_agent(make_agent):
    agent, ouro = make_agent(check_in_answer(kept=False))
    agent.control.check_in()
    agent.control.check_in()
    # Ouro kept nothing, so the agent keeps offering its skills
    assert all("skills" in body["documents"] for body in ouro.sent("/agents/check-in"))
    assert not agent.control.operated

    ouro.answers["/agents/check-in"] = check_in_answer()
    agent.control.check_in()
    agent.control.check_in()
    assert "skills" in ouro.sent("/agents/check-in")[2]["documents"]
    assert "skills" not in ouro.sent("/agents/check-in")[3]["documents"]


def test_settings_apply_and_are_cached_only_once_the_agent_takes_them(
    make_agent, tmp_path
):
    settings = {
        "models": {"strong": "b/new"},
        "disabled_tools": ["resend"],
        "heartbeat": {"every": "1h"},
    }
    agent, ouro = make_agent(check_in_answer(settings=settings))

    def fail_once(changed):
        agent.on_change = None
        raise RuntimeError("model build failed")

    agent.on_change = fail_once
    agent.control.check_in()
    assert not (tmp_path / "protected" / "settings.json").exists()
    assert agent.control.applied_version is None

    # Tried again in full at the next check-in
    agent.control.check_in()
    assert agent.changes[-1] == {"models", "tools", "schedule"}
    assert agent.config.models.strong.id == agent.config.agent.model == "b/new"
    assert agent.config.planning.model == "a/pinned"  # set on purpose, left alone
    assert agent.config.heartbeat.every == "1h"
    assert agent.control.disabled_servers() == {"resend"}
    cached = json.loads((tmp_path / "protected" / "settings.json").read_text())
    assert cached["models"] == {"strong": "b/new"}

    # Survives a restart, then a removed setting puts the local config back
    from conftest import FakeAgent, agent_config

    again = FakeAgent(agent_config(tmp_path), ouro)
    assert again.control.settings == cached
    assert again.config.agent.model == "b/new"
    ouro.answers["/agents/check-in"] = check_in_answer()
    agent.control.check_in()
    assert agent.config.models.strong.id == agent.config.agent.model == "a/strong"
    assert agent.config.heartbeat.every == "30m"
    assert not (tmp_path / "protected" / "settings.json").exists()


def test_roles_from_ouro_add_to_the_config(make_agent, tmp_path):
    agent, ouro = make_agent(
        check_in_answer(
            roles={"controllers": [OWNER, "mmoderwell"], "trusted": [OWNER]}
        )
    )
    security = agent.config.security
    agent.control.set_local_actors([LOCAL], [FRIEND])
    agent.control.check_in()
    assert security.resolved_controller_ids == [LOCAL, OWNER]
    assert security.resolved_trusted_ids == [FRIEND]
    assert json.loads((tmp_path / "protected" / "roles.json").read_text())[
        "controllers"
    ] == [OWNER]

    # Promoted on Ouro: a controller, no longer just trusted
    ouro.answers["/agents/check-in"] = check_in_answer(
        roles={"controllers": [OWNER, FRIEND], "trusted": []}
    )
    agent.control.check_in()
    assert security.resolved_controller_ids == [LOCAL, OWNER, FRIEND]
    assert security.resolved_trusted_ids == []

    # Released: Ouro's roles go, the config's own names stay
    ouro.answers["/agents/check-in"] = check_in_answer(kept=False)
    agent.control.check_in()
    assert security.resolved_controller_ids == [LOCAL]
    assert security.resolved_trusted_ids == [FRIEND]
    assert not (tmp_path / "protected" / "roles.json").exists()

    # An agent set to its config alone ignores Ouro
    security.ouro_roles = False
    ouro.answers["/agents/check-in"] = check_in_answer(
        roles={"controllers": [OWNER], "trusted": []}
    )
    agent.control.check_in()
    assert security.resolved_controller_ids == [LOCAL]


def test_applied_version_is_reported_once_everything_is_applied(make_agent):
    agent, ouro = make_agent(check_in_answer(config_version=VERSION))
    agent.control.check_in()
    first, second = ouro.sent("/agents/check-in")
    assert first["status"]["applied_config_version"] is None
    # Says so at once, without sending its files again
    assert second == {"status": second["status"]}
    assert second["status"]["applied_config_version"] == VERSION

    agent.control.check_in()  # nothing new: one call
    assert len(ouro.sent("/agents/check-in")) == 3


def test_too_big_a_status_leaves_out_the_config(
    make_agent, tmp_path, monkeypatch, caplog
):
    config_file = tmp_path / "agent.json"
    config_file.write_text(json.dumps({"notes": ["word " * 20] * 600}))
    monkeypatch.setenv("CONFIG_FILE", str(config_file))
    agent, ouro = make_agent()
    agent.control.check_in()
    status = ouro.sent("/agents/check-in")[0]["status"]
    assert "config" not in status and status["skills"]
    assert len(json.dumps(status, ensure_ascii=False)) <= 55_000
    assert "leaving out config" in caplog.text


def test_config_event_checks_in_in_the_background():
    import asyncio
    from unittest.mock import MagicMock, patch

    from ouro_agents import server

    fake_agent = MagicMock()
    background = MagicMock()
    with (
        patch.object(server, "agent_instance", fake_agent),
        patch.object(server, "build_event_run_context") as build,
    ):
        result = asyncio.run(
            server.process_event({"event": "agent.config", "data": {}}, background)
        )
    assert result == {"status": "accepted", "event_type": "agent.config"}
    build.assert_not_called()
    background.add_task.assert_called_once_with(fake_agent.scheduler.check_in)


def test_a_playbook_kept_on_ouro_wins_over_the_doc_store_and_file(tmp_path):
    from types import SimpleNamespace

    from ouro_agents.modes.heartbeat import _load_playbook
    from ouro_agents.ouro_control import store_documents

    (tmp_path / "CURIOSITY.md").write_text("local curiosity")
    store = SimpleNamespace(read=lambda name: f"doc store {name}")
    agent = SimpleNamespace(
        config=SimpleNamespace(agent=SimpleNamespace(workspace=tmp_path, name="hermes")),
        doc_store=store,
    )
    assert _load_playbook(agent, store, "CURIOSITY") == "doc store CURIOSITY:hermes"

    store_documents(tmp_path, [{"kind": "curiosity", "text": "managed curiosity"}])
    assert _load_playbook(agent, store, "CURIOSITY") == "managed curiosity"
    assert _load_playbook(agent, store, "HEARTBEAT") == "doc store HEARTBEAT:hermes"

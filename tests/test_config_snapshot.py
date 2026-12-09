from ouro_agents.config_snapshot import REDACTED, config_snapshot, redact


def test_env_and_headers_blocks_are_blanked():
    out = redact(
        {
            "mcp_servers": [
                {
                    "name": "ouro",
                    "command": "ouro-mcp",
                    "env": {"OURO_API_KEY": "abc", "EMPTY": ""},
                    "headers": {"Authorization": "Bearer xyz"},
                }
            ]
        }
    )
    server = out["mcp_servers"][0]
    assert server["env"] == {"OURO_API_KEY": REDACTED, "EMPTY": ""}
    assert server["headers"] == {"Authorization": REDACTED}
    assert server["command"] == "ouro-mcp"


def test_secret_names_are_blanked_but_settings_about_them_are_kept():
    out = redact(
        {
            "security": {"run_secret": "hunter2", "require_auth": True},
            "models": {"max_tokens": 4096, "context_tokens": 200000},
            "api_key": "plain",
            "author": "someone",
        }
    )
    assert out["security"]["run_secret"] == REDACTED
    assert out["security"]["require_auth"] is True
    assert out["models"] == {"max_tokens": 4096, "context_tokens": 200000}
    assert out["api_key"] == REDACTED
    assert out["author"] == "someone"


def test_credential_shaped_values_are_blanked_anywhere():
    out = redact(
        {
            "a": "sk-or-v1-0123456789abcdef",
            "b": "ghp_" + "a1" * 12,
            "c": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig",
            "d": "4f9c2a7b1e8d3f6a0c5b9e2d7a1f4c8b",
            "model": "anthropic/claude-sonnet-5.5",
            "path": "/home/agent/.ouro/workspace/notes",
        }
    )
    assert out["a"] == out["b"] == out["c"] == out["d"] == REDACTED
    assert out["model"] == "anthropic/claude-sonnet-5.5"
    assert out["path"] == "/home/agent/.ouro/workspace/notes"


def test_urls_and_args_lose_their_credentials():
    out = redact(
        {
            "url": "https://user:pw@example.com/mcp?api_key=abc&team=1",
            "args": ["--port", "8011", "--token", "abc", "--api-key=xyz"],
        }
    )
    assert "pw" not in out["url"] and "abc" not in out["url"]
    assert "team=1" in out["url"]
    assert out["args"] == [
        "--port",
        "8011",
        "--token",
        REDACTED,
        f"--api-key={REDACTED}",
    ]


def test_too_big_or_unknown_configs_are_left_out():
    assert config_snapshot(object()) is None
    assert config_snapshot({"blob": ["x" * 100] * 1000}) is None
    assert config_snapshot({"agent": {"name": "hermes"}}) == {
        "agent": {"name": "hermes"}
    }

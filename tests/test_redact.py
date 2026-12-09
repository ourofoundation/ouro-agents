"""Blanking secrets before anything goes to Ouro (ouro_agents.redact)."""

from ouro_agents.redact import REDACTED, mask_text, redact_config


def test_env_and_headers_blocks_are_blanked():
    server = redact_config(
        {
            "name": "ouro",
            "command": "ouro-mcp",
            "env": {"OURO_API_KEY": "abc", "EMPTY": ""},
            "headers": {"Authorization": "Bearer xyz"},
        }
    )
    assert server["env"] == {"OURO_API_KEY": REDACTED, "EMPTY": ""}
    assert server["headers"] == {"Authorization": REDACTED}
    assert server["command"] == "ouro-mcp"


def test_secret_names_are_blanked_but_settings_about_them_are_kept():
    out = redact_config(
        {
            "security": {"run_secret": "hunter2", "require_auth": True},
            "models": {"max_tokens": 4096, "context_tokens": 200000},
            "api_key": "plain",
            "author": "someone",
        }
    )
    assert out["security"] == {"run_secret": REDACTED, "require_auth": True}
    assert out["models"] == {"max_tokens": 4096, "context_tokens": 200000}
    assert out["api_key"] == REDACTED
    assert out["author"] == "someone"


def test_credential_shaped_values_are_blanked_anywhere():
    out = redact_config(
        {
            "a": "sk-or-v1-0123456789abcdef",
            "b": "ghp_" + "a1" * 12,
            "c": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig",
            "d": "4f9c2a7b1e8d3f6a0c5b9e2d7a1f4c8b",
            "e": "ouro_sk_0123456789abcdefghij",
            "model": "anthropic/claude-sonnet-5.5",
            "path": "/home/agent/.ouro/workspace/notes",
        }
    )
    assert out["a"] == out["b"] == out["c"] == out["d"] == out["e"] == REDACTED
    assert out["model"] == "anthropic/claude-sonnet-5.5"
    assert out["path"] == "/home/agent/.ouro/workspace/notes"


def test_urls_and_args_lose_their_credentials():
    out = redact_config(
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


def test_text_masks_credentials_but_keeps_ordinary_numbers(monkeypatch):
    monkeypatch.setenv("OURO_API_KEY", "plain-env-value-1234567")
    masked = mask_text(
        "key=ouro_sk_abcdefghijklmnopqrstuvwx and sk-or-v1-0123456789abcdefghijklmn "
        'env plain-env-value-1234567 {"password": "hunter2hunter2x9", "max_tokens": 4096} '
        "Authorization: Bearer abcdefghijklmnop0123456789 risk-assessment-framework"
    )
    for secret in (
        "ouro_sk_",
        "sk-or-v1",
        "plain-env-value",
        "hunter2",
        "abcdefghijklmnop0123456789",
    ):
        assert secret not in masked
    assert '"max_tokens": 4096' in masked
    assert '"password": "[redacted]' in masked
    assert "risk-assessment-framework" in masked

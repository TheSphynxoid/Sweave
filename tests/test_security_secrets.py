"""Secrets-redaction tests (2026-10-02 security pass).

C2: ``GET /api/config`` used to return the full config including
live secret values (``git.token``, hindsight ``api_key``s, harness
``env``). Traces used to persist prompts/tool output verbatim — a
secret printed by ``bash`` landed in plaintext JSONL. Both now share
one redaction primitive (:func:`sweave.security.redact_secrets`,
moved from ``review_bundle`` so there is a single owner).
"""

from __future__ import annotations

import json

import pytest

# ---------------------------------------------------------------------------
# redact_secrets (the shared primitive)
# ---------------------------------------------------------------------------


class TestRedactSecrets:
    def test_github_token_shape(self):
        from sweave.security import redact_secrets

        out, count = redact_secrets("merged with token ghp_AbCdEfGh1234567890")
        assert "ghp_AbCdEfGh1234567890" not in out
        assert "[REDACTED:github_token]" in out
        assert count >= 1

    def test_anthropic_key_shape(self):
        from sweave.security import redact_secrets

        key = "sk-ant-api03-" + "Ab1_-" * 8
        out, count = redact_secrets(f"echo {key} done")
        assert key not in out and "sk-ant-api03" not in out
        assert "[REDACTED:anthropic_key]" in out
        assert out.endswith(" done")
        assert count == 1

    def test_aws_key_shape(self):
        from sweave.security import redact_secrets

        out, count = redact_secrets("key AKIAIOSFODNN7EXAMPLE used")
        assert "AKIAIOSFODNN7EXAMPLE" not in out
        assert count == 1

    def test_json_kv_shape(self):
        """``"api_key": "sk-..."`` inside a serialized JSON line —
        the shape traces and config dumps actually carry."""
        from sweave.security import redact_secrets

        line = json.dumps({"api_key": "sk-live-abc123def456"})
        out, count = redact_secrets(line)
        assert "sk-live-abc123def456" not in out
        # still valid, parseable JSON with the key kept
        parsed = json.loads(out)
        assert parsed["api_key"].startswith("[REDACTED:")
        assert count >= 1

    def test_tokens_used_is_not_redacted(self):
        """Regression guard: the ``tokens``/``tokens_used`` trace
        vocabulary must NOT trip the ``token`` key pattern."""
        from sweave.security import redact_secrets

        line = json.dumps(
            {"event": "tokens_used", "tokens": {"input": 111, "output": 222}}
        )
        out, count = redact_secrets(line)
        assert json.loads(out)["tokens"]["input"] == 111
        assert count == 0

    def test_env_file_assignment_shape(self):
        from sweave.security import redact_secrets

        out, count = redact_secrets("API_KEY=ghp_AbCdEfGh1234567890")
        assert "ghp_AbCdEfGh1234567890" not in out
        assert "API_KEY=[REDACTED:" in out
        assert count >= 1

    def test_mcp_token_assignment_shape_redacted(self):
        """2026-10-06 audit: ``SWEAVE_MCP_TOKEN=…`` — the project's own
        auth token, printed verbatim by any ``env`` dump riding a tool
        result — survived redaction twice over: the assignment pattern
        required a word boundary before the keyword (an
        underscore-joined key can never have one) and bare ``token``
        was not in its alternation at all."""
        from sweave.security import redact_secrets

        out, count = redact_secrets(
            "SWEAVE_MCP_TOKEN=deadbeefcafe0123456789abcdef"
        )
        assert "deadbeefcafe0123456789abcdef" not in out
        assert out.startswith("SWEAVE_MCP_TOKEN=[REDACTED:")
        assert count == 1

    def test_export_prefixed_mcp_token_redacted(self):
        from sweave.security import redact_secrets

        out, _ = redact_secrets("export SWEAVE_MCP_TOKEN=deadbeefcafe0123")
        assert "deadbeefcafe0123" not in out
        assert "SWEAVE_MCP_TOKEN=[REDACTED:" in out

    def test_assignment_keys_containing_vocabulary_not_redacted(self):
        """The key rule is a *suffix* match, not a substring match:
        keys merely containing the vocabulary (``tokens_used``,
        ``max_tokens``) must survive."""
        from sweave.security import redact_secrets

        line = "tokens_used=512 and max_tokens=4096"
        out, count = redact_secrets(line)
        assert count == 0
        assert out == line

    def test_bearer_and_pem(self):
        from sweave.security import redact_secrets

        out, _ = redact_secrets("Authorization: Bearer abcdef123456789abcd")
        assert "abcdef123456789abcd" not in out
        pem = (
            "-----BEGIN RSA PRIVATE KEY-----\nMIIE...\n"
            "-----END RSA PRIVATE KEY-----"
        )
        out2, _ = redact_secrets(pem)
        assert "MIIE" not in out2

    def test_plain_text_untouched(self):
        from sweave.security import redact_secrets

        out, count = redact_secrets("the branch sweave/abc/reviewer merged")
        assert out == "the branch sweave/abc/reviewer merged"
        assert count == 0

    def test_review_bundle_reexport_unchanged(self):
        """The primitive moved to sweave.security; the historical
        import path must keep working (review bundle tests import
        from there)."""
        from sweave.runtime.review_bundle import redact_secrets as rb_redact
        from sweave.security import redact_secrets

        assert rb_redact is redact_secrets


# ---------------------------------------------------------------------------
# redact_secret_values (config-tree walker)
# ---------------------------------------------------------------------------


class TestRedactSecretValues:
    def test_config_dump_secret_fields(self):
        from sweave.security import redact_secret_values

        dump = {
            "server": {"host": "127.0.0.1", "port": 8080},
            "memory": {
                "hindsight": {
                    "api_key": "hindsight-secret-1",
                    "embeddings_api_key": "emb-secret",
                    "reranker_api_key": "rr-secret",
                }
            },
            "git": {"token": "ghp_AbCdEfGh1234567890"},
            "harness": {"opencode": {"env": {"ZAI_API_KEY": "zai-secret"}}},
        }
        out = redact_secret_values(dump)
        assert out["server"] == dump["server"]  # non-secrets untouched
        assert out["memory"]["hindsight"]["api_key"] == "[REDACTED]"
        assert out["memory"]["hindsight"]["embeddings_api_key"] == "[REDACTED]"
        assert out["git"]["token"] == "[REDACTED]"
        # env dicts keep keys, lose values
        assert out["harness"]["opencode"]["env"] == {"ZAI_API_KEY": "[REDACTED]"}
        # original not mutated
        assert dump["git"]["token"] == "ghp_AbCdEfGh1234567890"

    def test_list_and_nested_structures(self):
        from sweave.security import redact_secret_values

        out = redact_secret_values(
            {"routes": [{"agent": "a", "password": "pw-12345"}]}
        )
        assert out["routes"][0]["agent"] == "a"
        assert out["routes"][0]["password"] == "[REDACTED]"


# ---------------------------------------------------------------------------
# TraceLog write-side redaction
# ---------------------------------------------------------------------------


class TestTraceRedaction:
    def test_append_redacts_secret_in_payload(self, tmp_path):
        from sweave.runtime.trace_log import TraceLog

        log = TraceLog("d34db33fcafe", base_dir=tmp_path)
        log.append(
            "tool_result",
            {"tool": "bash", "result": "export GITHUB_TOKEN=ghp_AbCdEfGh1234567890"},
        )
        log.close()
        text = (tmp_path / "d34db33fcafe.jsonl").read_text(encoding="utf-8")
        assert "ghp_AbCdEfGh1234567890" not in text
        assert "[REDACTED" in text
        # every line still parses
        for line in text.splitlines():
            json.loads(line)

    def test_append_keeps_normal_output_verbatim(self, tmp_path):
        from sweave.runtime.trace_log import TraceLog

        log = TraceLog("d34db33fcafe", base_dir=tmp_path)
        log.append("output_chunk", {"text": "3 tests passed in 1.2s"})
        log.close()
        text = (tmp_path / "d34db33fcafe.jsonl").read_text(encoding="utf-8")
        assert "3 tests passed in 1.2s" in text


# ---------------------------------------------------------------------------
# Route level: /api/config must not carry values
# ---------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch, tmp_path):
    from pathlib import Path as PathCls

    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))

    from sweave.web import state as state_mod

    original_build = state_mod.AppState.build

    @classmethod
    def build_with_stub_agents(cls, config_manager):  # type: ignore[no-untyped-def]
        state = original_build.__func__(cls, config_manager)  # type: ignore[attr-defined]
        state.dynamic_agents_path = tmp_path / "agents.yaml"
        return state

    monkeypatch.setattr(state_mod.AppState, "build", build_with_stub_agents)

    from fastapi.testclient import TestClient

    from sweave.web.server import app

    with TestClient(app) as c:
        yield c


class TestConfigRouteRedaction:
    def test_config_get_never_carries_secret_values(self, client):
        r = client.get("/api/config")
        assert r.status_code == 200
        text = r.text
        # any secret field present must be the marker, never a value
        assert "[REDACTED]" in text or "api_key" not in text
        assert "token" not in text or "[REDACTED]" in text

    def test_config_get_still_a_valid_config_shape(self, client):
        r = client.get("/api/config")
        cfg = r.json()
        assert "server" in cfg
        assert "harness" in cfg
        assert "memory" in cfg

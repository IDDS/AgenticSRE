"""Exercise the real CLI offline against an in-process Responses API fixture."""
import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agents.planning_agent import PlanningAgent


@pytest.mark.skipif(not shutil.which("codex"), reason="Codex CLI is optional in source deployments")
@pytest.mark.parametrize("provider", ["dedicated", "platform"])
def test_codex_exec_generates_validated_plan_over_responses_api(monkeypatch, provider):
    requests = []
    expected_auth = "Bearer offline-test-" + provider
    step = {"step": 1, "agent": "event_agent", "action": "Inspect pod events", "priority": "high",
            "target_hypothesis": "H1", "expected_evidence": "Ready condition",
            "supports_if": "FailedScheduling", "refutes_if": "Pod scheduled"}
    answer = json.dumps({"plan": [step]})
    item = {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": answer, "annotations": []}]}

    class Responses(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, request, self.headers.get("Authorization") == expected_auth))
            response = {"id": "resp_1", "object": "response", "model": "test-model",
                        "status": "completed", "output": [item],
                        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
            frames = [{"type": "response.created", "response": {**response, "status": "in_progress", "output": []}},
                      {"type": "response.output_item.done", "output_index": 0, "item": item},
                      {"type": "response.completed", "response": response}]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for frame in frames:
                self.wfile.write(("data: " + json.dumps(frame) + "\n\n").encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Responses) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/v1"
            unused = "http://127.0.0.1:1/v1"
            monkeypatch.setenv("AGENTICSRE_CODEX_PROVIDER", provider)
            monkeypatch.setenv("CODEX_API_KEY", "offline-test-dedicated")
            monkeypatch.setenv("AGENTICSRE_CODEX_BASE_URL", endpoint if provider == "dedicated" else unused)
            monkeypatch.setenv("AGENTICSRE_CODEX_MODEL", "dedicated-model")
            host = SimpleNamespace(call_timeout_s=25, model="platform-model",
                                   client=SimpleNamespace(api_key="offline-test-platform",
                                                          base_url=endpoint if provider == "platform" else unused))
            agent = PlanningAgent(host, SimpleNamespace(list_tools=lambda: []))
            agent.runtime = "codex"
            agent.bounded_plan = True
            plan = agent.generate_plan([], "Synthetic readiness check")
        finally:
            server.shutdown()
            thread.join()
    assert plan["planning_status"] == "complete", plan.get("planning_error")
    assert plan["planning_runtime"] == "codex" and plan["plan"] == [step]
    assert len(requests) == 1
    assert plan["planning_provider"] == provider
    path, body, auth_matches = requests[0]
    assert auth_matches and body["model"] == provider + "-model"
    assert path == "/v1/responses"
    assert "Synthetic readiness check" in json.dumps(body["input"])

@pytest.mark.parametrize(("provider", "key", "endpoint", "model", "error"), [
    ("platform", "", "http://example.invalid/v1", "model", "codex_platform_config_missing"),
    ("platform", "fixture", "", "model", "codex_platform_config_missing"),
    ("platform", "fixture", "http://example.invalid/v1", "", "codex_platform_config_missing"),
    ("platform", "fixture", "file:///tmp", "model", "codex_endpoint_invalid"),
    ("platform", "fixture", "https://[::1", "model", "codex_endpoint_invalid"),
    ("platform", "fixture", "https://example.invalid:99999", "model", "codex_endpoint_invalid"),
    ("platform", "fixture", "https://u@example.invalid/v1", "model", "codex_endpoint_invalid"),
    ("dedicated", "fixture", "https://example.invalid/v1?test=1", "model", "codex_endpoint_invalid"),
    ("unrecognized", "fixture", "http://example.invalid/v1", "model", "codex_provider_invalid"),
])
def test_incomplete_or_invalid_config_never_starts_cli(monkeypatch, provider, key, endpoint, model, error):
    import agents.codex_planner as codex

    monkeypatch.setenv("AGENTICSRE_CODEX_PROVIDER", provider)
    monkeypatch.setenv("CODEX_API_KEY", "offline-test-dedicated")
    monkeypatch.setenv("AGENTICSRE_CODEX_BASE_URL", endpoint if provider == "dedicated" else "http://127.0.0.1/v1")
    monkeypatch.setattr(codex.shutil, "which", lambda _: "/fixture/codex")
    monkeypatch.setattr(codex.subprocess, "run", lambda *args, **kwargs: pytest.fail("CLI launched"))
    host = SimpleNamespace(model=model, client=SimpleNamespace(api_key=key, base_url=endpoint))
    planner = codex.CodexPlannerModel(host)
    assert planner.json_chat([]) is None
    assert planner.failure == error


def test_settings_override_and_public_status_use_same_source(monkeypatch, tmp_path):
    from agents import native_plan_transport
    from agents import codex_planner as codex
    from configs.config_loader import AppConfig, apply_connection_overrides
    from tools.llm_client import LLMClient
    from web_app import app as dashboard
    import asyncio

    cfg = AppConfig()
    cfg.llm.api_key = "offline-test-platform"
    monkeypatch.setenv("AGENTICSRE_CODEX_PROVIDER", "dedicated")
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.setattr(codex.shutil, "which", lambda _: "/fixture/codex")
    monkeypatch.setattr(dashboard, "_get_config", lambda: cfg)
    old_client = LLMClient(cfg.llm)
    assert asyncio.run(dashboard.rca_planner_status())["error"] == "codex_credentials_missing"
    apply_connection_overrides(cfg, {"llm": {"codex_provider": "platform"}})
    interpreter = tmp_path / "python"
    monkeypatch.setattr(native_plan_transport, "NATIVE_PYTHON", interpreter)
    assert asyncio.run(dashboard.rca_planner_status()) == {
        "default_runtime": "auto", "resolved_runtime": "python", "provider": "platform"}
    interpreter.touch()
    assert asyncio.run(dashboard.rca_planner_status())["resolved_runtime"] == "openjiuwen"
    assert codex.CodexPlannerModel(LLMClient(cfg.llm)).provider == "platform"
    assert codex.CodexPlannerModel(old_client).provider == "dedicated"
    with pytest.raises(dashboard.HTTPException):
        dashboard._validate_platform_config_section("llm", {"codex_provider": "bad"})


@pytest.mark.parametrize(("status", "expected"), [
    (401, "codex_authentication_failed"), (402, "codex_payment_required"),
    (403, "codex_access_denied"), (429, "codex_rate_limited"),
    (503, "codex_provider_unavailable"), (418, "codex_execution_failed"),
])
def test_codex_uses_terminal_transport_status_only(status, expected):
    from agents.codex_planner import _cli_failure

    events = [{"type": "error", "message": "unexpected status 402"},
              {"type": "turn.failed", "error": {"message": f"unexpected status {status}: body mentions HTTP 401"}}]
    assert _cli_failure(b"\xff\n" + b"\n".join(json.dumps(e).encode() for e in events)) == expected


def test_codex_ignores_model_text_retry_events_and_unstructured_failures():
    from agents.codex_planner import _cli_failure

    for event in [
        {"type": "item.completed", "item": {"text": "unexpected status 402"}},
        {"type": "error", "message": "unexpected status 402"},
        {"type": "turn.failed", "error": {"message": "unrecognized output mentions HTTP 402"}},
        {"type": "turn.failed", "error": None}, [],
    ]:
        assert _cli_failure(json.dumps(event).encode()) == "codex_execution_failed"


@pytest.mark.skipif(not shutil.which("codex"), reason="Codex CLI is optional in source deployments")
def test_real_codex_rate_limit_records_only_the_failure_code(monkeypatch):
    class Limited(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"private provider fixture details"}}')

    with ThreadingHTTPServer(("127.0.0.1", 0), Limited) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv("CODEX_API_KEY", "offline-test-dedicated")
            monkeypatch.setenv("AGENTICSRE_CODEX_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
            monkeypatch.setenv("AGENTICSRE_CODEX_MODEL", "test-model")
            host = SimpleNamespace(call_timeout_s=60, codex_provider="dedicated")
            agent = PlanningAgent(host, SimpleNamespace(list_tools=lambda: []))
            agent.runtime = "codex"
            agent.bounded_plan = True
            result = agent.generate_plan([], "Synthetic readiness check")
        finally:
            server.shutdown()
            thread.join()
    assert result["planning_status"] == "fallback"
    assert result["planning_error"] == "codex_rate_limited"
    assert "private provider fixture details" not in json.dumps(result)

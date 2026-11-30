"""Exercise the real CLI offline against an in-process Responses API fixture."""
import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agents.planning_agent import PlanningAgent


@pytest.mark.skipif(not shutil.which("codex"), reason="Codex CLI is optional in source deployments")
def test_codex_exec_generates_validated_plan_over_responses_api(monkeypatch):
    requests = []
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
            requests.append((self.path, request))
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
            monkeypatch.setenv("CODEX_API_KEY", "offline-test-placeholder")
            monkeypatch.setenv("AGENTICSRE_CODEX_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
            monkeypatch.setenv("AGENTICSRE_CODEX_MODEL", "test-model")
            agent = PlanningAgent(SimpleNamespace(call_timeout_s=25), SimpleNamespace(list_tools=lambda: []))
            agent.runtime = "codex"
            agent.bounded_plan = True
            plan = agent.generate_plan([], "Synthetic readiness check")
        finally:
            server.shutdown()
            thread.join()
    assert plan["planning_status"] == "complete", plan.get("planning_error")
    assert plan["planning_runtime"] == "codex" and plan["plan"] == [step]
    assert len(requests) == 1
    path, body = requests[0]
    assert path == "/v1/responses"
    assert "Synthetic readiness check" in json.dumps(body["input"])

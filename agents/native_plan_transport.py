"""Private, single-request channel between the RCA host and its isolated SDK."""
from contextlib import contextmanager
import json
import socket
import subprocess
import tempfile
from pathlib import Path

NATIVE_PYTHON = Path("/opt/workswarm/bin/python")
MAX_FRAME = 2 * 1024 * 1024


def resolve_stage_runtime(configured, native_python):
    if configured == "auto":
        return "openjiuwen" if native_python.is_file() else "python"
    return configured


def send_frame(stream, value):
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    if len(payload) > MAX_FRAME:
        raise ValueError("oversize planner message")
    stream.write(payload + b"\n")
    stream.flush()


def receive_frame(stream):
    payload = stream.readline(MAX_FRAME + 2)
    if len(payload) > MAX_FRAME + 1 or not payload.endswith(b"\n"):
        raise ValueError("incomplete planner message")
    return json.loads(payload)


def run_native_stage(python, stage, inputs, llm):
    max_calls, tokens = {"planning": (1, 1536), "hypothesis": (2, 2048)}[stage]
    worker = Path(__file__).with_name("native_planning_worker.py").resolve()
    remaining = getattr(llm, "remaining_s", lambda: 30)
    with tempfile.TemporaryDirectory(prefix="agenticsre-plan-") as workdir, _channel() as (host, child):
        with subprocess.Popen(
            [str(python), str(worker), str(child.fileno())],
            pass_fds=(child.fileno(),), cwd=workdir, env={"HOME": workdir, "LANG": "C.UTF-8"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) as process:
            child.close()
            try:
                host.settimeout(max(0.001, min(30, remaining())))
                with host.makefile("rwb") as stream:
                    send_frame(stream, {"stage": stage, "inputs": inputs})
                    for count in range(max_calls + 1):
                        request = receive_frame(stream)
                        if request.get("op") == "result" and isinstance(request.get("value"), dict):
                            return request["value"]
                        if request.get("op") != "model" or count == max_calls:
                            raise ValueError("Unexpected native agent request")
                        try:
                            value = llm.json_chat(request["messages"], max_tokens=tokens, thinking=False)
                            send_frame(stream, {"ok": True, "value": value})
                        except Exception:
                            send_frame(stream, {"ok": False})
                        host.settimeout(3)
            finally:
                if process.poll() is None:
                    process.kill()


@contextmanager
def _channel():
    host, child = socket.socketpair()
    with host, child:
        yield host, child

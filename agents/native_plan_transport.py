"""Private, single-request channel between the RCA host and its isolated SDK."""
from contextlib import contextmanager
import json
import socket
import subprocess
import tempfile
from pathlib import Path

MAX_FRAME = 2 * 1024 * 1024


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


def run_native_plan(python, inputs, llm):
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
                    send_frame(stream, inputs)
                    request = receive_frame(stream)
                    if request.get("op") != "model":
                        raise ValueError("expected planner model request")
                    try:
                        result = llm.json_chat(request["messages"], max_tokens=1536, thinking=False)
                    except Exception:
                        result = None
                    # Model timeouts still need a short window to return their fallback receipt.
                    host.settimeout(3)
                    send_frame(stream, result)
                    response = receive_frame(stream)
                    if response.get("op") != "result" or not isinstance(response.get("plan"), dict):
                        raise ValueError("expected planner result")
                    return response["plan"]
            finally:
                if process.poll() is None:
                    process.kill()


@contextmanager
def _channel():
    host, child = socket.socketpair()
    with host, child:
        yield host, child

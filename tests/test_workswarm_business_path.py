"""Business path binding and honest attribution when the model is unavailable."""
import json
from types import SimpleNamespace

import pytest

from agents import business_http_probe as probe
from web_app import workswarm


def profile(**patch):
    return {**dict(cluster_id="edge", namespace="west", service="lookup", service_uid="item",
                   url="http://localhost:1234/path", control_url="http://localhost:1235/path",
                   samples=2, interval_seconds=1, timeout_seconds=1, service_port=80, expected_target_port=8100),
            **patch}


def resource(**patch):
    return {"kind": "Service", "metadata": {"namespace": "west", "name": "lookup", "uid": "item",
            "resourceVersion": "v1", **patch}, "spec": {"ports": [{"port": 80, "targetPort": 8200}]}}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["cluster", "namespace", "service", "duplicate", "uid", "deleting", "bad_profile"])
async def test_workswarm_requires_unique_bound_target(monkeypatch, case):
    profiles = [profile(**{case if case != "cluster" else "cluster_id": "other"})] if case in {
        "cluster", "namespace", "service"} else [profile()]
    if case == "duplicate":
        profiles *= 2
    if case == "bad_profile":
        profiles = [profile(control_url=profile()["url"])]
    meta = {"uid": "new"} if case == "uid" else {"deletionTimestamp": "now"} if case == "deleting" else {}
    async def read(cmd, ns):
        return resource(**meta)
    monkeypatch.setattr(probe, "_sample_pair", lambda *_: pytest.fail("Unexpected business probe"))
    obs = await workswarm.read_evidence("read_service", "west", "lookup", read,
                                        cluster_id="edge", business_profiles=profiles)
    assert obs["ports"] == [{"port": 80, "targetPort": 8200}]
    if case in {"uid", "deleting", "bad_profile"}:
        assert obs["business_path"]["status"] == "unknown"
    else:
        assert "business_path" not in obs


@pytest.mark.asyncio
@pytest.mark.parametrize("case,reason", [
    ("stable", "service_target_port_mismatch"),
    ("version", "service_changed_during_sampling"),
    ("recreated", "service_changed_during_sampling"),
    ("denied", "business_observation_unavailable"),
    ("timeout", "business_observation_unavailable"),
])
async def test_recheck_on_same_route(monkeypatch, case, reason):
    calls = []
    async def read(cmd, ns):
        assert (cmd, ns) == ("get service lookup", "west")
        calls.append(cmd)
        if len(calls) == 1:
            return resource()
        if case == "denied":
            return {"error": "Forbidden"}
        if case == "timeout":
            raise TimeoutError
        if case == "recreated":
            return resource(uid="other")
        return resource(resourceVersion="v2" if case == "version" else "v1")
    monkeypatch.setattr(probe, "_sample_pair", lambda *_: ({"recovered": False}, {"recovered": True}))
    obs = await workswarm.read_evidence("read_service", "west", "lookup", read,
                                        cluster_id="edge", business_profiles=[profile()])
    path = obs["business_path"]
    assert len(calls) == 2 and path["reason"] == reason
    assert ("port_observation" in path) == (case == "stable")
    assert path["status"] == ("unavailable" if case == "stable" else "unknown")
    assert "localhost" not in json.dumps(obs)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["calls", "fails", "raises", "disabled", "unbound"])
async def test_scope_and_origin_on_failed_model(monkeypatch, mode):
    reads = []
    async def read(cmd, ns):
        reads.append((cmd, ns))
        return resource()
    class Client:
        async def run(self, request, on_tool_call, deadline_seconds):
            if mode == "calls":
                response = await on_tool_call({"payload": {"name": "read_service", "call_id": "one"}})
                assert response["business_path"]["status"] == "healthy"
            if mode == "raises":
                raise RuntimeError("not for display")
            return {"status": "failed"}
    monkeypatch.setattr(probe, "_sample_pair", lambda *_: ({"recovered": True}, None))
    monkeypatch.setattr(workswarm, "process_client", lambda llm: Client())
    detection = SimpleNamespace(sources_enabled={"business_http": mode != "disabled"},
                                business_http_probes=[profile(cluster_id="elsewhere" if mode == "unbound" else "edge")])
    runtime = workswarm.WorkSwarmRuntime(lambda: SimpleNamespace(llm=None, detection=detection),
                                          lambda _: True, None, cluster_reader=lambda _: read)
    run = await runtime.start(workswarm.Turn(namespace="west", service="lookup", cluster_id="edge", question="check"))
    for task in list(runtime.tasks):
        await task
    session = await runtime.get_session(run["session_id"])
    turn = session["turns"][0]
    assert session["status"] == "error" and not turn.get("answer")
    assert "localhost" not in json.dumps(session) and "not for display" not in json.dumps(session)
    if mode in {"unbound", "disabled"}:
        assert not reads and not turn.get("business_path_observation")
        return
    assert len(reads) == 2
    assert turn["business_path_source"] == ("read_service" if mode == "calls" else "host_probe")
    assert turn["business_path_observation"]["reason"] == "business_probe_passed"
    assert len(turn["evidence"]) == int(mode == "calls")
    assert ("read_service" in turn["missing_tools"]) == (mode != "calls")


@pytest.mark.asyncio
async def test_cancel_during_host_probe_closes_history(monkeypatch):
    import asyncio

    started = asyncio.Event()
    async def blocked(cmd, ns):
        started.set()
        await asyncio.Event().wait()
    class Client:
        async def run(self, request, on_tool_call, deadline_seconds):
            return {"status": "failed"}
    monkeypatch.setattr(workswarm, "process_client", lambda llm: Client())
    detection = SimpleNamespace(sources_enabled={"business_http": True}, business_http_probes=[profile()])
    runtime = workswarm.WorkSwarmRuntime(lambda: SimpleNamespace(llm=None, detection=detection),
                                          lambda _: True, None, cluster_reader=lambda _: blocked)
    finished = []
    run = await runtime.start(workswarm.Turn(namespace="west", service="lookup", cluster_id="edge", question="check"),
                              finished=lambda status, data: finished.append((status, data)))
    await asyncio.wait_for(started.wait(), 3)
    task = next(iter(runtime.tasks))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await runtime.get_session(run["session_id"]))["status"] == "error"
    assert len(finished) == 1 and finished[0][0] == "error"
    assert set(finished[0][1]["missing_tools"]) == workswarm.CLUSTER_TOOLS

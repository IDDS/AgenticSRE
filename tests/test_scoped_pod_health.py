from types import SimpleNamespace

from tools.k8s_tools import K8sHealthTool


def test_scoped_health_preserves_waiting_reason_and_readiness():
    import json

    def pod(name, phase, **status):
        return {"metadata":{"namespace":"shop","name":name},
                "status":{"phase":phase, **status}}

    items = [
        pod("waiting", "Pending", containerStatuses=[{"state":{"waiting":{"reason":"ErrImagePull"}}}]),
        pod("unready", "Running", conditions=[{"type":"Ready","status":"False"}]),
        pod("initializing", "Pending", initContainerStatuses=[{"state":{"waiting":{"reason":"CustomRuntimeWait"}}}]),
        pod("healthy", "Running", conditions=[{"type":"Ready","status":"True"}]),
        pod("unknown", "Running", conditions=[{"type":"Ready","status":"Unknown"}]),
        pod("terminating", "Running", conditions=[{"type":"Ready","status":"False"}]),
    ]
    items[-1]["metadata"]["deletionTimestamp"] = "2026-12-10T00:00:00Z"
    def execute(*, command, namespace):
        assert command == "get pods -o json" and namespace == "shop"
        return SimpleNamespace(success=True, data=json.dumps({"items":items}))

    snapshot = K8sHealthTool(SimpleNamespace(execute=execute)).execute(component="pods", namespace="shop")
    assert snapshot.success
    assert [(p["name"],p["reason"]) for p in snapshot.data["checks"]["pods"]["problem_pods"]] == [
        ("waiting","ErrImagePull"), ("unready","NotReady"), ("initializing","CustomRuntimeWait")]


def test_oom_is_current_only_with_termination_or_matching_current_backoff():
    from datetime import datetime, timedelta, timezone
    from agents.pod_state_evidence import current_oom_container

    now = datetime.now(timezone.utc)
    recent = (now - timedelta(seconds=15)).isoformat()
    older = (now - timedelta(seconds=500)).isoformat()
    previous = {'terminated': {'reason': 'OOMKilled', 'finishedAt': recent, 'exitCode': 137}}
    assert current_oom_container({'state': previous}, now)
    current = {'waiting': {'reason': 'CrashLoopBackOff'}}
    assert current_oom_container({'state': current, 'lastState': previous}, now)
    assert not current_oom_container({'state': {'running': {}}, 'lastState': previous}, now)
    assert not current_oom_container({'state': current, 'lastState': {
        'terminated': {'reason': 'OOMKilled', 'finishedAt': older, 'exitCode': 137}}}, now)

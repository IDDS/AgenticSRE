"""Isolated approval API acceptance with a predefined plan and real cluster writes.

The host creates the disposable namespace and a separate read-only RCA. This
fixture exercises approval, durable execution, rollback and business verification.
"""
import json
import re
import shlex
import subprocess
import sys
import time

import requests
from fastapi.testclient import TestClient
from configs.config_loader import AppConfig
from web_app import app as dashboard


def main(namespace, namespace_uid, token, port):
    if not re.fullmatch(r"sre-station-[0-9a-f]{12}", namespace) or namespace != "sre-station-" + token[:12]:
        raise ValueError("Expected this experiment's temporary namespace")
    def get(kind, name):
        return json.loads(subprocess.check_output(["kubectl", "--context=kubernetes-admin@kubernetes",
                          "-n", namespace, "get", kind, name, "-o", "json"], timeout=10))

    meta = get("namespace", namespace)["metadata"]
    if meta["uid"] != namespace_uid or meta.get("labels", {}).get("qa-run") != token:
        raise ValueError("Temporary namespace ownership changed")
    deployment = get("deployment", "catalogue")
    if deployment["spec"]["replicas"] != 0:
        raise ValueError("Expected the measured scale-zero fault")

    cfg = AppConfig()
    cfg.kubernetes.kubeconfig = "/root/.kube/config"
    cfg.kubernetes.cluster_id = "default"
    cfg.kubernetes.context = "kubernetes-admin@kubernetes"
    cfg.kubernetes.use_dry_run = False
    cfg.remediation.require_approval = True
    cfg.remediation.business_recovery_probes = [{
        "cluster_id":"default", "namespace":namespace, "service":"catalogue",
        "url":f"http://127.0.0.1:{int(port)}/api/v1/stationservice/stations",
        "samples":3, "interval_seconds":1, "json_assertions":[{"path":["status"],"op":"equals","value":1},
                                                             {"path":["data",0,"name"],"op":"non_empty"}],
    }]
    dashboard._state["config"] = cfg
    runs = dashboard._state["rca_runs"]
    service = get("service", "catalogue")["metadata"]
    def command(before, after):
        patch = [{"op":"test", "path":"/metadata/uid", "value":deployment["metadata"]["uid"]},
                 {"op":"test", "path":"/spec/replicas", "value":before},
                 {"op":"replace", "path":"/spec/replicas", "value":after}]
        return shlex.join(["kubectl","patch","deployment","catalogue","--type=json","-p",json.dumps(patch)])
    def prepare(run_id):
        plan = {"actions":[{"description":"Restore the two QA catalogue replicas",
                            "command":command(0, 2), "rollback_command":command(2, 0)}]}
        pending = {"status":"pending_approval", "plan":plan, "verification_target":{
            "cluster_id":"default","namespace":namespace,"service":"catalogue","uid":service["uid"]}}
        runs[run_id] = {"id":run_id,"status":"completed","started_at":time.time(),"namespace":namespace,
                        "cluster_id":"default","events":[{"event":"remediation","data":pending}]}
        if not dashboard._save_rca_history(required_run_id=run_id):
            raise RuntimeError("Fixture persistence failed")

    client = TestClient(dashboard.app)
    def invoke(run_id, action, expected):
        response = client.post(f"/api/rca/{run_id}/remediation/{action}")
        if response.status_code != expected:
            raise RuntimeError(f"{action}: HTTP {response.status_code}, expected {expected}")
        return response.json()
    def replicas():
        return get("deployment","catalogue")["spec"]["replicas"]
    def verified(run_id):
        result = invoke(run_id, "approve", 200)
        if result.get("action_completed") is not True or replicas() != 2:
            raise RuntimeError(f"Unconfirmed approval: {result.get('status')}, replicas={replicas()}")
        first = result["service_verification"]
        generation = get("deployment", "catalogue")["metadata"]["generation"]
        deadline = time.monotonic() + 60
        observations = []
        while True:
            updated = invoke(run_id, "reverify", 200)
            assert updated["service_verification"] == first
            receipt = updated["latest_reverification"]["receipt"]
            observations.append(receipt.get("reason"))
            if receipt.get("verification_scope") == "infrastructure_and_business_http" and receipt.get("recovered") is True:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Service did not recover: {observations}")
            time.sleep(2)
        assert get("deployment", "catalogue")["metadata"]["generation"] == generation
        samples = receipt["checks"][-1]["observations"]
        assert len(samples) == 3 and all(s["status_code"] == 200 and s["assertions_passed"] for s in samples)
        first_http = next((c["observations"] for c in first["checks"] if c.get("type") == "business_http"), [])
        return {"replicas":2, "execution_status":result["status"], "first_business_http":[s.get("status_code") for s in first_http],
                "reverification_reasons":observations, "generation_unchanged":True,
                "endpoint_reads":receipt["checks"][0]["observation_count"],
                "business_http":[s["status_code"] for s in samples], "json_assertions_passed":True}

    run_id = "qa-approved-fixture"
    prepare(run_id)
    invoke(run_id, "approve", 409)
    assert replicas() == 0 and not runs[run_id].get("remediation_result")
    cfg.remediation.enabled = True
    invoke(run_id, "approve", 409)
    assert replicas() == 0
    cfg.remediation.recommend_only = False
    evidence = {"disabled_approval_http":409, "recommend_only_approval_http":409,
                "first_approval":verified(run_id)}
    runs.clear()
    dashboard._load_rca_history()
    generation = get("deployment", "catalogue")["metadata"]["generation"]
    invoke(run_id, "approve", 409)
    assert get("deployment", "catalogue")["metadata"]["generation"] == generation
    cfg.remediation.recommend_only = True
    invoke(run_id, "rollback", 409)
    assert replicas() == 2
    cfg.remediation.recommend_only = False
    rollback = invoke(run_id, "rollback", 200)
    assert rollback["status"] == "rolled_back" and replicas() == 0
    assert runs[run_id]["remediation_result"]["business_recovered"] is None
    invoke(run_id, "reverify", 409)
    evidence.update(reloaded_duplicate_approval_http=409, blocked_rollback_http=409, rollback_replicas=0)
    # Endpoint and proxy routing may converge after the Deployment is patched.
    with requests.Session() as http:
        http.trust_env = False
        base = f"http://127.0.0.1:{int(port)}"
        outage = []
        deadline = time.monotonic() + 45
        while len(outage) < 3:
            if time.monotonic() >= deadline:
                raise RuntimeError("Rollback did not reproduce the measured business outage")
            station = http.get(base + "/api/v1/stationservice/stations", timeout=5, allow_redirects=False)
            control = http.get(base + "/api/v1/routeservice/routes", timeout=5, allow_redirects=False)
            if control.status_code != 200 or control.json().get("status") != 1 or not control.json().get("data"):
                raise RuntimeError("Independent route control failed during rollback")
            if station.status_code in (502, 503, 504):
                outage.append(station.status_code)
            else:
                outage.clear()
            time.sleep(.2)
        evidence.update(rollback_business_http=outage, rollback_route_control_http=[200] * len(outage))
    # A fresh approval after the deliberate test rollback leaves the fixture healthy.
    final = "qa-approved-fixture-final"
    prepare(final)
    evidence["final_approval"] = verified(final)
    print(json.dumps(evidence))


if __name__ == "__main__":
    main(*sys.argv[1:])

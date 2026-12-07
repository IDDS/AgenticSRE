"""Validate one library action through the actual Skill and healing APIs in disposable QA."""
import hashlib
import json
import re
import subprocess
import sys
import time

import requests
from fastapi.testclient import TestClient

from configs.config_loader import AppConfig
from web_app import app as dashboard


def main(namespace, uid, token, port):
    if not re.fullmatch(r"sre-station-[0-9a-f]{12}", namespace) or namespace != "sre-station-" + token[:12]:
        raise ValueError("Unexpected QA namespace")
    kube = ["kubectl", "--context=kubernetes-admin@kubernetes", "-n", namespace]
    def read(*args):
        return subprocess.check_output([*kube, *args], text=True, timeout=15).strip()

    def resources():
        ns = json.loads(read("get", "namespace", namespace, "-o", "json"))
        assert ns["metadata"]["uid"] == uid and ns["metadata"]["labels"]["qa-run"] == token
        return json.loads(read("get", "deploy", "catalogue", "-o", "json"))

    dep = resources()
    assert dep["spec"]["replicas"] == 0
    endpoint_command = "get endpoints catalogue"
    endpoints = read(*endpoint_command.split())
    assert "<none>" in endpoints.lower()
    scope = {"namespace": namespace, "service": "catalogue", "deployment": "catalogue", "cluster_id": "default"}
    url = f"http://127.0.0.1:{int(port)}/api/v1/stationservice/stations"
    http = requests.Session()
    http.trust_env = False
    fault_http = http.get(url, timeout=6).status_code
    assert fault_http in (502, 503, 504)
    observation = {"namespace": namespace, "cluster_id": "default", "command": endpoint_command,
                   "executed": True, "success": True, "sample": endpoints}
    payload = {**scope, "message": f"Station query HTTP {fault_http}",
               "agent_evidence": {"agent_evidence_collection": {"commands": [observation]}}}
    result = http.post("http://127.0.0.1:19542/api/skills/k8s.service_unavailable/run",
                       json={"payload": payload, "stages": ["detect", "diagnose"], "dry_run": True}, timeout=45)
    result.raise_for_status()
    stages = result.json()["stages"]
    diagnosis = dict(stages["diagnose"]["output"])
    assert stages["detect"]["status"] == "matched" and diagnosis["fault_type"] == "ServiceUnavailable"
    # Forward the Skill's actual confidence and the measured Deployment spec.
    diagnosis["confidence"] = stages["diagnose"]["confidence"]
    body = {**scope, "diagnosis": diagnosis, "message": payload["message"]}
    cfg = AppConfig()
    cfg.kubernetes.kubeconfig = "/root/.kube/config"
    cfg.kubernetes.context = "kubernetes-admin@kubernetes"
    cfg.kubernetes.cluster_id = "default"
    cfg.kubernetes.use_ssh = False
    cfg.kubernetes.use_dry_run = False
    cfg.remediation.require_approval = True
    cfg.remediation.business_recovery_probes = [{**{k:scope[k] for k in ("cluster_id","namespace","service")},
        "url":url, "samples":3, "interval_seconds":1, "json_assertions":[
            {"path":["status"],"op":"equals","value":1}, {"path":["data",0,"name"],"op":"non_empty"}]}]
    dashboard._state["config"] = cfg
    client = TestClient(dashboard.app)
    def post(path, data, expected=200):
        response = client.post(path, json=data)
        if response.status_code != expected:
            raise RuntimeError(f"{path}: HTTP {response.status_code}, expected {expected}: {response.text[:300]}")
        return response.json()

    library = client.get("/api/heal/recipes").json()
    recipe = next(r for r in library["recipes"] if r["fault_type"] == diagnosis["fault_type"])
    before = post("/api/heal/suggest", body)
    assert not any(a["command"].startswith("kubectl scale ") for a in before["suggestions"])
    body["evidence"] = [f"Deployment/catalogue spec.replicas={dep['spec']['replicas']}"]
    plan = post("/api/heal/suggest", body)
    assert plan["diagnosis_gate"]["ready"]
    action, = [a for a in plan["suggestions"] if a["source"] == "kb" and a["command"].startswith("kubectl scale ")]
    # Allow only this measured one-replica workload and its exact reviewed undo.
    assert action["command"] == f"kubectl scale deployment/catalogue -n {namespace} --replicas=1"
    assert action["rollback_command"] == f"kubectl scale deployment/catalogue -n {namespace} --replicas=0"
    template, = [a for a in recipe["actions"] if a["step"] == action["step"] and
                 a["command"].replace("<deployment>", "catalogue").replace("<namespace>", namespace) == action["command"]]
    execution = {**body, "commands":[action["command"]], "rollback_commands":[action["rollback_command"]]}
    preview = post("/api/heal/execute", {**execution, "dry_run":True})
    assert preview["status"] == "dry_run" and resources()["spec"]["replicas"] == 0
    cfg.remediation.enabled = True
    cfg.remediation.recommend_only = False
    post("/api/heal/execute", {**execution, "dry_run":False, "approved":False}, 400)
    current = resources()
    assert current["metadata"]["uid"] == dep["metadata"]["uid"] and current["spec"]["replicas"] == 0
    run = post("/api/heal/execute", {**execution, "dry_run":False, "approved":True})
    assert run["action_success"] is True and run["commands"] == [action["command"]]
    after = resources()
    assert after["metadata"]["uid"] == dep["metadata"]["uid"] and after["spec"]["replicas"] == 1
    def require_recovery(record):
        stored = client.get(f"/api/heal/runs/{record['id']}").json()
        assert stored == record and record["success"] is True and record["status"] == "succeeded"
        initial = record["initial_verification"]
        assert initial == record["verification_history"][0]["verification"]
        def business_codes(check):
            probe, = [item for item in check["checks"] if item["type"] == "business_http"]
            return [obs["status_code"] for obs in probe["observations"]]
        first, latest = business_codes(initial), business_codes(record["verification"])
        assert first[-1] in (502, 503, 504) and latest == [200] * 3
        assert record["verification"]["business_validation"] == "json_assertions"
        assert len(record["results"]) == 1 and len(record["verification_history"]) == 1
        assert not record["recovery_history_record"]["recorded"]
        return {"run_id": record["id"], "initial": first, "recheck": latest, "status": record["status"]}

    first_receipt = require_recovery(run)
    verification = run["initial_verification"]
    business = next((c for c in verification["checks"] if c["type"] == "business_http"), {})
    def sample_window(healthy):
        control_url = f"http://127.0.0.1:{int(port)}/api/v1/routeservice/routes"
        deadline = time.monotonic() + 45
        samples = []
        while time.monotonic() < deadline:
            station = http.get(url, timeout=6)
            control = http.get(control_url, timeout=6)
            control.raise_for_status()
            control_body = control.json()
            assert type(control_body.get("status")) is int and control_body["status"] == 1 and control_body["data"]
            passed = station.status_code in (502, 503, 504)
            if healthy:
                doc = station.json() if station.status_code == 200 else {}
                passed = type(doc.get("status")) is int and doc["status"] == 1 and bool(doc.get("data")) and bool(doc["data"][0].get("name"))
            if passed:
                samples.append({"station":station.status_code, "route":control.status_code})
                if len(samples) == 3:
                    return samples
            else:
                samples.clear()
            time.sleep(.5)
        raise RuntimeError("Business routing failed to converge")

    healthy_samples = sample_window(True)
    rollback_path = f"/api/heal/runs/{run['id']}/rollback"
    rollback_body = {"dry_run":False, "approved":True}
    cfg.remediation.recommend_only = True
    post(rollback_path, rollback_body, 409)
    assert resources()["spec"]["replicas"] == 1
    cfg.remediation.recommend_only = False
    undo = post(rollback_path, rollback_body)
    assert undo["success"] and undo["results"][0]["command"].endswith("--replicas=0")
    down = resources()
    assert down["metadata"]["uid"] == dep["metadata"]["uid"] and down["spec"]["replicas"] == 0
    rollback_samples = sample_window(False)
    assert post(rollback_path, rollback_body) == undo
    assert resources()["metadata"]["generation"] == down["metadata"]["generation"]
    # The measured zero-replica fault is present again. Re-select the reviewed
    # library command before approving the final restoration of the QA baseline.
    replanned = post("/api/heal/suggest", body)
    assert any(a == action for a in replanned["suggestions"])
    final = post("/api/heal/execute", {**execution, "dry_run":False, "approved":True})
    assert final["action_success"] and resources()["spec"]["replicas"] == 1
    print(json.dumps({"recipe":"ServiceUnavailable","library_revision":library["revision"], "action":template,
        "template_sha256":hashlib.sha256(json.dumps(template,ensure_ascii=False,sort_keys=True).encode()).hexdigest(),
        "skill":"k8s.service_unavailable","skill_confidence":diagnosis["confidence"], "fault_http":fault_http,
        "scale_without_replica_evidence":False, "action_source":action["source"],"dry_run_status":preview["status"],
        "unapproved_http":400,"approved_run":run["id"], "action_completed":True,
        "baseline_replicas":1,"replicas_before":0,"replicas_after":1,"deployment_uid_unchanged":True,
        "first_healthy_window":healthy_samples, "policy_blocked_rollback_http":409,
        "recorded_rollback_completed":True, "rollback_samples":rollback_samples,
        "duplicate_rollback_generation_unchanged":True, "final_run":final["id"],
        "rechecks":[first_receipt, require_recovery(final)],
        "final_initial_verification_status":"failed",
        "initial_verification_status":"failed","initial_business_reason":verification.get("reason"),
        "initial_business_samples":[{"http":s.get("status_code"),"assertions":s.get("assertions_passed")}
                                    for s in business.get("observations", [])]}))


if __name__ == "__main__":
    main(*sys.argv[1:])

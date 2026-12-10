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


def recipe_api(scope, url):
    cfg = AppConfig()
    cfg.kubernetes.kubeconfig = "/root/.kube/config"
    cfg.kubernetes.context = "kubernetes-admin@kubernetes"
    cfg.kubernetes.cluster_id = "default"
    cfg.kubernetes.use_ssh = False
    cfg.kubernetes.use_dry_run = False
    cfg.fault_targets.k8s_clusters = [{"id":scope["cluster_id"], "context":cfg.kubernetes.context,
                                       "kubeconfig":cfg.kubernetes.kubeconfig}]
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

    return cfg, client, post


def observe_release(read, deployment_uid, bad_image):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        pods = json.loads(read("get", "pods", "-l", "app=catalogue", "-o", "json"))["items"]
        for pod in pods:
            if pod["metadata"].get("deletionTimestamp"):
                continue
            for container in pod["status"].get("containerStatuses", []):
                reason = container.get("state", {}).get("waiting", {}).get("reason")
                if bad_image:
                    matches = reason in {"ErrImagePull", "ImagePullBackOff"} and container["image"] == bad_image
                else:
                    matches = reason == "CrashLoopBackOff" and container.get("lastState", {}).get("terminated", {}).get("exitCode") == 42
                if matches:
                    owner, = [o for o in pod["metadata"]["ownerReferences"] if o.get("controller") and o["kind"] == "ReplicaSet"]
                    rs = json.loads(read("get", "rs", owner["name"], "-o", "json"))
                    assert rs["metadata"]["uid"] == owner["uid"]
                    assert any(o.get("controller") and o["uid"] == deployment_uid for o in rs["metadata"]["ownerReferences"])
                    return pod["metadata"]["name"], container, reason
        time.sleep(1)
    raise RuntimeError("Kubelet did not report the injected release fault")


def diagnose_image(namespace, scope, payload):
    from skill_runtime.executor import SkillExecutor

    def run_tool(tool, args, target):
        assert tool == "kubectl" and args["namespace"] == namespace and target["cluster_id"] == scope["cluster_id"]
        result = dashboard._agent_skill_kubectl_runner(args["command"], namespace, target)
        if not result["ok"]:
            raise RuntimeError(f"QA Pod read failed (exit {result['returncode']})")
        return result

    return SkillExecutor.from_dir(dashboard.SKILL_RUNTIME_SKILLS_DIR).run(
        "k8s.image_pull_error", payload, stages=["detect", "diagnose"], dry_run=True, tool_runner=run_tool).to_dict()["stages"]


def exercise_repull(scope, resources, read, http, url, deployment_uid, reference, manifest_digest):
    ns = scope["namespace"]
    cfg, client, post = recipe_api(scope, url)
    cfg.remediation.enabled = True
    cfg.remediation.recommend_only = False
    raw, = [r for r in dashboard._load_heal_recipes() if r["fault_type"] == "ImagePullError"]
    template, = [a for a in raw["actions"] if a["command"].startswith("kubectl rollout restart ")]
    command = template["command"].replace("<deployment>", "catalogue").replace("<namespace>", ns)
    undo = template["rollback_command"].replace("<deployment>", "catalogue").replace("<namespace>", ns)
    trials = []
    tag_path = "/v2/qa/catalogue/manifests/" + reference.rsplit(":", 1)[1]
    def manifests(code):
        lines = read("logs", "pod/pull-registry").splitlines()
        return sum(any(f'"{method} {tag_path} HTTP/1.1" {code} ' in line for method in ("HEAD","GET")) for line in lines)

    for publish in (False, True):
        dep = resources()
        assert dep["metadata"]["uid"] == deployment_uid and dep["spec"]["template"]["spec"]["containers"][0]["image"] == reference
        pod, _, reason = observe_release(read, deployment_uid, reference)
        payload = {**scope, "pod":pod, "message":reason}
        stages = diagnose_image(ns, scope, payload)
        diagnosis = stages["diagnose"]["output"]
        assert stages["detect"]["status"] == "matched" and diagnosis["observation_source"] == "kubectl"
        assert reference in diagnosis["root_cause"] and manifests(404) > 0, "Missing registry-side 404 for the injected tag"
        body = {**payload, "diagnosis":{**diagnosis,"confidence":stages["diagnose"]["confidence"]}}
        plan = post("/api/heal/suggest", body)
        action, = [s for s in plan["suggestions"] if s["source"] == "kb" and s["command"] == command]
        assert plan["diagnosis_gate"]["ready"] and action["executable"] and action["default_selected"] is False
        assert action["rollback_command"] == undo
        execution = {**body, "commands":[command], "rollback_commands":[undo]}
        assert post("/api/heal/execute", {**execution, "dry_run":True})["status"] == "dry_run"
        post("/api/heal/execute", {**execution, "dry_run":False, "approved":False}, 400)
        assert resources()["metadata"]["generation"] == dep["metadata"]["generation"]
        if publish:
            read("exec", "pod/pull-registry", "--", "touch", "/tmp/available")
        assert http.get(url, timeout=6).status_code in (502, 503, 504)
        run = post("/api/heal/execute", {**execution, "dry_run":False, "approved":True})
        assert client.get(f"/api/heal/runs/{run['id']}").json() == run and run["action_success"] is True
        current = resources()
        assert current["metadata"]["uid"] == deployment_uid and current["metadata"]["generation"] == dep["metadata"]["generation"] + 1
        assert current["spec"]["template"]["spec"] == dep["spec"]["template"]["spec"]
        obs = {"run_id":run["id"], "status":run["status"], "waiting_reason":reason, "action_success":True}
        if not publish:
            failed_pod, _, _ = observe_release(read, deployment_uid, reference)
            assert failed_pod != pod and run["status"] == "failed" and run["success"] is False
            assert run["verification"]["recovered"] is False
            obs["station_http"] = http.get(url, timeout=6).status_code
            assert obs["station_http"] in (502, 503, 504) and manifests(200) == 0
            obs["manifest_http"] = 404
        else:
            assert run["status"] == "succeeded" and run["verification"]["business_validation"] == "json_assertions"
            check, = [c for c in run["verification"]["checks"] if c["type"] == "business_http"]
            obs["samples"] = check["observations"]
            assert len(obs["samples"]) == 3 and all(s["status_code"] == 200 and s["assertions_passed"] for s in obs["samples"])
            pods = json.loads(read("get", "pods", "-l", "app=catalogue", "-o", "json"))["items"]
            ready, = [p for p in pods if not p["metadata"].get("deletionTimestamp") and
                      any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"]["conditions"])]
            container, = ready["status"]["containerStatuses"]
            assert ready["metadata"]["name"] != pod and ready["spec"]["containers"][0]["image"] == reference
            assert container["imageID"].split("@")[-1] == manifest_digest and manifests(200) > 0
            events = json.loads(read("get", "events", "--field-selector", "involvedObject.uid="+ready["metadata"]["uid"], "-o", "json"))
            assert any(e["reason"] == "Pulled" and reference in e["message"] and "Successfully pulled" in e["message"] for e in events["items"])
            obs.update(manifest_http=200, image_id=container["imageID"], pulled_event=True)
        trials.append(obs)
    print(json.dumps({"recipe":raw["fault_type"], "recipe_sha256":dashboard._heal_content_digest(raw),
                      "action":template, "template_sha256":dashboard._heal_content_digest(template),
                      "library_revision":client.get("/api/heal/recipes").json()["revision"], "image":reference,
                      "manifest_digest":manifest_digest, "unavailable":trials[0], "published":trials[1]}))


def exercise_release(scope, resources, read, http, url, fault_http, baseline, deployment_uid, bad_image=None):
    namespace = scope["namespace"]
    dep = resources()
    assert dep["metadata"]["uid"] == deployment_uid and dep["spec"]["replicas"] == 1
    assert dep["metadata"]["annotations"]["deployment.kubernetes.io/revision"] == "2"
    pod_name, container, reason = observe_release(read, deployment_uid, bad_image)
    fault = "ImagePullError" if bad_image else "PodCrashLoop"
    skill = "k8s.image_pull_error" if bad_image else "k8s.pod_crashloop"
    evidence = {"waiting_reason":reason}
    if bad_image:
        assert dep["spec"]["template"]["spec"]["containers"][0]["image"] == bad_image
        evidence["deployment_image"] = bad_image
    else:
        evidence.update(last_exit_code=42, restart_count=container["restartCount"])
    message = f"{pod_name}: {reason}; HTTP {fault_http}"
    if not bad_image:
        message += ", exit code 42"
    payload = {**scope, "pod":pod_name, "message":message}
    cfg, client, post = recipe_api(scope, url)
    if bad_image:
        stages = diagnose_image(namespace, scope, payload)
    else:
        result = http.post(f"http://127.0.0.1:19542/api/skills/{skill}/run",
                       json={"payload":payload, "stages":["detect","diagnose"], "dry_run":True}, timeout=45)
        result.raise_for_status()
        stages = result.json()["stages"]
    diagnosis = dict(stages["diagnose"]["output"])
    assert stages["detect"]["status"] == "matched" and diagnosis["fault_type"] == fault, stages["detect"]["summary"]
    if bad_image:
        assert diagnosis["observation_source"] == "kubectl" and bad_image in diagnosis["root_cause"]
    diagnosis["confidence"] = stages["diagnose"]["confidence"]
    body = {**payload, "diagnosis":diagnosis}
    plan = post("/api/heal/suggest", body)
    assert plan["diagnosis_gate"]["ready"]
    selected = [s["command"] for s in plan["suggestions"] if s["default_selected"]]
    assert selected and all(dashboard.diagnostic_command(cmd) for cmd in selected)
    default_preview = post("/api/heal/execute", {**body, "dry_run":True})
    assert default_preview["commands"] == selected and not default_preview["rollback_commands"]
    library = client.get("/api/heal/recipes").json()
    raw = next(r for r in dashboard._load_heal_recipes() if r["fault_type"] == fault)
    if bad_image:
        commands = [f"kubectl describe pod {pod_name} -n {namespace}",
                    f"kubectl get deployment catalogue -n {namespace} -o jsonpath='{{.spec.template.spec.containers[*].image}}'"]
    else:
        commands = [f"kubectl logs {pod_name} -n {namespace} --tail=120 --previous"]
    undo = f"kubectl rollout undo deployment/catalogue -n {namespace}"
    commands.append(undo)
    runs = []
    cfg.remediation.enabled = True
    cfg.remediation.recommend_only = False
    for command in commands:
        action, = [a for a in plan["suggestions"] if a["command"] == command and a["source"] == "kb"]
        template, = [a for a in raw["actions"] if a["command"].replace("<pod>", pod_name)
                     .replace("<deployment>", "catalogue").replace("<namespace>", namespace) == command]
        assert action["executable"] and not action.get("rollback_command")
        execution = {**body, "commands":[command], "rollback_commands":[]}
        assert post("/api/heal/execute", {**execution, "dry_run":True})["status"] == "dry_run"
        post("/api/heal/execute", {**execution, "dry_run":False, "approved":False}, 400)
        assert resources()["metadata"]["generation"] == dep["metadata"]["generation"]
        run = post("/api/heal/execute", {**execution, "dry_run":False, "approved":True})
        assert client.get(f"/api/heal/runs/{run['id']}").json() == run and run["action_success"] is True
        summary = {"action":template, "template_sha256":dashboard._heal_content_digest(template),
                   "run_id":run["id"], "status":run["status"]}
        if command != undo:
            assert run["status"] == "diagnostic_completed" and run["verification"]["recovered"] is None
            stdout = run["results"][0]["stdout"].strip()
            if not bad_image:
                assert stdout == "QA_CATALOGUE_CONFIG_INVALID"
                summary["previous_log_marker"] = stdout
            elif command.startswith("kubectl describe"):
                events = stdout.partition("Events:")[2]
                assert any("Failed" in line and bad_image in line and "connection refused" in line for line in events.splitlines())
                summary["event_reason"] = "Failed"
                summary["registry_error"] = "connection refused"
            else:
                assert stdout == bad_image
                summary["observed_image"] = stdout
            assert resources()["spec"] == dep["spec"]
            summary["station_http_after_query"] = http.get(url, timeout=6).status_code
            assert summary["station_http_after_query"] in (502, 503, 504)
        else:
            assert run["status"] == "succeeded" and run["verification"]["business_validation"] == "json_assertions"
            check, = [c for c in run["verification"]["checks"] if c["type"] == "business_http"]
            summary["samples"] = check["observations"]
            assert len(summary["samples"]) == 3 and all(s["status_code"] == 200 and s["assertions_passed"] for s in summary["samples"])
        runs.append(summary)
    restored = resources()
    digest = hashlib.sha256(json.dumps(restored["spec"]["template"], sort_keys=True).encode()).hexdigest()
    assert digest == baseline and restored["metadata"]["uid"] == deployment_uid and restored["spec"]["replicas"] == 1
    print(json.dumps({"recipe":fault, "recipe_sha256":dashboard._heal_content_digest(raw),
                      "library_revision":library["revision"], "skill":skill, "confidence":diagnosis["confidence"],
                      **evidence,
                      "fault_http":fault_http, "baseline_template_sha256":baseline, "restored_template_sha256":digest,
                      "actions":runs}))


def main(namespace, uid, token, port, mode="scale", baseline=None, deployment_uid=None, reference=None, manifest_digest=None):
    if not re.fullmatch(r"sre-station-[0-9a-f]{12}", namespace) or namespace != "sre-station-" + token[:12]:
        raise ValueError("Unexpected QA namespace")
    kube = ["kubectl", "--context=kubernetes-admin@kubernetes", "-n", namespace]
    def read(*args):
        return subprocess.check_output([*kube, *args], text=True, timeout=15).strip()

    def resources():
        ns = json.loads(read("get", "namespace", namespace, "-o", "json"))
        assert ns["metadata"]["uid"] == uid and ns["metadata"]["labels"]["qa-run"] == token
        return json.loads(read("get", "deploy", "catalogue", "-o", "json"))

    scope = {"namespace": namespace, "service": "catalogue", "deployment": "catalogue", "cluster_id": "default"}
    url = f"http://127.0.0.1:{int(port)}/api/v1/stationservice/stations"
    http = requests.Session()
    http.trust_env = False
    fault_http = http.get(url, timeout=6).status_code
    assert fault_http in (502, 503, 504)
    if mode == "repull":
        exercise_repull(scope, resources, read, http, url, deployment_uid, reference, manifest_digest)
        return
    if mode in {"crashloop", "image_pull"}:
        bad_image = f"127.0.0.1:1/qa/catalogue:{token}" if mode == "image_pull" else None
        exercise_release(scope, resources, read, http, url, fault_http, baseline, deployment_uid, bad_image)
        return
    dep = resources()
    assert mode in ("scale", "restart")
    assert dep["spec"]["replicas"] == (1 if mode == "restart" else 0)
    endpoint_command = "get endpoints catalogue -o json" if mode == "restart" else "get endpoints catalogue"
    endpoints = read(*endpoint_command.split())
    if mode == "restart":
        subsets = json.loads(endpoints)["subsets"]
        assert not any(s.get("addresses") for s in subsets) and any(s.get("notReadyAddresses") for s in subsets)
    else:
        assert "<none>" in endpoints.lower()
    observation = {"namespace": namespace, "cluster_id": "default", "command": endpoint_command,
                   "executed": True, "success": True, "sample": endpoints}
    observations = [observation]
    if mode == "restart":
        deployment_command = "get deployment catalogue"
        observations.append({**observation, "command":deployment_command, "sample":read(*deployment_command.split())})
    payload = {**scope, "message": f"Station query HTTP {fault_http}",
               "agent_evidence": {"agent_evidence_collection": {"commands": observations}}}
    result = http.post("http://127.0.0.1:19542/api/skills/k8s.service_unavailable/run",
                       json={"payload": payload, "stages": ["detect", "diagnose"], "dry_run": True}, timeout=45)
    result.raise_for_status()
    stages = result.json()["stages"]
    diagnosis = dict(stages["diagnose"]["output"])
    assert stages["detect"]["status"] == "matched" and diagnosis["fault_type"] == "ServiceUnavailable"
    # Forward the Skill's actual confidence and the measured Deployment spec.
    diagnosis["confidence"] = stages["diagnose"]["confidence"]
    body = {**scope, "diagnosis": diagnosis, "message": payload["message"]}
    cfg, client, post = recipe_api(scope, url)
    library = client.get("/api/heal/recipes").json()
    recipe = next(r for r in library["recipes"] if r["fault_type"] == diagnosis["fault_type"])
    before = post("/api/heal/suggest", body)
    assert not any(a["command"].startswith("kubectl scale ") for a in before["suggestions"])
    if mode == "restart":
        def pods():
            return json.loads(read("get", "pods", "-l", "app=catalogue", "-o", "json"))["items"]

        def ready_uid():
            candidates = [pod for pod in pods() if not pod["metadata"].get("deletionTimestamp")
                          and any(c["type"] == "Ready" and c["status"] == "True" for c in pod["status"]["conditions"])]
            assert len(candidates) == 1
            return candidates[0]["metadata"]["uid"]

        original_pod, = pods()
        assert any(c["type"] == "Ready" and c["status"] == "False" for c in original_pod["status"]["conditions"])
        command = f"kubectl rollout restart deployment/catalogue -n {namespace}"
        undo = f"kubectl rollout undo deployment/catalogue -n {namespace}"
        action, = [a for a in before["suggestions"] if a["source"] == "kb" and a["command"] == command]
        assert action["executable"] and action["rollback_command"] == undo and before["diagnosis_gate"]["ready"]
        template, = [a for a in recipe["actions"] if a["step"] == action["step"]
                     and a["command"].replace("<deployment>", "catalogue").replace("<namespace>", namespace) == command]
        execution = {**body, "commands": [command], "rollback_commands": [undo]}
        preview = post("/api/heal/execute", {**execution, "dry_run": True})
        assert preview["status"] == "dry_run"
        cfg.remediation.enabled = True
        cfg.remediation.recommend_only = False
        post("/api/heal/execute", {**execution, "dry_run": False, "approved": False}, 400)
        assert resources()["metadata"]["generation"] == dep["metadata"]["generation"]
        run = post("/api/heal/execute", {**execution, "dry_run": False, "approved": True})
        stored = client.get(f"/api/heal/runs/{run['id']}").json()
        assert stored == run and run["success"] is True and run["action_success"] is True
        assert run["status"] == "succeeded" and run["commands"] == [command] and len(run["results"]) == 1
        checked, = [c for c in run["verification"]["checks"] if c["type"] == "business_http"]
        observations = checked["observations"]
        assert len(observations) == 3 and all(o["status_code"] == 200 and o["assertions_passed"] for o in observations)
        restarted = resources()
        assert restarted["metadata"]["uid"] == dep["metadata"]["uid"] and restarted["spec"]["replicas"] == 1
        assert restarted["spec"]["template"] != dep["spec"]["template"]
        assert ready_uid() != original_pod["metadata"]["uid"]
        path = f"/api/heal/runs/{run['id']}/rollback"
        approval = {"dry_run": False, "approved": True}
        cfg.remediation.recommend_only = True
        post(path, approval, 409)
        assert resources()["metadata"]["generation"] == restarted["metadata"]["generation"]
        cfg.remediation.recommend_only = False
        rolled_back = post(path, approval)
        assert rolled_back["success"] and rolled_back["results"][0]["command"] == dashboard._apply_cluster_to_cmd(undo, scope["cluster_id"])
        read("rollout", "status", "deployment/catalogue", "--timeout=60s")
        restored = resources()
        assert restored["metadata"]["uid"] == dep["metadata"]["uid"] and restored["spec"] == dep["spec"]
        assert post(path, approval) == rolled_back
        assert resources()["metadata"]["generation"] == restored["metadata"]["generation"]
        raw = next(r for r in dashboard._load_heal_recipes() if r["fault_type"] == recipe["fault_type"])
        print(json.dumps({"recipe":recipe["fault_type"], "action":template, "library_revision":library["revision"],
            "recipe_sha256":dashboard._heal_content_digest(raw), "template_sha256":dashboard._heal_content_digest(template),
            "skill":"k8s.service_unavailable", "confidence":diagnosis["confidence"], "fault_http":fault_http,
            "desired_replicas":1, "action_source":action["source"], "preview":preview["status"], "unapproved_http":400,
            "run_id":run["id"], "business_samples":observations, "ready_pod_replaced":True,
            "policy_blocked_rollback_http":409, "original_spec_restored":True, "duplicate_rollback_unchanged":True,
            "generations":[obj["metadata"]["generation"] for obj in (dep,restarted,restored)]}))
        return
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
    def check_queries(healthy):
        original = resources()
        queries = {}
        for name, resource in (("endpoints", "service"), ("deployment", "deployment")):
            command = f"kubectl get {name} catalogue -n {namespace} -o wide"
            selected, = [a for a in plan["suggestions"] if a["source"] == "kb" and a["command"] == command]
            assert selected["executable"] and not selected.get("rollback_command")
            template, = [a for a in recipe["actions"] if a["command"].replace(f"<{resource}>", "catalogue")
                         .replace("<namespace>", namespace) == command]
            result = post("/api/heal/execute", {**body, "commands":[command], "dry_run":False, "approved":True})
            assert result["status"] == "diagnostic_completed" and result["action_success"] is True
            assert result["verification"]["recovered"] is None and result["verification"]["reason"] == "diagnostic_only"
            assert result["recovery_history_record"]["recorded"] is False
            assert client.get(f"/api/heal/runs/{result['id']}").json() == result
            (step,) = result["results"]
            rows = [line.split() for line in step["stdout"].splitlines() if line.strip()]
            assert step["ok"] and rows[0][0] == "NAME" and rows[1][0] == "catalogue"
            if name == "endpoints":
                shown = rows[1][rows[0].index("ENDPOINTS")]
                subsets = json.loads(read("get", "endpoints", "catalogue", "-o", "json")).get("subsets") or []
                expected = {f"{addr['ip']}:{port['port']}" for sub in subsets for addr in sub.get("addresses", [])
                            for port in sub["ports"]}
                assert len(expected) == int(healthy)
                assert (set(shown.split(",")) if expected else shown) == (expected or "<none>")
                observation = {"ready_endpoints":len(expected)}
            else:
                ready = rows[1][rows[0].index("READY")]
                assert ready == ("1/1" if healthy else "0/0")
                observation = {"ready_replicas":ready}
            queries[name] = {"action":template, "run_id":result["id"], "status":result["status"], **observation}
        current = resources()
        assert current["metadata"]["uid"] == original["metadata"]["uid"] and current["spec"] == original["spec"]
        assert current["metadata"]["generation"] == original["metadata"]["generation"]
        reply = http.get(url, timeout=6)
        if healthy:
            reply.raise_for_status()
            data = reply.json()
            assert reply.status_code == 200 and type(data["status"]) is int and data["status"] == 1 and data["data"][0]["name"]
        else:
            assert reply.status_code in (502, 503, 504)
        assert client.get("/api/heal/runs?filter=recovered").json()["runs"] == [
            r for r in client.get("/api/heal/runs").json()["runs"] if r["verification"].get("recovered") is True]
        return {"queries":queries, "station_http":reply.status_code, "generation":current["metadata"]["generation"]}

    before_queries = check_queries(False)
    current = resources()
    assert current["metadata"]["uid"] == dep["metadata"]["uid"] and current["spec"]["replicas"] == 0
    run = post("/api/heal/execute", {**execution, "dry_run":False, "approved":True})
    assert run["action_success"] is True and run["commands"] == [action["command"]]
    after = resources()
    assert after["metadata"]["uid"] == dep["metadata"]["uid"] and after["spec"]["replicas"] == 1
    def require_recovery(record):
        stored = client.get(f"/api/heal/runs/{record['id']}").json()
        assert stored == record and record["success"] is True and record["status"] == "succeeded"
        history = record.get("verification_history") or []
        initial = record.get("initial_verification") or record["verification"]
        def business_codes(check):
            probe, = [item for item in check["checks"] if item["type"] == "business_http"]
            return [obs["status_code"] for obs in probe["observations"]]
        first, latest = business_codes(initial), business_codes(record["verification"])
        assert latest == [200] * 3
        if history:
            assert len(history) == 1 and initial == history[0]["verification"]
            assert first[-1] in (502, 503, 504) and not record["recovery_history_record"]["recorded"]
        else:
            assert first == latest
        assert record["verification"]["business_validation"] == "json_assertions"
        assert len(record["results"]) == 1
        return {"run_id": record["id"], "initial": first, "recheck": latest if history else [], "status": record["status"]}

    first_receipt = require_recovery(run)
    verification = run.get("initial_verification") or run["verification"]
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
    after_queries = check_queries(True)
    rollback_path = f"/api/heal/runs/{run['id']}/rollback"
    rollback_body = {"dry_run":False, "approved":True}
    cfg.remediation.recommend_only = True
    post(rollback_path, rollback_body, 409)
    assert resources()["spec"]["replicas"] == 1
    cfg.remediation.recommend_only = False
    undo = post(rollback_path, rollback_body)
    expected_undo = dashboard._apply_cluster_to_cmd(action["rollback_command"], scope["cluster_id"])
    assert undo["success"] and undo["results"][0]["command"] == expected_undo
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
        "diagnostic_checks":{"fault":before_queries, "healthy":after_queries},
        "first_healthy_window":healthy_samples, "policy_blocked_rollback_http":409,
        "recorded_rollback_completed":True, "rollback_samples":rollback_samples,
        "duplicate_rollback_generation_unchanged":True, "final_run":final["id"],
        "rechecks":[first_receipt, require_recovery(final)],
        "final_initial_verification_status":"failed" if final.get("verification_history") else final["status"],
        "initial_verification_status":"failed" if run.get("verification_history") else run["status"],"initial_business_reason":verification.get("reason"),
        "initial_business_samples":[{"http":s.get("status_code"),"assertions":s.get("assertions_passed")}
                                    for s in business.get("observations", [])]}))


if __name__ == "__main__":
    main(*sys.argv[1:])

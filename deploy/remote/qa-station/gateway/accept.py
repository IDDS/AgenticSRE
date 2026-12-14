"""Run the station gateway acceptance from the QA host. All mutations are in a new namespace."""
import argparse
import hashlib
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request
import uuid


HERE = Path(__file__).resolve().parent
KUBE = ["kubectl", "--context=kubernetes-admin@kubernetes"]
STATIONS = "/api/v1/stationservice/stations"
ROUTES = "/api/v1/routeservice/routes"
HTTP = build_opener(ProxyHandler({}))


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def kube(*args, body=None, timeout=35):
    output = subprocess.run([*KUBE, *args], input=json.dumps(body) if body else None,
                            text=True, stdout=subprocess.PIPE, check=True, timeout=timeout)
    return output.stdout


def workload(role, node, catalogue_replicas=2):
    container = {"name": "gateway", "image": "nginx:1.27-alpine", "imagePullPolicy": "Never",
                 "command": ["nginx", "-c", "/config/" + role + ".conf", "-g", "daemon off;"],
                 "resources": {"requests": {"cpu": "10m", "memory": "12Mi"}, "limits": {"cpu": "250m", "memory": "64Mi"}},
                 "securityContext": {"runAsNonRoot": True, "runAsUser": 101, "allowPrivilegeEscalation": False,
                                     "capabilities": {"drop": ["ALL"]}},
                 "volumeMounts": [{"name": "config", "mountPath": "/config", "readOnly": True}]}
    if role == "catalogue":
        check = {"exec": {"command": ["sh", "-c", "test ! -e /tmp/catalogue-unavailable"]}, "periodSeconds": 2}
        container.update(readinessProbe={**check, "failureThreshold": 1}, livenessProbe={**check, "failureThreshold": 15})
    else:
        container["readinessProbe"] = {"tcpSocket": {"port": 8080}, "periodSeconds": 2}
    spec = {"nodeSelector": {"kubernetes.io/hostname": node}, "automountServiceAccountToken": False,
            "terminationGracePeriodSeconds": 2, "containers": [container],
            "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
            "volumes": [{"name": "config", "configMap": {"name": "gateway"}}]}
    labels = {"app": role}
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": role},
            "spec": {"replicas": catalogue_replicas if role == "catalogue" else 1, "selector": {"matchLabels": labels},
                     "template": {"metadata": {"labels": labels}, "spec": spec}}}


def sample(base, path):
    try:
        with HTTP.open(base + path, timeout=6) as response:
            body = json.load(response)
            items = body.get("data")
            valid = type(body.get("status")) is int and body["status"] == 1 and isinstance(items, list) and bool(items)
            if valid and path == STATIONS:
                valid = isinstance(items[0], dict) and bool(items[0].get("name"))
            return response.status, valid, response.headers.get("X-QA-Replica")
    except HTTPError as error:
        with error:
            return error.code, False, error.headers.get("X-QA-Replica")


def until(description, observe, timeout=75):
    end = time.monotonic() + timeout
    while True:
        value = observe()
        if value:
            return value
        if time.monotonic() >= end:
            raise RuntimeError("Timeout: " + description)
        time.sleep(.5)


def request_api(path, data=None):
    request = Request("http://127.0.0.1:19541" + path,
                      data=json.dumps(data).encode() if data else None,
                      headers={"Content-Type": "application/json"})
    with HTTP.open(request, timeout=15) as response:
        return json.load(response)


def run(receipt, save, diagnose, approval_image=None, recipe_image=None, restart_image=None, crashloop_image=None, image_pull_image=None, repull_image=None):
    release_image = crashloop_image or image_pull_image or repull_image
    exercise_image = recipe_image or restart_image or release_image
    if approval_image or exercise_image:
        # Pin the local image before mutating the disposable namespace. Tags can move.
        image_id = subprocess.check_output(
            ["docker", "image", "inspect", "--format={{.Id}}", "--", approval_image or exercise_image],
            timeout=15, text=True).strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            raise RuntimeError("Could not resolve a unique QA image")
        receipt["image_id"] = image_id
    replicas = 1 if exercise_image else 2
    token = uuid.uuid4().hex
    ns = "sre-station-" + token[:12]
    receipt["namespace"] = ns
    cached = json.loads(kube("get", "pods", "-n", "opsskill-exp", "-o", "json"))
    node = next(p["spec"]["nodeName"] for p in cached["items"] if p["status"].get("phase") == "Running"
                and any(c["image"] == "nginx:1.27-alpine" for c in p["spec"]["containers"]))
    receipt["node"] = node
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns, "labels": {"qa-run": token}}}
    created = json.loads(kube("create", "-f", "-", "-o", "json", body=namespace))
    uid = created["metadata"]["uid"]

    def cleanup():
        current = json.loads(kube("get", "ns", ns, "-o", "json"))
        if current["metadata"]["uid"] != uid or current["metadata"]["labels"].get("qa-run") != token:
            raise RuntimeError("Temporary namespace identity changed")
        kube("delete", "--raw", "/api/v1/namespaces/" + ns, "-f", "-",
             body={"apiVersion":"v1", "kind":"DeleteOptions", "preconditions":{"uid":uid}})
        kube("wait", "--for=delete", "namespace/" + ns, "--timeout=90s", timeout=100)
        receipt["namespace_removed"] = True
        save()

    def local(*args, **kwargs):
        return kube("-n", ns, *args, **kwargs)

    def ready_endpoints():
        slices = json.loads(local("get", "endpointslices", "-l", "kubernetes.io/service-name=catalogue", "-o", "json"))
        if not slices["items"]:
            raise RuntimeError("Missing EndpointSlice")
        return {ep["targetRef"]["name"] for sl in slices["items"] for ep in (sl.get("endpoints") or [])
                 if ep["conditions"].get("ready") is True and not ep["conditions"].get("terminating")}

    def status():
        ready = ready_endpoints()
        pods = json.loads(local("get", "pods", "-l", "app=catalogue", "-o", "json"))
        return ready, {p["metadata"]["name"]: p["status"]["containerStatuses"][0]["restartCount"] for p in pods["items"]}

    with ExitStack() as stack:
        stack.callback(cleanup)
        save()
        configs = {name: (HERE / name).read_text() for name in ("entry.conf", "catalogue.conf")}
        local("create", "-f", "-", body={"apiVersion":"v1", "kind":"ConfigMap", "metadata":{"name":"gateway"}, "data":configs})
        local("create", "-f", "-", body={"apiVersion":"v1","kind":"Service","metadata":{"name":"catalogue"},
                                         "spec":{"selector":{"app":"catalogue"},"ports":[{"port":8080}]}})
        for role in ("catalogue", "entry"):
            deployment = workload(role, node, replicas)
            if role == "catalogue" and release_image:
                deployment["spec"]["strategy"] = {"type": "Recreate"}
            if role == "catalogue" and restart_image:
                # Keep the injected Pod fault until the selected recipe replaces it.
                del deployment["spec"]["template"]["spec"]["containers"][0]["livenessProbe"]
            local("create", "-f", "-", body=deployment)
            local("rollout", "status", "deploy/" + role, "--timeout=75s", timeout=85)
        log = stack.enter_context(tempfile.TemporaryFile())
        forward = subprocess.Popen([*KUBE, "-n", ns, "port-forward", "--address=127.0.0.1", "deployment/entry", ":8080"],
                                   stdout=log, stderr=subprocess.STDOUT)
        def stop_forward():
            forward.terminate()
            forward.wait(timeout=10)
        stack.callback(stop_forward)
        def bound_port():
            if forward.poll() is not None:
                raise RuntimeError("Entry port forward exited")
            return re.search(rb"Forwarding from 127\.0\.0\.1:(\d+)", os.pread(log.fileno(), 4096, 0))
        port = until("entry port", bound_port, 20).group(1).decode()
        base = "http://127.0.0.1:" + port
        pods, initial = status()
        if len(pods) != replicas or set(initial) != pods:
            raise RuntimeError(f"Expected {replicas} ready catalogue replicas")
        def window(label, expected, healthy=True):
            seen, samples, streak = set(), [], 0
            measurement = {"started": utc_now(), "samples": samples}
            receipt[label] = measurement
            for _ in range(45):
                code, valid, pod = sample(base, STATIONS)
                control_code, control_valid, _ = sample(base, ROUTES)
                samples.append({"at": utc_now(), "station_http": code, "station_valid": valid,
                                "replica": pod, "route_http": control_code, "route_valid": control_valid})
                save()
                if not control_valid:
                    raise RuntimeError(f"{label}: independent route query failed")
                matched = valid and pod in expected if healthy else code in (502, 503, 504) and not pod
                if matched:
                    streak += 1
                    if pod:
                        seen.add(pod)
                    if streak >= 3 and seen == expected:
                        measurement.update(ended=utc_now(), serving_replicas=sorted(seen))
                        save()
                        return
                else:
                    streak = 0
                    seen.clear()
                time.sleep(.2)
            raise RuntimeError(f"{label}: expected routing state did not stabilize")

        def fail(pod):
            local("exec", pod, "--", "touch", "/tmp/catalogue-unavailable")
        def recovered(counts):
            ready, now = status()
            return now if ready == pods and all(now[p] > n for p,n in counts.items()) else None

        window("baseline", pods)
        if repull_image:
            from pull_registry import serve_image
            reference, manifest_digest = serve_image(local, KUBE, ns, node, token, workload)
        if approval_image or exercise_image:
            phase = "readiness_failure" if restart_image else "scale_zero"
            if release_image:
                phase = "crashloop" if crashloop_image else "image_pull"
                previous = json.loads(local("get", "deploy/catalogue", "-o", "json"))
                baseline = hashlib.sha256(json.dumps(previous["spec"]["template"], sort_keys=True).encode()).hexdigest()
                patch = [{"op":"test", "path":"/metadata/uid", "value":previous["metadata"]["uid"]}]
                container_path = "/spec/template/spec/containers/0/"
                if crashloop_image:
                    changes = {"command":["sh", "-c", "echo QA_CATALOGUE_CONFIG_INVALID >&2; exit 42"]}
                elif repull_image:
                    phase = "repull"
                    changes = {"image":reference, "imagePullPolicy":"Always"}
                else:
                    changes = {"image":f"127.0.0.1:1/qa/catalogue:{token}", "imagePullPolicy":"IfNotPresent"}
                patch.extend({"op":"replace", "path":container_path + key, "value":value} for key, value in changes.items())
                local("patch", "deploy/catalogue", "--type=json", "-p", json.dumps(patch))
            elif restart_image:
                fail(next(iter(pods)))
            else:
                local("scale", "deployment/catalogue", f"--current-replicas={replicas}", "--replicas=0")
            until("fault removed service endpoints", lambda: not ready_endpoints())
            window(phase, set(), healthy=False)
            if diagnose:
                result = request_api("/api/rca/run", {"cluster_id":"default", "namespace":ns,
                    "diagnosis_runtime":"multi_agent", "query":f"请只读调查命名空间 {ns} 的 Service/catalogue。"
                    f"从 {receipt[phase]['started']} 至 {receipt[phase]['ended']} 车站查询失败，"
                    "同入口路由目录查询正常，请根据实际工作负载和端点取证。"})
                receipt["rca_id"] = result["run_id"]
                save()
                def complete():
                    run = request_api("/api/rca/" + receipt["rca_id"])
                    return run["status"] if run["status"] in {"completed","failed","cancelled","expired"} else None
                receipt["rca_status"] = until("read-only RCA", complete, 420)
                save()
            args = ["docker", "run", "--rm", "--pull=never", "--network=host", "--tmpfs", "/app/data",
                    "--tmpfs", "/app/logs", "-v", f"{Path.home()}/.kube/config:/root/.kube/config:ro",
                    "-e", "PYTHONPATH=/app", "-i", image_id, "python", "-", ns, uid, token, port]
            if restart_image:
                args.append("restart")
            if release_image:
                args.extend([phase, baseline, previous["metadata"]["uid"]])
            if repull_image:
                args.extend([reference, manifest_digest])
            script = "recipe_recovery.py" if exercise_image else "approved_recovery.py"
            with (HERE / script).open() as source:
                output = subprocess.run(args, stdin=source, stdout=subprocess.PIPE, text=True, timeout=420 if repull_image else 240, check=True)
            receipt["recipe_execution" if exercise_image else "approved_execution"] = json.loads(output.stdout)
            save()
            local("rollout", "status", "deploy/catalogue", "--timeout=75s", timeout=85)
            def restored():
                ready, _ = status()
                return ready if len(ready) == replicas else None
            window("approved_recovery", until("restored endpoints", restored))
            return
        one = sorted(pods)[0]
        fail(one)
        until("one endpoint withdrawn", lambda: status()[0] == pods - {one})
        window("single_failure", pods - {one})
        counts = until("kubelet restored first replica", lambda: recovered({one:initial[one]}), 90)
        window("single_recovery", pods)

        for pod in sorted(pods):
            fail(pod)
        until("both endpoints withdrawn", lambda: not status()[0])
        window("total_failure", set(), healthy=False)
        if diagnose:
            failure = receipt["total_failure"]
            codes = sorted({s["station_http"] for s in failure["samples"]})
            result = request_api("/api/rca/run", {"cluster_id":"default", "namespace":ns, "diagnosis_runtime":"multi_agent",
                "query":f"请只读取证，调查命名空间 {ns} 中 Service/catalogue 的业务入口。"
                        f"从 {failure['started']} 至 {failure['ended']} 观测到 HTTP {codes}。"
                        "同入口路由目录正常，请区分当前状态和故障窗口。"})
            receipt["rca_id"] = result["run_id"]
            save()
        final = until("kubelet restored both replicas", lambda: recovered(counts), 100)
        window("total_recovery", pods)
        receipt["restarts"] = {"before":initial,"after_single_failure":counts,"after_total_failure":final}
        save()
        if diagnose:
            def terminal():
                record = request_api("/api/rca/" + receipt["rca_id"])
                return record if record["status"] in {"completed", "failed", "cancelled", "expired"} else None
            record = until("RCA terminal status", terminal, 360)
            receipt["rca_status"] = record["status"]
            save()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--diagnose", action="store_true", help="submit the measured outage to the QA RCA API")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--recipe-image", help="run the ServiceUnavailable recipe against the temporary single-replica deployment")
    mode.add_argument("--restart-image", help="exercise the selected rollout restart and undo against an unready QA Pod")
    mode.add_argument("--crashloop-image", help="exercise previous-container logs and undo a broken QA release")
    mode.add_argument("--repull-image", help="verify restart with the same unavailable and then published registry tag")
    mode.add_argument("--image-pull-image", help="observe a real kubelet pull failure and undo the broken QA release")
    mode.add_argument("--approval-image", help="locally built QA image for the isolated approved-execution case")
    args = parser.parse_args()
    with args.output.open("x") as stream:
        receipt = {"started":utc_now()}
        def save():
            stream.seek(0)
            json.dump(receipt, stream, indent=2)
            stream.truncate()
            stream.flush()
        def terminate(signum, frame):
            raise SystemExit(128 + signum)
        signal.signal(signal.SIGTERM, terminate)
        run(receipt, save, args.diagnose, args.approval_image, args.recipe_image, args.restart_image, args.crashloop_image, args.image_pull_image, args.repull_image)
        receipt["completed"] = utc_now()
        save()

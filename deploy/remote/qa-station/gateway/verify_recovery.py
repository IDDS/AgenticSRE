"""Read-only acceptance for approved recovery. Does not certify model accuracy or autonomous healing."""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re

SCENARIOS = {
    "recipe": ("scale_zero", "ServiceUnavailable"),
    "restart": ("readiness_failure", "ServiceUnavailable"),
    "crashloop": ("crashloop", "PodCrashLoop"),
    "image-pull": ("image_pull", "ImagePullError"),
    "repull": ("repull", "ImagePullError"),
}
DOWN = (502, 503, 504)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def verify_window(window, healthy):
    samples = window["samples"]
    require(len(samples) >= 3, "too few business samples")
    require(all(r["route_http"] == 200 and r["route_valid"] is True for r in samples),
            "independent control failed")
    start, end = (datetime.fromisoformat(window[k]) for k in ("started", "ended"))
    previous = start
    for row in samples:
        at = datetime.fromisoformat(row["at"])
        require(previous < at <= end, "sample outside observation window or repeated")
        previous = at
    for row in samples[-3:]:
        require(row["station_valid"] is healthy and row["station_http"] in ((200,) if healthy else DOWN),
                "business state did not stabilize")
        require(bool(row["replica"]) is healthy, "inconsistent serving replica")
    return start, end


def verify_responses(samples):
    require([s["sample"] for s in samples] == [1, 2, 3] and all(s["status_code"] == 200 and s["assertions_passed"] is True
                                      and s["passed"] is True for s in samples), "business assertion failed")


def verify_action(mode, record):
    if mode in ("recipe", "restart"):
        require(record["unapproved_http"] == 400 and record["policy_blocked_rollback_http"] == 409,
                "approval or rollback protection missing")
        require(record["action_source"] == "kb", "missing library action")
    if mode == "recipe":
        require(record["dry_run_status"] == "dry_run" and record["action_completed"] is True and
                record["deployment_uid_unchanged"] is True and record["recorded_rollback_completed"] is True
                and record["duplicate_rollback_generation_unchanged"] is True, "scale rollback failed")
        undo = record["rollback_samples"]
        require(len(undo) == 3 and all(s["station"] in DOWN and s["route"] == 200 for s in undo),
                "scale rollback not observed")
        checks = record["rechecks"]
        require(len(checks) == 2, "need both scale runs")
        for check in checks:
            initial, retry = check["initial"], check["recheck"]
            require(check["status"] == "succeeded" and initial and
                    ((not retry and initial == [200] * 3) or (initial[-1] in DOWN and retry == [200] * 3)),
                    "scale verification incomplete")
        ids = [c["run_id"] for c in checks]
        require(ids == [record["approved_run"], record["final_run"]], "unrelated verification")
        return ids
    if mode == "restart":
        verify_responses(record["business_samples"])
        require(record["preview"] == "dry_run" and record["ready_pod_replaced"] is True and
                record["original_spec_restored"] is True and record["duplicate_rollback_unchanged"] is True,
                "restart or rollback not observed")
        return [record["run_id"]]
    if mode == "repull":
        failed, success = record["unavailable"], record["published"]
        require(failed["manifest_http"] == 404 and failed["station_http"] in DOWN and
                failed["action_success"] is True and failed["status"] == "failed",
                "unavailable registry reported as recovery")
        require(success["manifest_http"] == 200 and success["status"] == "succeeded" and
                success["action_success"] is True and success["pulled_event"] is True and
                re.fullmatch(r"sha256:[0-9a-f]{64}", record["manifest_digest"]) and
                success["image_id"].split("@")[-1] == record["manifest_digest"], "pull not verified")
        verify_responses(success["samples"])
        return [failed["run_id"], success["run_id"]]
    expected = ("CrashLoopBackOff",) if mode == "crashloop" else ("ErrImagePull", "ImagePullBackOff")
    require(record["waiting_reason"] in expected, "wrong kubelet fault")
    actions = record["actions"]
    require(len(actions) >= 2 and actions[-1]["status"] == "succeeded" and
            all(a["status"] == "diagnostic_completed" and a["station_http_after_query"] in DOWN
                for a in actions[:-1]), "diagnostic commands must not count as restoration")
    verify_responses(actions[-1]["samples"])
    require(re.fullmatch(r"[0-9a-f]{64}", record["baseline_template_sha256"]) and
            record["baseline_template_sha256"] == record["restored_template_sha256"], "template drift")
    return [a["run_id"] for a in actions]


def verify_suite(directory, image_id):
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", image_id), "invalid candidate image ID")
    namespaces, runs, cases = set(), set(), {}
    revision = None
    for mode, (fault, recipe) in SCENARIOS.items():
        try:
            raw = (directory / (mode + ".json")).read_bytes()
            data = json.loads(raw)
            require(data["image_id"] == image_id, "different candidate image")
            ns = data["namespace"]
            require(isinstance(ns, str) and ns and ns not in namespaces and data["namespace_removed"] is True,
                    "reused namespace or cleanup incomplete")
            namespaces.add(ns)
            last = datetime.fromisoformat(data["started"])
            for key in ("baseline", fault, "approved_recovery"):
                start, end = verify_window(data[key], key != fault)
                require(last <= start, "overlapping windows")
                last = end
            require(last <= datetime.fromisoformat(data["completed"]), "invalid completion time")
            action = data["recipe_execution"]
            require(action["recipe"] == recipe, "unexpected recipe")
            current = action["library_revision"]
            require(re.fullmatch(r"[0-9a-f]{64}", current) and revision in (None, current),
                    "inconsistent library revision")
            revision = current
            ids = verify_action(mode, action)
            for run in ids:
                require(isinstance(run, str) and run and run not in runs, "duplicate or missing action ID")
                runs.add(run)
            cases[fault] = {"run_ids": ids, "started": data["started"], "completed": data["completed"],
                            "receipt_sha256": hashlib.sha256(raw).hexdigest()}
        except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
            raise ValueError(f"{mode}: {exc}") from exc
    return {"scope": "approved_recovery", "image_id": image_id, "library_revision": revision,
            "cases": cases, "model_accuracy_verified": False, "autonomous_healing_verified": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--image-id", required=True, help="Candidate Docker image ID, including sha256:")
    args = parser.parse_args()
    try:
        print(json.dumps(verify_suite(args.directory, args.image_id), indent=2))
    except ValueError as error:
        parser.error(str(error))

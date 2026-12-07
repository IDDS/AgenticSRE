"""Read-only live QA check. Run with the Dashboard environment and PYTHONPATH=/app."""
import copy
import json

from agents.service_endpoint_detector import inspect_service_endpoints
from recovery_verification import verification_contract, verify_business_recovery
from tools import build_tool_registry
from web_app.app import _cluster_scoped_config, _load_fault_targets


def main():
    namespace, service, cluster_id = "rca-semantic-tt", "ts-station-service", "default"
    _load_fault_targets()
    cfg = _cluster_scoped_config(cluster_id)
    if cfg.kubernetes.cluster_id != cluster_id:
        raise RuntimeError("QA cluster profile unavailable")
    registry = build_tool_registry(cfg, isolated=True)
    kubectl = registry.get("kubectl")
    response = kubectl.execute(command="get service ts-station-service -o json", namespace=namespace)
    if not response.success:
        raise RuntimeError("Service discovery failed")
    resource = json.loads(response.data) if isinstance(response.data, str) else response.data
    uid = resource["metadata"]["uid"]
    endpoint = inspect_service_endpoints(kubectl, namespace, service, uid)
    if endpoint.get("status") != "healthy":
        raise RuntimeError("No verified ready endpoint for the discovered Service UID")
    infrastructure = {"status": "verified", "recovered": True, "checks": [endpoint]}
    scope = {"cluster_id": cluster_id, "namespace": namespace, "service": service}
    profiles = cfg.remediation.business_recovery_probes
    if verification_contract(profiles=profiles, **scope)["verification_level"] != "json_assertions":
        raise RuntimeError("Exact QA business contract missing or ambiguous")
    result = verify_business_recovery(infrastructure, profiles=profiles, **scope)
    observations = result["checks"][-1].get("observations", [])
    if (result.get("business_validation") != "json_assertions" or result.get("recovered") is not True
            or len(observations) != 3 or not all(row.get("assertions_passed") is True for row in observations)):
        raise RuntimeError("Station catalogue check failed: " + str(result.get("reason")))

    # Change only the in-memory expectation and use the same live read-only endpoint.
    profile = copy.deepcopy(next(p for p in profiles if all(p.get(k) == v for k, v in scope.items())))
    profile["json_assertions"] = [{"path": ["status"], "op": "equals", "value": -1}]
    control = verify_business_recovery(infrastructure, profiles=[profile], **scope)
    sample = control["checks"][-1]["observations"][0]
    if control["recovered"] is not False or sample["status_code"] != 200 or sample["assertions_passed"] is not False:
        raise RuntimeError("Negative JSON control failed")
    print(json.dumps({**scope, "ready_endpoints": endpoint["ready_endpoints"],
                      "status_codes": [row["status_code"] for row in observations],
                      "business_validation": result["business_validation"],
                      "contract": result["verification_fingerprint"], "negative_control": control["reason"]}))


if __name__ == "__main__":
    main()

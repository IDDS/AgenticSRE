"""Bound CPU pressure observations to live, ready Kubernetes Service backends."""

import re
import time

from agents.evidence import make_evidence_item
from agents.metric_anomaly_detector import DEFAULT_THRESHOLDS
from agents.pod_metric_queries import backend_cpu_pressure_ratio
from agents.service_endpoint_detector import observe_service_backend_pods

CPU_THROTTLE_SIGNAL = 'service_backend_cpu_throttle'


def observe_service_cpu_pressure(registry, namespace, service, thresholds):
    if registry is None or not namespace or not service:
        return []
    prom = registry.get('prometheus')
    kubectl = registry.get('kubectl')
    if prom is None or kubectl is None:
        return []
    backend = observe_service_backend_pods(kubectl, namespace, service)
    pods = backend.get('ready_pods', [])[:32]
    if backend.get('status') != 'healthy' or not pods:
        return []

    def setting(name, maximum):
        value = thresholds.get(name)
        return value if type(value) in (int, float) and 0 <= value <= maximum else DEFAULT_THRESHOLDS[name]

    pod_pattern = '|'.join(re.escape(name) for name in sorted({name for name, _ in pods}))
    warning = setting('cfs_throttle_warn', 1)
    query = backend_cpu_pressure_ratio(
        namespace, pod_pattern, min_age_seconds=setting('cfs_min_pod_age_s', 600),
        min_utilization=setting('cfs_min_cpu_utilization', 1))
    try:
        result = prom.execute(query=query, max_results=len(pods))
    except (OSError, TimeoutError):
        return []
    if (result is None or not result.success or not isinstance(result.data, dict) or result.data.get('truncated')
            or result.data.get('has_warnings') or not isinstance(result.data.get('results'), list)):
        return []
    now = time.time()
    observations = []
    for row in result.data['results']:
        metric = row.get('metric') if isinstance(row, dict) else None
        if not isinstance(metric, dict) or metric.get('namespace') != namespace:
            continue
        pod, pod_uid = metric.get('pod'), metric.get('pod_uid')
        if (pod, pod_uid) not in pods:
            continue
        try:
            timestamp, ratio = (float(value) for value in row['value'])
        except (TypeError, KeyError, ValueError, OverflowError):
            continue
        if not (now - 60 <= timestamp <= now + 5 and 0 < ratio <= 1 and ratio >= warning):
            continue
        observations.append({
            'signal': CPU_THROTTLE_SIGNAL, 'namespace': namespace, 'service': service,
            'service_uid': backend['service_uid'], 'service_resource_version': backend['service_resource_version'],
            'pod': pod, 'pod_uid': pod_uid, 'cpu_throttle_ratio': ratio, 'timestamp': timestamp,
            'collected_at': now, 'threshold': warning,
        })
    return observations


def describe_service_cpu_pressure(observation):
    return (f"Service/{observation['service']} 的就绪后端 Pod/{observation['pod']} "
            f"近一分钟 CPU 配额节流周期占比 {observation['cpu_throttle_ratio']:.1%}，"
            f"阈值 {observation['threshold']:.1%}。该读数描述资源压力，"
            "业务影响仍需结合同窗的延迟、错误率或探测结果核对。")


def cpu_pressure_evidence_item(observation, cluster_id):
    return make_evidence_item(
        CPU_THROTTLE_SIGNAL, describe_service_cpu_pressure(observation), service=observation['pod'],
        source='Prometheus with Kubernetes EndpointSlice and Pod UID',
        timestamp=str(observation['timestamp']),
        raw_ref={**observation, 'cluster_id': cluster_id, 'kind': 'Pod',
                 'name': observation['pod'], 'uid': observation['pod_uid']})

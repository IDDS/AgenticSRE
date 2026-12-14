"""Bound CPU pressure observations to live, ready Kubernetes Service backends."""

import math
import re
import time

from agents.evidence import make_evidence_item
from agents.metric_anomaly_detector import DEFAULT_THRESHOLDS
from agents.pod_metric_queries import backend_cpu_samples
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
    query = backend_cpu_samples(
        namespace, pod_pattern, min_age_seconds=setting('cfs_min_pod_age_s', 600),
        min_utilization=setting('cfs_min_cpu_utilization', 1))
    try:
        # A terminating incarnation may still appear in the cgroup window.
        result = prom.execute(query=query, max_results=6 * len(pods))
    except (OSError, TimeoutError):
        return []
    if (result is None or not result.success or not isinstance(result.data, dict) or result.data.get('truncated')
            or result.data.get('has_warnings') or not isinstance(result.data.get('results'), list)):
        return []
    now = time.time()
    observations = []
    context = {}
    for row in result.data['results']:
        metric = row.get('metric') if isinstance(row, dict) else None
        if not isinstance(metric, dict) or metric.get('namespace') != namespace:
            continue
        pod, pod_uid = metric.get('pod'), metric.get('pod_uid')
        if (pod, pod_uid) not in pods:
            continue
        try:
            timestamp, value = (float(v) for v in row['value'])
        except (TypeError, KeyError, ValueError, OverflowError):
            continue
        if not (now - 60 <= timestamp <= now + 5 and math.isfinite(value)):
            continue
        sample = metric.get('cpu_sample')
        if sample is not None:
            if sample in ('usage', 'limit'):
                context.setdefault((pod, pod_uid, timestamp), {}).setdefault(sample, []).append(value)
            continue
        ratio = value
        if not (0 < ratio <= 1 and ratio >= warning):
            continue
        observations.append({
            'signal': CPU_THROTTLE_SIGNAL, 'namespace': namespace, 'service': service,
            'service_uid': backend['service_uid'], 'service_resource_version': backend['service_resource_version'],
            'pod': pod, 'pod_uid': pod_uid, 'cpu_throttle_ratio': ratio, 'timestamp': timestamp,
            'collected_at': now, 'threshold': warning,
        })
    for row in observations:
        values = context.get((row['pod'], row['pod_uid'], row['timestamp']), {})
        if len(values.get('usage', [])) == len(values.get('limit', [])) == 1:
            row.update(cpu_quota_context(values['usage'][0], values['limit'][0]))
    return observations


def cpu_quota_context(usage, limit):
    """Derive the ratio from both inputs, never from the throttled-period share."""
    if (any(type(v) not in (float, int) or not 0 <= v <= 1e12 for v in (usage, limit))
            or limit == 0 or not math.isfinite(usage / limit)):
        return {}
    return dict(cpu_usage_cores=usage, cpu_reported_limit_cores=limit, cpu_limit_ratio=usage / limit)


def describe_service_cpu_pressure(observation):
    context = cpu_quota_context(observation.get('cpu_usage_cores'), observation.get('cpu_reported_limit_cores'))
    reference = "缺少同窗配额参照，不能仅凭绝对核数判定低负载。"
    if context:
        reference = (f"同窗 Pod 平均用量 {context['cpu_usage_cores']:.4g} 核，"
                     f"已上报的容器 CPU 限额合计 {context['cpu_reported_limit_cores']:.4g} 核，"
                     f"用量与该合计之比 {context['cpu_limit_ratio']:.1%}，与节流周期占比含义不同。")
    return (f"Service/{observation['service']} 的就绪后端 Pod/{observation['pod']} "
            f"近一分钟 CPU 配额节流周期占比 {observation['cpu_throttle_ratio']:.1%}，"
            f"阈值 {observation['threshold']:.1%}。{reference}该读数描述资源压力，"
            "业务影响仍需结合同窗的延迟、错误率或探测结果核对。")


def cpu_pressure_evidence_item(observation, cluster_id):
    return make_evidence_item(
        CPU_THROTTLE_SIGNAL, describe_service_cpu_pressure(observation), service=observation['pod'],
        source='Prometheus with Kubernetes EndpointSlice and Pod UID',
        timestamp=str(observation['timestamp']),
        raw_ref={**observation, 'cluster_id': cluster_id, 'kind': 'Pod',
                 'name': observation['pod'], 'uid': observation['pod_uid']})

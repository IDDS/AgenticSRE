"""Report Kubernetes Service findings from observed identities and live state."""
from datetime import datetime, timezone
import re

from agents.evidence import make_evidence_item
from agents.pod_state_evidence import current_oom_container, problem_containers
from agents.service_endpoint_detector import inspect_service_endpoints
from skill_runtime.service_topology import matches_selector


_SERVICE_REF = re.compile(r'(?<![\w/])Service/([a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?)(?![a-z0-9.-])', re.IGNORECASE | re.ASCII)
_WAITING = {
    'ErrImagePull': ('image_pull', '镜像拉取失败'),
    'ImagePullBackOff': ('image_pull', '镜像拉取失败'),
    'CrashLoopBackOff': ('crashloop', '容器反复退出并进入重启退避'),
    'CreateContainerConfigError': ('container_configuration', '容器运行配置无法解析'),
}


def _sample_age(later, earlier):
    try:
        return (later - datetime.fromisoformat(earlier.replace('Z', '+00:00'))).total_seconds()
    except (ValueError, TypeError, AttributeError):
        return float('inf')


def _follows_inventory(observation, pod, now):
    if observation.get('resource_version') == pod['metadata'].get('resourceVersion'):
        return True
    observed_at = observation.get('observed_at')
    if not 0 <= _sample_age(now, observed_at) <= 120:
        return False
    observation_time = datetime.fromisoformat(observed_at.replace('Z', '+00:00'))
    return 0 <= _sample_age(observation_time, pod.get('observed_at')) <= 15


def _pod_mechanism(pod, items, namespace, now):
    meta = pod['metadata']
    observations = [i for i in items if i.get('raw_ref', {}).get('pod_uid') == meta['uid']
                    and i['raw_ref'].get('namespace') == namespace
                    and i['raw_ref'].get('name') == meta['name']]
    waiting = [raw for raw in problem_containers([pod], namespace) if raw.get('state') == 'waiting']
    waiting.extend(i['raw_ref'] for i in observations if i.get('signal_type') == 'pod_waiting_state'
                   and i['raw_ref'].get('state') == 'waiting'
                   and _follows_inventory(i['raw_ref'], pod, now))
    failure = set()
    for raw in waiting:
        kind = _WAITING.get(raw.get('reason'))
        if not kind:
            continue
        # The kubelet's live waiting message can identify a missing reference.
        if kind[0] == 'container_configuration':
            match = re.fullmatch(r'(?:configmap|configMap) "([a-z0-9.-]+)" not found', raw.get('message', ''))
            if match:
                kind = ('missing_config', f'找不到容器引用的 ConfigMap/{match[1]}')
        failure.add((*kind, raw.get('container'), raw['reason']))
    if not failure or all(item[0] == 'crashloop' for item in failure):
        statuses = pod.get('status', {})
        oom = [row for key in ('containerStatuses', 'initContainerStatuses')
               for row in statuses.get(key) or [] if current_oom_container(row, now)]
        if len(oom) == 1 and (not failure or {item[2] for item in failure} == {oom[0].get('name')}):
            name = oom[0].get('name', '')
            return 'oom_killed', f"Pod/{meta['name']} · {name} · 容器终止原因为 OOMKilled"
    if len(failure) == 1:
        code, label, container, reason = failure.pop()
        if code == 'crashloop':
            version = next((raw.get('resource_version') for raw in waiting
                            if raw.get('container') == container and raw.get('reason') == reason), None)
            if version and any(i.get('signal_type') == 'container_previous_termination'
                    and i['raw_ref'].get('container') == container
                    and i['raw_ref'].get('resource_version') == version
                    and i['raw_ref'].get('reason') == 'OOMKilled'
                    and 0 <= _sample_age(now, i['raw_ref'].get('finished_at')) <= 120
                    for i in observations):
                return 'oom_killed', f"Pod/{meta['name']} · {container} · 本次重启退避前的终止原因为 OOMKilled"
        return code, f"Pod/{meta['name']} · {container} · {label}（{reason}）"
    if failure or pod.get('status', {}).get('ready_condition') != 'False':
        return None
    for item in observations:
        if (item.get('signal_type') != 'pod_warning_event' or item['raw_ref'].get('reason') != 'Unhealthy'
                or not re.search(r'\bReadiness probe failed:', item.get('observation', ''))):
            continue
        if 0 <= _sample_age(now, item.get('timestamp')) <= 120:
            return 'readiness_failure', f"Pod/{meta['name']} · Ready=False，近两分钟内 kubelet 报告就绪探针失败"
    return None


def named_service(query):
    targets = {value.lower() for value in _SERVICE_REF.findall(query)}
    return targets.pop() if len(targets) == 1 else None


def service_finding_item(finding, cluster_id):
    """Keep the bounded review excerpt linked to the Service and full report snapshot."""
    scope = finding['scope']
    endpoints = finding['endpoint_observation']
    details = finding['details']
    description = '。'.join([finding['description'], *details[:3]])
    if len(details) > 3:
        description += f'（共 {len(details)} 条明细，仅展示前 3 条）'
    association = finding.get('selector_match')
    if association:
        target = 'Pod 标签' if association['kind'] == 'Pod' else 'Deployment 模板标签'
        description += f"。Service 选择器与 {association['count']} 个{target}匹配，仅表示标签匹配，不证明所有权"
    return make_evidence_item(
        'service_backend_snapshot', description, service=scope['service'],
        source='Kubernetes Service, EndpointSlice and workload inventory',
        timestamp=finding['observed_at'],
        raw_ref={'cluster_id': cluster_id, 'namespace': scope['namespace'], 'kind': 'Service',
                 'name': scope['service'], 'uid': scope['uid'],
                 'resource_version': endpoints['service_resource_version'],
                 'observed_at': finding['observed_at'], 'code': finding['code'],
                 **({'selector_match': association} if association else {}),
                 'slice_count': len(endpoints.get('slice_versions', [])),
                 'is_causal_proof': False})


def _selector_match(resources):
    """Expose the bounded identities behind a match, without copying arbitrary labels."""
    return {'kind': resources[0]['kind'], 'count': len(resources),
            'objects': [{key: row['metadata'].get(key) for key in ('name', 'uid', 'resourceVersion')}
                        for row in sorted(resources, key=lambda r: r['metadata']['name'])[:3]]}


def service_findings(kubectl, service, namespace, event_result):
    """Only an explicit Service and a complete, UID-linked snapshot can produce findings."""
    if event_result.get('error'):
        return []
    state = event_result.get('workload_state') or {}
    statuses = state.get('topology_collection') or {}
    if any(statuses.get(key, {}).get('status') != 'complete'
           for key in ('workload_resources', 'pods_and_controllers')):
        return []
    resources = [r for r in state.get('topology_resources', [])
                 if r['metadata'].get('namespace') == namespace and not r['metadata'].get('deletionTimestamp')]
    services = [r for r in resources if r['kind'] == 'Service' and r['metadata']['name'] == service]
    if len(services) != 1:
        return []
    target = services[0]
    uid, version = (target['metadata'].get(key) for key in ('uid', 'resourceVersion'))
    if not all(isinstance(value, str) and value.strip() for value in (uid, version)):
        return []
    selector = target['spec'].get('selector')
    if not selector or target['spec'].get('publishNotReadyAddresses') is True:
        return []
    current = inspect_service_endpoints(kubectl, namespace, service, uid)
    if current.get('status') != 'unavailable' or current.get('service_resource_version') != version:
        return []
    finding = {'scope': {'namespace': namespace, 'service': service, 'uid': uid},
               'endpoint_observation': current, 'observed_at': datetime.now(timezone.utc).isoformat(),
               'code': 'no_ready_backends', 'description': f'Service/{service} 的可用后端数为 0',
               'details': []}

    pods = [r for r in resources if r['kind'] == 'Pod'
            and matches_selector(selector, r['metadata']['labels'])]
    if pods:
        finding['selector_match'] = _selector_match(pods)
        items = event_result.get('evidence_items') or []
        now = datetime.now(timezone.utc)
        causes = [_pod_mechanism(pod, items, namespace, now) for pod in pods]
        present = [cause for cause in causes if cause is not None]
        if len(present) == len(pods) and len({code for code, _ in present}) == 1:
            finding.update(code=present[0][0], details=[detail for _, detail in present])
        return [finding]

    deployments = [r for r in resources if r['kind'] == 'Deployment'
                   and matches_selector(selector, r['spec'].get('template', {}).get('metadata', {}).get('labels'))]
    if (len(deployments) == 1 and type(deployments[0]['spec'].get('replicas')) is int
            and deployments[0]['spec']['replicas'] == 0):
        dep = deployments[0]
        finding.update(code='scale_zero', selector_match=_selector_match(deployments),
                       details=[f"Deployment/{dep['metadata']['name']} · spec.replicas=0"])
    elif not deployments:
        finding.update(code='selector_without_matching_pods',
                       details=['当前 Service 选择器未匹配任何现存 Pod，未找到匹配的 Deployment 模板'])
    return [finding]

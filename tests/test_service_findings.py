from datetime import datetime, timedelta, timezone

from orchestrator.service_findings import named_service, service_findings


def snapshot():
    def resource(kind, name, spec=None, labels=None):
        return {'kind': kind, 'metadata': {'name': name, 'namespace': 'ops', 'uid': name,
                'resourceVersion': '10', 'labels': labels or {}}, 'spec': spec or {}}

    return {'workload_state': {
        'topology_collection': {key: {'status': 'complete'} for key in ('workload_resources', 'pods_and_controllers')},
        'topology_resources': [
            resource('Service', 'search', {'selector': {'team': 'delta'}}),
            resource('Deployment', 'worker', {'replicas': 0, 'template': {'metadata': {'labels': {'team': 'delta'}}}}),
        ]}, 'evidence_items': []}


def test_service_snapshot_requires_uid_and_same_service_version(monkeypatch):
    data = snapshot()
    scan = {'status': 'unavailable', 'service_resource_version': '10', 'ready_endpoints': 0}
    def observe(tool, namespace, service, uid):
        assert (namespace, service, uid) == ('ops', 'search', 'search')
        return scan
    monkeypatch.setattr('orchestrator.service_findings.inspect_service_endpoints', observe)
    from orchestrator.service_findings import service_finding_item
    finding, = service_findings(None, 'search', 'ops', data)
    assert finding['code'] == 'scale_zero'
    fact = service_finding_item(finding, 'east')
    assert fact['raw_ref']['selector_match'] == {
        'kind': 'Deployment', 'count': 1,
        'objects': [{'name': 'worker', 'uid': 'worker', 'resourceVersion': '10'}]}
    assert 'Deployment 模板标签匹配' in fact['observation']
    assert '不证明所有权' in fact['observation']
    scan['service_resource_version'] = '11'
    assert service_findings(None, 'search', 'ops', data) == []
    scan.update(service_resource_version='10', status='healthy', ready_endpoints=1)
    assert service_findings(None, 'search', 'ops', data) == []


def test_untargeted_or_stale_container_cannot_be_attributed(monkeypatch):
    monkeypatch.setattr('orchestrator.service_findings.inspect_service_endpoints',
                        lambda *args: {'status': 'unavailable', 'service_resource_version': '10'})
    data = snapshot()
    resources = data['workload_state']['topology_resources']
    resources[-1]['spec']['replicas'] = 1
    resources.append({'kind': 'Pod', 'metadata': {'name': 'child', 'namespace': 'ops', 'uid': 'pod-uid',
                      'labels': {'team': 'delta'}, 'resourceVersion': '15'}, 'spec': {}})
    raw = {'pod_uid': 'wrong-uid', 'namespace': 'ops', 'name': 'child', 'resource_version': '15',
           'state': 'waiting', 'reason': 'ErrImagePull', 'container': 'runtime'}
    data['evidence_items'].append({'signal_type': 'pod_waiting_state', 'raw_ref': raw})
    assert service_findings(None, 'search', 'ops', data)[0]['code'] == 'no_ready_backends'
    raw['pod_uid'] = 'pod-uid'
    assert service_findings(None, 'search', 'ops', data)[0]['code'] == 'image_pull'
    raw['resource_version'] = '14'
    assert service_findings(None, 'search', 'ops', data)[0]['code'] == 'no_ready_backends'
    now = datetime.now(timezone.utc)
    resources[-1]['observed_at'] = (now - timedelta(seconds=2)).isoformat()
    raw.update(resource_version='16', observed_at=(now - timedelta(seconds=1)).isoformat(),
               reason='CrashLoopBackOff')
    assert service_findings(None, 'search', 'ops', data)[0]['code'] == 'crashloop'
    raw['observed_at'] = (now - timedelta(seconds=3)).isoformat()
    assert service_findings(None, 'search', 'ops', data)[0]['code'] == 'no_ready_backends'
    resources[-1]['status'] = {'phase': 'Running', 'containerStatuses': [
        {'name': 'runtime', 'state': {'waiting': {'reason': 'CrashLoopBackOff'}}},
    ]}
    assert service_findings(None, 'search', 'ops', data)[0]['code'] == 'crashloop'
    data['workload_state']['topology_collection']['pods_and_controllers']['status'] = 'partial'
    assert service_findings(None, 'search', 'ops', data) == []


def test_explicit_service_reference():
    assert named_service('调查 Service/search') == 'search'
    assert named_service('对比 Service/one 和 Service/two') is None
    assert named_service('search') is None


def test_failed_inventory_or_missing_identity_cannot_be_promoted(monkeypatch):
    def unexpected(*args):
        raise AssertionError('unverified inventory should not trigger an endpoint read')

    monkeypatch.setattr('orchestrator.service_findings.inspect_service_endpoints', unexpected)
    for field in ('uid', 'resourceVersion'):
        data = snapshot()
        data['workload_state']['topology_resources'][0]['metadata'].pop(field)
        assert service_findings(None, 'search', 'ops', data) == []
    assert service_findings(None, 'search', 'ops', dict(snapshot(), error='partial read')) == []


def test_snapshot_excerpt_is_bounded_and_scoped(monkeypatch):
    from orchestrator.service_findings import service_finding_item
    monkeypatch.setattr('orchestrator.service_findings.inspect_service_endpoints',
                        lambda *args: {'status': 'unavailable', 'service_resource_version': '10'})
    data = snapshot()
    data['workload_state']['topology_resources'].pop()
    finding, = service_findings(None, 'search', 'ops', data)
    assert finding['code'] == 'selector_without_matching_pods'
    finding['details'] *= 8
    item = service_finding_item(finding, 'east')
    assert item['observation'].count('未匹配') == 3 and '共 8 条' in item['observation']
    assert item['raw_ref']['uid'] == 'search' and item['raw_ref']['cluster_id'] == 'east'
    assert item['raw_ref']['is_causal_proof'] is False
    assert len(finding['details']) == 8

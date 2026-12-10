from copy import deepcopy
from types import SimpleNamespace

import pytest

from agents import business_http_probe as module
from agents.detection_agent import DetectionAgent


def profile(**overrides):
    return dict(cluster_id='qa', namespace='zone', service='lookup', service_uid='observed',
                url='http://127.0.0.1:1001/path', control_url='http://127.0.0.1:1002/path',
                samples=2, interval_seconds=1, timeout_seconds=0.5, service_port=80,
                expected_target_port=8080, **overrides)


def service(version='12', port=18081):
    return {'kind': 'Service', 'metadata': {'uid': 'observed', 'namespace': 'zone',
            'name': 'lookup', 'resourceVersion': version},
            'spec': {'ports': [{'port': 80, 'targetPort': port}]}}


class Kubectl:
    def __init__(self, *snapshots):
        self.snapshots = iter(snapshots)
    def execute(self, *, command, namespace, timeout):
        assert command == 'get service lookup -o json' and namespace == 'zone'
        return SimpleNamespace(success=True, data=next(self.snapshots))


@pytest.mark.parametrize('primary,control,port,reason,status', [
    (False, True, 18081, 'service_target_port_mismatch', 'unavailable'),
    (False, True, 8080, 'service_path_failed_control_healthy', 'unavailable'),
    (False, False, 18081, 'business_probe_failed', 'unavailable'),
    (None, True, 18081, 'business_probe_unavailable', 'unknown'),
    (True, True, 18081, 'business_probe_passed', 'healthy'),
])
def test_business_path_needs_independent_control_and_stable_service(monkeypatch, primary, control, port, reason, status):
    def sample(settings, *, require_persistent_failure):
        assert require_persistent_failure
        value = primary if ':1001/' in settings['url'] else control
        return {'recovered': value, 'reason': 'business_probe_unavailable'}
    monkeypatch.setattr(module, 'observe_business_http', sample)
    snapshots = [service(port=port), service(port=port)]
    result = module.observe_business_service(Kubectl(*snapshots), 'qa', 'zone', 'lookup', profile())
    assert result['status'] == status and result['reason'] == reason
    assert ('port_observation' in result) == (primary is False and control is True)
    assert all('url' not in value for value in (result, result['primary'], result['control']))
    changed = module.observe_business_service(Kubectl(snapshots[0], service(version='13', port=port)),
                                              'qa', 'zone', 'lookup', profile())
    assert changed['status'] == 'unknown' and changed['reason'] == 'service_changed_during_sampling'


def test_scope_duplicates_and_failed_uid_do_not_probe(monkeypatch):
    configured = profile()
    assert module.probe_profiles([configured, deepcopy(configured)], 'qa', 'zone') == []
    assert module.probe_profiles([configured], 'other', 'zone') == []
    assert module.probe_profiles([configured], 'qa', 'other') == []
    def forbidden(*args, **kwargs):
        raise AssertionError('network should not be reached')
    monkeypatch.setattr(module, 'observe_business_http', forbidden)
    stale = service()
    stale['metadata']['uid'] = 'recreated'
    result = module.observe_business_service(Kubectl(stale), 'qa', 'zone', 'lookup', configured)
    assert result['status'] == 'unknown' and result['reason'] == 'service_identity_unavailable'


def test_only_business_outage_generates_detection_signal(monkeypatch):
    target = profile()
    agent = object.__new__(DetectionAgent)
    agent.registry = SimpleNamespace(get=lambda name: None)
    agent.sources_enabled = {'business_http': True}
    agent.business_http_probes = [target]
    agent.cluster_id = 'qa'
    result = {'status': 'unknown', 'namespace': 'zone', 'service': 'lookup'}
    monkeypatch.setattr(module, 'observe_business_service', lambda *args: result)
    assert agent.detect('zone') == []
    result.update(status='unavailable', reason='service_target_port_mismatch')
    hit, = agent.detect('zone')
    assert hit.source == 'business_http' and hit.service == 'lookup'
    assert hit.raw_data['reason'] == 'service_target_port_mismatch'

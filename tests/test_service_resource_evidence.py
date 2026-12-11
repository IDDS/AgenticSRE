import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agents.service_resource_evidence import observe_service_cpu_pressure
from orchestrator.skill_agent import SkillAgent
from skill_runtime.skills.k8s_resource_pressure.skill import detect, diagnose
from tests.test_service_endpoint_detector import FakeKubectl, fixture
from tools.base_tool import ToolResult


@pytest.mark.parametrize(('changed', 'expected'), [
    ({}, True),
    ({'sample_uid': 'earlier-pod'}, False),
    ({'sample_namespace': 'other'}, False),
    ({'sample_name': 'unrelated'}, False),
    ({'sample_age': 90}, False),
    ({'ratio': 0.18}, False),
    ({'ratio': 'NaN'}, False),
    ({'ready': False}, False),
    ({'owner_uid': 'previous-service'}, False),
    ({'truncated': True}, False),
    ({'warnings': True}, False),
])
def test_pressure_requires_fresh_same_backend_pod_identity(changed, expected):
    service, slices = fixture()
    item = slices['items'][0]
    item['metadata']['ownerReferences'][0]['uid'] = changed.get('owner_uid', 'service-uid')
    item['endpoints'] = [{
        'conditions': {'ready': changed.get('ready', True)},
        'targetRef': {'kind': 'Pod', 'namespace': 'testbed', 'name': 'worker-a.1', 'uid': 'pod-a'},
    }]
    sample = {'value': [time.time() - changed.get('sample_age', 0), changed.get('ratio', .85)],
              'metric': {'namespace': changed.get('sample_namespace', 'testbed'),
                         'pod': changed.get('sample_name', 'worker-a.1'),
                         'pod_uid': changed.get('sample_uid', 'pod-a')}}
    calls = []

    def evaluate(**kwargs):
        calls.append(kwargs['query'])
        return ToolResult(True, {'results': [sample], 'truncated': changed.get('truncated'),
                                 'has_warnings': changed.get('warnings')})

    registry = {'kubectl': FakeKubectl(service, slices), 'prometheus': SimpleNamespace(execute=evaluate)}
    result = observe_service_cpu_pressure(registry, 'testbed', 'station', {'cfs_throttle_warn': .30})
    assert bool(result) is expected
    if expected:
        assert result[0]['pod_uid'] == 'pod-a'
        assert result[0]['service_uid'] == 'service-uid'
        assert result[0]['threshold'] == .30
        assert 'group_left(pod_uid)' in calls[0]
        assert 'namespace="testbed"' in calls[0] and 'pod=~' in calls[0]
    if changed.get('ready') is False or 'owner_uid' in changed:
        assert not calls


def test_observed_cpu_pressure_routes_to_resource_skill_and_keeps_scope():
    tool_record = {'signal': 'service_backend_cpu_throttle', 'namespace': 'testbed', 'service': 'station',
                   'service_uid': 'service-uid', 'pod': 'worker-a', 'pod_uid': 'pod-uid',
                   'cpu_throttle_ratio': .85, 'threshold': .25}
    evidence = {'agent_evidence_collection': {'resource_observations': [tool_record]}}
    agent = SkillAgent(registry={}, skills_dir=Path('skill_runtime/skills'))
    call = agent._evidence_validated_skill_fallback(
        catalog=[{'id': 'k8s.resource_pressure'}], top_hypothesis={},
        evidence=evidence, requested_stages=['detect', 'diagnose'], query='调查服务')
    assert call['skill_id'] == 'k8s.resource_pressure'

    payload = {'namespace': 'testbed', 'service': 'station', 'agent_evidence': evidence}
    assert detect({'payload': payload})['status'] == 'matched'
    result = diagnose({'payload': payload})
    assert result['fault_type'] == 'ContainerCPUThrottle'
    assert result['root_cause_component'] == 'worker-a'
    assert '业务影响仍需' in result['root_cause']
    assert detect({'payload': {**payload, 'service': 'another'}})['status'] == 'skipped'
    assert agent._evidence_validated_skill_fallback(
        catalog=[{'id': 'k8s.resource_pressure'}], top_hypothesis={},
        evidence=evidence, requested_stages=['detect', 'diagnose', 'heal'], query='调查服务') is None

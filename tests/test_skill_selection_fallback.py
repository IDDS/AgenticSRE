"""A failed specialist may be followed by actual collection, never invented diagnosis."""
import json
from pathlib import Path

import pytest

from orchestrator.skill_agent import SkillAgent, SkillAgentRequest, _generic_followup_with_observations
from skill_runtime.service_evidence import PROJECTION, projection_command
from tools.base_tool import ToolRegistry


ROOT = Path(__file__).resolve().parents[1]


def run_record(skill, status='ok', observations=None):
    return {'run_id': skill + '-run', 'skill': {'id': skill}, 'stages': {
        'diagnose': {'status': status, 'output': {'root_cause': 'evidence still requires diagnosis',
            'tool_results': observations or []}}}, 'trace': []}


@pytest.mark.parametrize('observation,accepted', [
    ({'executed': True, 'success': True, 'data': 'observed'}, True),
    ({'executed': False, 'success': True, 'data': 'planned'}, False),
    ({'executed': True, 'success': False, 'data': 'error'}, False),
    ({'executed': True, 'success': True, 'data': 'observed', 'outcome_unknown': True}, False),
    ({'executed': True, 'success': True, 'data': ''}, False),
    ({'executed': True, 'success': True, 'data': 'No resources found'}, False),
])
def test_collection_requires_known_actual_nonempty_observation(observation, accepted):
    assert _generic_followup_with_observations(run_record('generic.evidence_collection',
        observations=[observation])) is accepted


@pytest.mark.parametrize('specialist_status,observed,expected', [
    ('not_matched', True, 'generic.evidence_collection'),
    ('not_matched', False, None),
    ('ok', True, 'k8s.service_unavailable'),
])
def test_selected_generic_can_continue_after_unmatched_specialist(monkeypatch, specialist_status, observed, expected):
    agent = SkillAgent(registry=ToolRegistry(), skills_dir=ROOT / 'skill_runtime' / 'skills')
    agent._skill_owned_investigation = True
    agent._last_decision = {'skill_calls': [
        {'skill_id': 'k8s.service_unavailable', 'stages': ['detect', 'diagnose']},
        {'skill_id': 'generic.evidence_collection', 'stages': ['detect', 'diagnose']}]}
    observation = {'executed': True, 'success': True, 'data': 'observed'} if observed else {}
    records = {'k8s.service_unavailable': run_record('k8s.service_unavailable', specialist_status),
               'generic.evidence_collection': run_record('generic.evidence_collection', observations=[observation])}
    class Run:
        def __init__(self, record): self.record = record
        def to_dict(self): return self.record
    monkeypatch.setattr(agent.skill_executor, 'run', lambda skill, *args, **kwargs: Run(records[skill]))
    request = SkillAgentRequest(query='investigate service', namespace='default', skill_workflow={'payload': {}})
    evidence = {'agent_evidence_collection': {'commands': [{'executed': True, 'success': True}]}}
    result = agent.select_and_invoke_skills(request, evidence=evidence, hypotheses=[{'id': 'H1'}],
        stages=['detect', 'diagnose'], dry_run=True)
    if expected is None:
        assert result is None
        assert any(e.get('event') == 'skill_not_confirmed' for e in agent.events)
    else:
        assert result['skill_runtime']['primary_skill_id'] == expected
        assert len(result['skill_runtime']['runs']) == 2
        assert any(e.get('event') == 'skill_collection_fallback' for e in agent.events) == (specialist_status != 'ok')


@pytest.mark.parametrize('case', [
    'bound', 'other_cluster', 'other_namespace', 'other_service', 'recreated', 'changed',
    'failed', 'unknown_read', 'healthy', 'missing_sample', 'write', 'heal_stage',
])
def test_skipped_specialist_requires_bound_failed_probe_for_automatic_collection(monkeypatch, case):
    agent = SkillAgent(registry=ToolRegistry(), skills_dir=ROOT / 'skill_runtime' / 'skills')
    agent._skill_owned_investigation = True
    skill = 'k8s.service_unavailable'
    collector = 'generic.evidence_collection'
    agent._last_decision = {'skill_calls': [{'skill_id': skill, 'stages': ['detect', 'diagnose']}]}
    item = dict(executed=True, success=True, outcome_unknown=case == 'unknown_read',
                args={'command': projection_command('Service', 'shop', 'orders')},
                data=json.dumps({'kind': 'Service', 'projection': PROJECTION,
                    'metadata': dict(namespace='shop', name='orders', uid='v1', resourceVersion='12')}))
    specialist = run_record(skill, 'failed' if case == 'failed' else 'skipped')
    specialist['stages']['detect'] = {'status': 'skipped'}
    records = {skill: specialist, collector: run_record(collector, observations=[item])}

    class Run:
        def __init__(self, name):
            self.name = name

        def to_dict(self):
            return records[self.name]

    monkeypatch.setattr(agent.skill_executor, 'run', lambda name, *args, **kwargs: Run(name))
    target = dict(cluster_id='east', namespace='shop', service='orders')
    request = SkillAgentRequest(query='investigate', namespace='shop', skill_workflow={'payload': target})
    probe = dict(**target, status='unavailable', reason='business_probe_failed', completed_at=123.0,
                 service_uid='v1', service_resource_version='12',
                 primary={'required_samples': 1, 'observations': [{'passed': False, 'status_code': 200}]})
    probe.update({'other_cluster': {'cluster_id': 'west'}, 'other_namespace': {'namespace': 'peer'},
                  'other_service': {'service': 'other'}, 'recreated': {'service_uid': 'v2'},
                  'changed': {'service_resource_version': '13'}, 'healthy': {'status': 'healthy'},
                  'missing_sample': {'primary': {}}}.get(case, {}))
    evidence = {'business_path_observation': probe, 'agent_evidence_collection': {'commands': []}}
    stages = ['detect', 'diagnose'] + (['heal'] if case == 'heal_stage' else [])
    result = agent.select_and_invoke_skills(request, evidence=evidence, hypotheses=[{'id': 'H1'}],
                                           stages=stages, dry_run=case != 'write')
    if case == 'bound':
        runtime = result['skill_runtime']
        assert runtime['primary_skill_id'] == collector
        assert runtime['selection_mode'] == 'business_probe_followup'
        assert runtime['runs'] == [specialist, records[collector]]
        assert any(e['event'] == 'skill_collection_fallback' for e in agent.events)
    else:
        assert result is None

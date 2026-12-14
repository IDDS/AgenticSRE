"""Independent Skill review contracts; synthetic fixtures are not live faults."""
import copy
import json
import re
from pathlib import Path

import pytest

from orchestrator.skill_agent import SkillAgent, SkillAgentRequest, SkillAgentResult
from skill_runtime.service_evidence import PROJECTION, projection_command

AT = '2026-10-27T02:00:00+00:00'
ROOT = Path(__file__).parents[1]


def commands():
    rows = [
        ('Service', 'gateway', {'spec': {'selector': {'backend': 'engine'}}}),
        ('Endpoints', 'gateway', {'subsets': []}),
        ('Deployment', 'engine', {'spec': {'replicas': 0, 'template': {'metadata': {
            'labels': {'backend': 'engine'}}}}, 'status': {}}),
    ]
    return [{'command': projection_command(kind, 'shop', name), 'namespace': 'shop', 'cluster_id': 'east',
        'success': True, 'executed': True, 'timestamp': AT, 'data': json.dumps({
            'kind': kind, 'projection': PROJECTION, 'observed_at': AT,
            'metadata': {'namespace': 'shop', 'name': name, 'uid': name+'-'+kind+'-uid',
                         'resourceVersion': 'opaque-a'}, **extra})}
        for kind, name, extra in rows]


def review_answer(**overrides):
    result = dict(judge_level=0, coherence_score=.9, evidence_score=.9,
        specificity_score=.9, actionability_score=.9, supported_evidence_ids=['E1','E2','E3'],
        unsupported_claims=[], contradictions=[], feedback='对象范围内的当前状态支持有限结论',
        hypothesis_reviews=[])
    result.update(overrides)
    return result


def reason(review=None, *, records=None, scope=None, root=None, hypotheses=None, review_client=None, review_timeout=.2, seeded_events=None, proposal=None):
    agent = SkillAgent(registry=None, skills_dir=ROOT/'skill_runtime/skills',
                       llm_client=review_client, llm_timeout_s=review_timeout if review_client else None)
    bounded_call = agent._call_llm_json
    agent.events.extend(copy.deepcopy(seeded_events or []))
    stages, prompts = [], []
    entity = {'cluster_id': 'east', 'namespace': 'shop', 'kind': 'Deployment', 'name': 'engine',
              'uid': 'engine-Deployment-uid', 'resource_version': 'opaque-a'}
    def model(stage, messages, **kwargs):
        stages.append(stage); prompts.append(messages)
        if stage == 'reasoning':
            return {'root_cause': root or 'Deployment/engine 期望副本为 0，Service/gateway 无就绪端点，具体触发者待调查',
                'root_entity': entity if proposal is None else proposal,
                'confidence': .9, 'reasoning_chain': '命名对象及当前状态已读取'}
        assert stage == 'independent_review'
        if review_client is not None:
            return bounded_call(stage, messages, **kwargs)
        if isinstance(review, Exception): raise review
        return review_answer() if review is None else review
    agent._call_llm_json = model
    evidence = {'agent_evidence_collection': {'commands': commands() if records is None else records,
        'service_scope': scope or {'status': 'collected'}}}
    result = {'diagnosis': {'root_cause': '待诊断', 'confidence': .6}, 'skill_runtime': {'runs': []}}
    agent.reason_about_result(SkillAgentRequest('HTTP 502', 'shop', {'payload': {'cluster_id': 'east'}}),
        hypotheses=hypotheses or [], verification_plan={}, evidence=evidence, skill_result=result)
    exported = SkillAgentResult('completed', 'HTTP 502', 'shop', 0, result, evidence, {}, agent.events).to_dict()
    return exported, stages, prompts


def test_separate_review_call_consumes_observations_and_exports_verdict():
    result, stages, prompts = reason()
    assert stages == ['reasoning', 'independent_review']
    assert result['judge']['needs_review'] is False
    assert 'replicas' in json.dumps(prompts[-1], ensure_ascii=False)
    assert '"E3"' in prompts[-1][1]['content']
    assert result['diagnosis_status'] == 'reviewed'
    assert result['confidence'] <= .9
    assert result['automation_gate']['allowed'] is False
    assert 'skill_action_contract_required' in result['automation_gate']['blockers']


def test_explicit_command_reference_uses_observed_index_not_catalog_position():
    rows = [dict(commands()[0], command='get events -n shop', data='No resources found in shop namespace.')] + commands()
    result, stages, prompts = reason(records=rows, proposal={'source_command_index': 3})
    assert json.loads(prompts[0][-1]['content'])['observed_entity_catalog'][2]['source_command_index'] == 3
    assert stages == ['reasoning', 'independent_review']
    assert result['root_entity']['uid'] == 'engine-Deployment-uid'
    assert result['root_entity_validation']['source_command_index'] == 3
    assert result['automation_gate']['allowed'] is False


@pytest.mark.parametrize('proposal', [
    {'source_command_index': True}, {'source_command_index': '2'}, {'source_command_index': 2.0},
    {'source_command_index': -1}, {'source_command_index': 3},
    {'source_command_index': 2, 'uid': 'invented'},
])
def test_invalid_reference_never_fills_missing_identity(proposal):
    result, stages, _ = reason(proposal=proposal)
    assert result['root_entity'] is None
    assert stages == ['reasoning']
    assert 'root_identity_unresolved' in result['judge']['review_blockers']
    assert result['automation_gate']['allowed'] is False


@pytest.mark.parametrize('change', ['version', 'scope', 'failed', 'namespace'])
def test_explicit_reference_still_requires_scoped_stable_reads(change):
    rows = commands()
    if change == 'version':
        rows.append({**rows[-1], 'data': rows[-1]['data'].replace('opaque-a', 'opaque-b')})
    elif change == 'failed':
        rows[-1]['success'] = False
    elif change == 'namespace':
        rows[-1]['namespace'] = 'elsewhere'
    result, stages, _ = reason(records=rows, proposal={'source_command_index': 2},
                               scope={'status': 'incomplete'} if change == 'scope' else None)
    assert result['root_entity'] is None and stages == ['reasoning']
    assert result['automation_gate']['allowed'] is False


@pytest.mark.parametrize('override', [
    {'supported_evidence_ids': []}, {'supported_evidence_ids': ['E404']},
    {'unsupported_claims': ['selector 标签匹配证明真实所有权']},
    {'contradictions': ['当前副本为 1']}, {'judge_level': True},
    {'evidence_score': float('nan')}, {'evidence_score': True}, {'evidence_score': '0.9'},
    {'evidence_score': .1}, {'judge_level': 3}, {'contradictions': None},
    {'supported_evidence_ids': ['E1']}, {'feedback': ''}, {'feedback': None},
])
def test_invalid_or_unsupported_review_never_passes(override):
    result, _, _ = reason(review_answer(**override))
    assert result['judge']['needs_review']
    assert result['diagnosis_status'] == 'requires_review'
    assert result['automation_gate']['allowed'] is False
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize('review', [{}, {'raw_response': 'truncated'}, RuntimeError('timeout')])
def test_unavailable_or_malformed_reviewer_stays_closed(review):
    result, _, _ = reason(review)
    assert result['judge']['needs_review']
    assert result['automation_gate']['allowed'] is False


@pytest.mark.parametrize('field,value', [('success', False), ('executed', False), ('outcome_unknown', True),
    ('cluster_id', 'west'), ('namespace', 'other')])
def test_failed_or_cross_scope_observations_cannot_review_root(field, value):
    records = commands()
    records[-1][field] = value
    result, _, _ = reason(records=records)
    assert result['judge']['needs_review']
    assert result['automation_gate']['allowed'] is False


def test_scope_gap_cannot_be_repaired_by_reviewer_agreement():
    result, _, _ = reason(scope={'status': 'ambiguous', 'candidate_workloads': ['engine','other']})
    assert result['judge']['needs_review']
    assert result['diagnosis_status'] == 'requires_review'


def test_only_proposed_citations_are_not_raw_observations():
    result, _, prompts = reason(records=[])
    assert result['judge']['needs_review']
    assert 'independent_review' not in [e.get('stage') for e in result['events']]


def test_model_cannot_add_automation_authority_to_a_review():
    result, _, _ = reason(review_answer(automation_gate={'allowed': True}, needs_review=False, approved=True))
    assert result['judge']['needs_review'] is False
    assert 'automation_gate' not in result['judge']['llm_based']
    assert result['automation_gate']['allowed'] is False


def test_missing_observation_time_is_not_a_reviewable_current_fact():
    rows = commands()
    rows[-1].pop('timestamp')
    result, stages, _ = reason(records=rows)
    assert result['judge']['needs_review']
    assert stages == ['reasoning']
    assert 'review_observation_time_missing' in result['judge']['review_blockers']


def test_review_evidence_is_not_replaced_with_generated_summary():
    rows = commands()
    rows[-1]['data'] = json.dumps({'kind':'List', 'items':[]})
    result, _, _ = reason(records=rows)
    assert result['judge']['needs_review']
    assert result['root_entity'] is None


def candidate():
    return {'id':'H1', 'description':'当前副本为0解释无就绪后端，触发者未知', 'confidence':.7,
            'status':'active', 'service':'gateway'}


def candidate_review():
    return {'id':'H1', 'status':'uncertain', 'supporting_evidence_ids':[],
            'contradicting_evidence_ids':[], 'reason':'缩零触发者仍缺少观测',
            'missing_evidence':['原始变更或审计事件'], 'next_agents':['event_agent']}


def test_complete_uncertain_competing_candidate_review_is_recorded_without_inventing_support():
    result, stages, _ = reason(review_answer(hypothesis_reviews=[candidate_review()]), hypotheses=[candidate()])
    assert stages == ['reasoning','independent_review']
    assert result['judge']['needs_review'] is False
    reviewed = result['judge']['hypothesis_review']
    assert reviewed['all_candidates_reviewed']
    assert reviewed['items'][0]['status'] == 'uncertain'
    assert not reviewed['items'][0]['assertion_verified']
    assert result['diagnostic_strategy']['independent_reviews'][0]['candidate_count'] == 1


@pytest.mark.parametrize('reviews', [[], [dict(candidate_review(), id='H2')],
    [candidate_review(),candidate_review()],
    [dict(candidate_review(), status='supported')],
    [dict(candidate_review(), status='supported', supporting_evidence_ids=['obs-invented'])]])
def test_missing_unknown_duplicate_or_unresolved_candidate_review_is_closed(reviews):
    result, _, _ = reason(review_answer(hypothesis_reviews=reviews), hypotheses=[candidate()])
    assert result['judge']['needs_review']
    assert 'candidate_review_incomplete' in result['judge']['review_blockers']


def test_command_cap_and_input_byte_cap_do_not_silently_review_a_prefix():
    result, stages, _ = reason(records=commands()*43)
    assert stages == ['reasoning']
    assert 'review_input_exceeds_budget' in result['judge']['review_blockers']
    rows = commands()
    row = json.loads(rows[1]['data']); row['subsets']=[{'addresses':[{'ip':'192.0.2.1'}]*800}]
    rows[1]['data'] = json.dumps(row)
    result, stages, _ = reason(records=rows)
    assert stages == ['reasoning']
    assert 'review_input_exceeds_budget' in result['judge']['review_blockers']


def test_complete_medium_evidence_snapshot_can_reach_independent_reviewer():
    rows = commands()
    labels = {f'label-{i}': 'v' * 35 for i in range(36)}
    service = json.loads(rows[0]['data'])
    deployment = json.loads(rows[2]['data'])
    service['spec']['selector'].update(labels)
    deployment['spec']['template']['metadata']['labels'].update(labels)
    rows[0]['data'], rows[2]['data'] = json.dumps(service), json.dumps(deployment)
    result, stages, _ = reason(records=rows)
    size = result['judge']['skill_review']['input_bytes']
    assert 12000 < size <= 16000
    assert stages == ['reasoning', 'independent_review']
    assert result['judge']['skill_review']['review_state_count'] == 3
    assert 'review_input_exceeds_budget' not in result['judge']['review_blockers']


def test_large_but_complete_snapshot_reaches_review_without_relaxing_old_limit(monkeypatch):
    import orchestrator.skill_review as module
    rows = commands()
    for i in range(5):
        name = f'pod-{i}'
        pod = {'kind':'Pod', 'projection':PROJECTION, 'metadata':{'name':name, 'namespace':'shop',
            'uid':f'u-{i}', 'resourceVersion':'v1', 'labels':{f'x-{j}':'v'*35 for j in range(15)}}}
        rows.append({'command':projection_command('Pod','shop',name), 'namespace':'shop',
            'cluster_id':'east', 'success':True, 'executed':True, 'timestamp':AT, 'data':json.dumps(pod)})
    monkeypatch.setattr(module, 'MAX_REVIEW_INPUT_BYTES', 16000)
    old, stages, _ = reason(records=rows)
    assert stages == ['reasoning'] and 'review_input_exceeds_budget' in old['judge']['review_blockers']
    monkeypatch.setattr(module, 'MAX_REVIEW_INPUT_BYTES', 24000)
    result, stages, _ = reason(records=rows)
    assert 16000 < result['judge']['skill_review']['input_bytes'] <= 24000
    assert stages == ['reasoning', 'independent_review']
    assert 'review_input_exceeds_budget' not in result['judge']['review_blockers']


def test_complete_context_remains_bounded_and_is_reviewed_without_truncation(monkeypatch):
    import orchestrator.skill_review as module
    rows = commands()
    labels = {f'label-{i}': 'v' * 35 for i in range(36)}
    service, deployment = json.loads(rows[0]['data']), json.loads(rows[2]['data'])
    service['spec']['selector'].update(labels)
    deployment['spec']['template']['metadata']['labels'].update(labels)
    rows[0]['data'], rows[2]['data'] = json.dumps(service), json.dumps(deployment)
    text = 'Name: gateway\nEvents: ' + ('context ' * 115)
    rows.append({**copy.deepcopy(rows[0]), 'command':'describe service gateway -n shop',
                 'data':text, 'sample':text, 'output_complete':True})
    monkeypatch.setattr(module, 'MAX_PROMPT_BYTES', 1000)
    old, old_stages, _ = reason(records=rows)
    assert old_stages == ['reasoning'] and 'review_prompt_exceeds_budget' in old['judge']['review_blockers']
    assert old['judge']['review_blockers'] == ['review_prompt_exceeds_budget']
    assert old['judge']['skill_review']['input_bytes'] <= 16000
    monkeypatch.setattr(module, 'MAX_PROMPT_BYTES', 48000)
    new, new_stages, prompts = reason(records=rows)
    assert new_stages == ['reasoning', 'independent_review']
    assert json.dumps(text, ensure_ascii=False) in prompts[-1][-1]['content']
    assert 'review_prompt_exceeds_budget' not in new['judge']['review_blockers']
    assert new['judge']['needs_review']  # Missing context review is never a pass.


def test_prompt_shares_exact_skill_facts_without_losing_either_citation_or_mutating_catalog():
    from memory.rca_judge import RCAJudge
    from operational_ontology import committed_tool_observations, observation_id
    rows = commands()
    answer = review_answer(hypothesis_reviews=[candidate_review()])
    result, stages, prompts = reason(answer, records=rows, hypotheses=[candidate()])
    assert stages == ['reasoning', 'independent_review']
    prompt = prompts[-1][-1]['content']
    request = json.JSONDecoder().raw_decode(prompt[prompt.index('{"hypothesis_review_request"'):])[0]
    catalog = request['hypothesis_review_request']['observations']
    facts = result['judge']['review_evidence']
    assert len(facts) == len(catalog) == len(rows)
    for row, entry, fact in zip(rows, catalog, facts):
        original = committed_tool_observations(row)[0]
        assert entry['id'] == observation_id(original)
        assert entry['observation_and_source_from'] == fact['id']
        assert 'observation' not in entry and 'source' not in entry
        assert json.dumps(fact['observation'], ensure_ascii=False) in prompt
        assert fact['observation'] == original['observation']
    full = {**catalog[0], 'source': facts[0]['source'], 'observation': facts[0]['observation']}
    del full['observation_and_source_from']
    context = {'observations': [full, dict(full, observation='different'), dict(full, id='obs-other')]}
    saved = copy.deepcopy(context)
    compact = RCAJudge._prompt_hypotheses(context, facts)
    assert context == saved and compact['observations'][0] == catalog[0]
    assert compact['observations'][1:] == saved['observations'][1:]


def test_review_output_byte_cap_stays_closed_and_json_safe():
    result, _, _ = reason(review_answer(feedback='x'*13000))
    assert result['judge']['needs_review']
    assert result['judge']['skill_review']['recording_status'] == 'failed_or_invalid'
    json.dumps(result, allow_nan=False)


def test_later_uid_conflict_beyond_proposer_catalog_display_cap_is_not_ignored():
    rows = [copy.deepcopy(commands()[-1]) for _ in range(33)]
    changed = json.loads(rows[-1]['data']); changed['metadata']['uid']='replacement'
    rows[-1]['data']=json.dumps(changed)
    result, stages, _ = reason(records=rows)
    assert stages == ['reasoning']
    assert result['judge']['needs_review']
    assert 'root_identity_unresolved' in result['judge']['review_blockers']


def test_identical_rereads_keep_original_ids_and_times_without_inflating_review_facts():
    rows = commands()
    again = copy.deepcopy(rows)
    for row in again:
        row['timestamp'] = '2026-10-27T02:00:01+00:00'
        data = json.loads(row['data']); data['observed_at'] = row['timestamp']
        row['data'] = json.dumps(data)
    result, stages, prompts = reason(records=rows+again)
    assert result['judge']['needs_review'] is False
    assert result['judge']['evidence_count'] == 3
    summary = result['judge']['skill_review']
    assert summary['source_observation_count'] == 6
    assert summary['review_state_count'] == 3
    assert len(summary['observation_aliases']) == 3
    assert all(alias['collected_at'] == '2026-10-27T02:00:01+00:00' for alias in summary['observation_aliases'])
    from operational_ontology import build_investigation
    view = build_investigation({'id':'repeat','status':'completed','cluster_id':'east','namespace':'shop','result':result})
    assert len(view['observations']) == 6
    assert all(link['status'] == 'resolved' for link in view['review_evidence_links'])


def test_different_endpoint_state_is_not_collapsed_with_an_empty_endpoint():
    rows = commands()
    changed = copy.deepcopy(rows[1]); changed['timestamp']='2026-10-27T02:00:01+00:00'
    data = json.loads(changed['data']); data['metadata']['resourceVersion']='opaque-b'
    data['observed_at']=changed['timestamp']; data['subsets']=[{'addresses':[{'ip':'192.0.2.1'}]}]
    changed['data']=json.dumps(data)
    result, _, prompts = reason(review_answer(contradictions=['目标端点状态在采样间发生改变']), records=rows+[changed])
    assert result['judge']['needs_review']
    assert result['judge']['skill_review']['review_state_count'] == 4
    assert result['judge']['skill_review']['observation_aliases'] == []


def test_native_review_timeout_does_not_accept_a_late_success():
    from threading import Event
    import time
    released = Event()
    class Slow:
        def json_chat(self, *args, **kwargs):
            released.wait(2)
            return review_answer()
    try:
        result, stages, _ = reason(review_client=Slow(), review_timeout=.02)
        assert result['judge']['needs_review']
        assert result['automation_gate']['allowed'] is False
        assert any(e.get('event') == 'llm_independent_review_timeout' for e in result['events'])
        before = json.dumps(result, sort_keys=True, allow_nan=False)
        released.set(); time.sleep(.05)
        assert json.dumps(result, sort_keys=True, allow_nan=False) == before
    finally:
        released.set()


def complete_receipt(**overrides):
    value = dict(schema_version=1,source='provider_response',completion_status='complete',finish_reason='stop',
                 refusal_present=False,tool_call_present=False)
    value.update(overrides)
    return value


def test_review_propagates_native_network_deadline_and_disables_retries():
    from tools.llm_receipt import JSONCompletion
    calls = []
    class Client:
        def json_chat(self, messages, **kwargs):
            calls.append(kwargs)
            return JSONCompletion(review_answer(), complete_receipt())
    result, _, _ = reason(review_client=Client())
    assert result['judge']['needs_review'] is False
    assert calls[0]['request_timeout_s'] == .2
    assert calls[0]['max_retries'] == 0 and calls[0]['with_receipt'] is True
    assert result['judge']['skill_review']['provider_receipt']['completion_status'] == 'complete'


@pytest.mark.parametrize('metadata', [None, {'completion_status':'truncated','finish_reason':'length'},
    {'completion_status':'filtered','finish_reason':'content_filter'}, {'refusal_present':True},
    {'tool_call_present':True}, {'schema_version':True}])
def test_review_requires_provider_completion_even_if_generated_json_looks_valid(metadata):
    from tools.llm_receipt import JSONCompletion
    class Client:
        def json_chat(self, messages, **kwargs):
            if metadata is None:
                return dict(review_answer(),provider=complete_receipt())  # generated, not transport metadata
            receipt = complete_receipt(); receipt.update(metadata)
            return JSONCompletion(review_answer(),receipt)
    result, _, _ = reason(review_client=Client())
    assert result['judge']['needs_review']
    assert any(e.get('event')=='llm_independent_review_incomplete' for e in result['events'])
    json.dumps(result,allow_nan=False)


def test_legacy_client_without_receipts_stays_closed_without_an_argument_error():
    class Legacy:
        def json_chat(self, messages, temperature=None, max_tokens=None): return review_answer()
    result, _, _ = reason(review_client=Legacy())
    assert result['judge']['needs_review']
    assert any(e.get('event')=='llm_independent_review_incomplete' for e in result['events'])


@pytest.mark.parametrize('mode', ['new_rv','new_uid','same_rv_changed_state','inventory'])
def test_ordinary_json_or_inventory_contradiction_is_not_silently_excluded(mode):
    rows = commands()
    current = json.loads(rows[-1]['data']); current['spec']['replicas']=1
    if mode != 'same_rv_changed_state': current['metadata']['resourceVersion']='opaque-b'
    if mode == 'new_uid': current['metadata']['uid']='replacement'
    extra = dict(rows[-1], command='get deployments -n shop -o json' if mode=='inventory' else 'get deployment/engine -n shop -o json',
        data=json.dumps({'kind':'DeploymentList','items':[current]} if mode=='inventory' else current))
    result, stages, _ = reason(records=rows+[extra])
    assert stages == ['reasoning']
    assert result['judge']['needs_review']
    assert any(x in result['judge']['review_blockers'] for x in ('conflicting_resource_observations','conflicting_resource_state'))


def test_selector_only_projection_with_changed_version_still_blocks_review():
    rows = commands()
    current = json.loads(rows[-1]['data'])
    current['metadata']['resourceVersion'] = 'opaque-b'
    current['spec'] = {'selector': {'matchLabels': {'backend': 'engine'}}}
    rows.append(dict(rows[-1], command=projection_command('DeploymentSelector', 'shop', 'engine'),
                     data=json.dumps(current)))
    result, stages, _ = reason(records=rows)
    assert stages == ['reasoning']
    assert result['judge']['needs_review']
    assert 'conflicting_resource_observations' in result['judge']['review_blockers']


@pytest.mark.parametrize('stamp', [float('nan'), float('inf'), -float('inf'), 'invalid-time'])
def test_invalid_alias_time_returns_a_strictly_serializable_refusal(stamp):
    from orchestrator.skill_review import review_skill_diagnosis
    from skill_runtime.service_evidence import observed_entity_catalog
    rows = commands(); extra = copy.deepcopy(rows[-1]); extra['timestamp']=stamp
    entity = observed_entity_catalog(rows,'east','shop')[-1]
    result = review_skill_diagnosis(root_cause='当前期望副本0',reasoning='实际命名对象读取',confidence=.9,
        root_entity=entity, commands=rows+[extra], cluster_id='east',namespace='shop',
        service_scope={'status':'collected'},hypotheses=[],call_model=lambda m:pytest.fail('invalid time cannot be reviewed'))
    assert result['needs_review']
    assert result['skill_review']['invalid_observation_times'] == 1
    json.dumps(result,allow_nan=False)


def test_current_zero_replicas_cannot_refute_a_competing_historical_mechanism():
    from orchestrator.skill_review import review_skill_diagnosis
    from skill_runtime.service_evidence import observed_entity_catalog
    from operational_ontology import committed_tool_observations, observation_id
    rows = commands(); entity=observed_entity_catalog(rows,'east','shop')[-1]
    eid=observation_id(committed_tool_observations(rows[-1])[0])
    h=dict(candidate(),status='rejected',description='资源不足驱逐或端口配置错误导致故障')
    answer=review_answer(hypothesis_reviews=[dict(candidate_review(),status='contradicted',
        contradicting_evidence_ids=[eid],reason='当前副本0足以排除所有其它机制')])
    result=review_skill_diagnosis(root_cause='当前期望副本0，触发者待调查',reasoning='有限观测结论',confidence=.9,
        root_entity=entity,commands=rows,cluster_id='east',namespace='shop',service_scope={'status':'collected'},
        hypotheses=[h],call_model=lambda m:answer)
    item=result['hypothesis_review']['items'][0]
    assert item['reviewer_status']=='contradicted' and item['status']=='uncertain'
    assert not item['assertion_verified'] and result['needs_review']
    assert 'direct_falsification_not_observed' in item['rationale_limits']


def test_tool_context_records_host_collection_time_for_plain_json():
    from skill_runtime.tool_context import SkillToolContext
    from skill_runtime.ontology_history import collection_time
    context=SkillToolContext(runner=lambda *args:{'executed':True,'success':True,'data':'{}'})
    result=context.execute('kubectl',command='get pods -o json',namespace='shop')
    assert collection_time(result['timestamp']) is not None
    assert context.calls[0]['timestamp']==result['timestamp']


@pytest.mark.parametrize('body', ['No resources found\nactual application failure',
    'No resources found', '{"kind":"EventList","items":[]}'])
def test_application_logs_cannot_use_empty_inventory_exceptions(body):
    rows=commands(); rows.append(dict(rows[-1],tool='kubectl',command='logs deployment/engine --tail=40',data=body))
    result, stages, _=reason(records=rows)
    assert stages==['reasoning']
    assert 'unreviewed_tool_output' in result['judge']['review_blockers']


def test_only_a_complete_empty_get_inventory_receipt_is_ignored():
    rows=commands(); rows.append(dict(rows[-1],command='get events -n shop',data='No resources found in shop namespace.'))
    result, _, _=reason(records=rows)
    assert result['judge']['needs_review'] is False
    rows[-1]['data'] += '\nWarning: actual error'
    result, _, _=reason(records=rows)
    assert result['judge']['needs_review']


def _review_with_text_context(rows, *, response_mode='valid'):
    from orchestrator.skill_review import review_skill_diagnosis
    calls=[]
    def model(messages):
        calls.append(messages)
        prompt=messages[-1]['content']
        ids=re.findall(r'"id":\s*"(ctx-[0-9a-f]{24})"', prompt)
        reviews=[{'id':identifier,'status':'no_observed_conflict'} for identifier in ids]
        if response_mode=='missing': reviews=[]
        if response_mode=='uncertain': reviews[0]['status']='uncertain'
        if response_mode=='conflict': reviews[0]['status']='conflict'
        if response_mode=='invalid_id': reviews[0]['id']=[]
        if response_mode=='duplicate': reviews=reviews+reviews
        return review_answer(context_reviews=reviews)
    root={'cluster_id':'east','namespace':'shop','kind':'Deployment','name':'engine',
          'uid':'engine-Deployment-uid','resource_version':'opaque-a'}
    result=review_skill_diagnosis(root_cause='Deployment engine 当前副本为零',reasoning='当前对象已读取',
        confidence=.9,root_entity=root,commands=rows,cluster_id='east',namespace='shop',
        service_scope={'status':'collected','candidate_workloads':['engine']},hypotheses=[],call_model=model)
    return result,calls


@pytest.mark.parametrize('command,text', [
    ('describe service gateway -n shop', 'Name: gateway\nSelector: backend=engine\nEvents: <none>\n'),
    ('get events -n shop --field-selector involvedObject.name=gateway',
     'LAST SEEN TYPE REASON OBJECT MESSAGE\n1m Warning Failed Service/gateway example\n'),
    ('get events -n shop --field-selector=involvedObject.uid=engine-Deployment-uid --sort-by=.lastTimestamp',
     'LAST SEEN TYPE REASON OBJECT MESSAGE\n1m Warning Failed Deployment/engine example\n'),
    ('get events -n shop --field-selector involvedObject.uid=gateway-Service-uid',
     'LAST SEEN TYPE REASON OBJECT MESSAGE\n1m Warning Failed Service/gateway example\n'),
])
def test_complete_scoped_text_is_reviewed_as_unbound_context(command,text):
    rows=commands(); rows.append({**copy.deepcopy(rows[0]),'command':command,'data':text,'sample':text,
                                  'output_complete':True})
    result,calls=_review_with_text_context(rows)
    assert len(calls)==1 and not result['needs_review']
    assert json.dumps(text, ensure_ascii=False) in calls[0][-1]['content']
    assert ('uid_selector_unverified_rows' if 'involvedObject.uid' in command else 'name_only_unverified') in calls[0][-1]['content']
    assert len(result['skill_review']['text_context_ids']) == 1
    assert all('ctx-' not in fact['id'] for fact in result['review_evidence'])
    assert result['skill_review']['execution_authorized'] is False


@pytest.mark.parametrize('change', [
    {'output_complete':False}, {'output_complete':None}, {'timestamp':''}, {'sample':'truncated'},
    {'data':'x'*1201,'sample':'x'*1201}, {'command':'describe service other -n shop'},
    {'command':'describe service gateway -n other'}, {'command':'describe service gateway -n shop --show-events=false'},
    {'command':'get events -n shop --field-selector involvedObject.name=other'},
    {'command':'get events -n shop --field-selector=involvedObject.uid=unobserved'},
    {'command':'logs deployment/engine -n shop'},
])
def test_unattested_unscoped_or_incomplete_text_remains_blocked(change):
    text='Name: gateway\nEvents: <none>\n'
    rows=commands(); rows.append({**copy.deepcopy(rows[0]),'command':'describe service gateway -n shop',
        'data':text,'sample':text,'output_complete':True,**change})
    result,calls=_review_with_text_context(rows)
    assert not calls and result['needs_review']
    assert 'unreviewed_tool_output' in result['review_blockers']


@pytest.mark.parametrize('mode',['missing','uncertain','conflict','invalid_id','duplicate'])
def test_text_context_requires_an_exact_unambiguous_model_assessment(mode):
    text='Name: gateway\nEvents: <none>\n'
    rows=commands(); rows.append({**copy.deepcopy(rows[0]),'command':'describe service gateway -n shop',
                                  'data':text,'sample':text,'output_complete':True})
    result,calls=_review_with_text_context(rows,response_mode=mode)
    assert len(calls)==1 and result['needs_review']
    assert 'text_context_review_incomplete_or_conflicting' in result['review_blockers']


def test_context_completion_attestation_is_forwarded_without_defaulting_to_true():
    from skill_runtime.tool_context import SkillToolContext
    for attested,expected in [(True,True),(False,False),(None,False)]:
        context=SkillToolContext(runner=lambda *a,**k:{'executed':True,'success':True,
            'data':'text','output_complete':attested})
        result=context.execute('kubectl',command='describe service gateway -n shop',namespace='shop')
        assert result['output_complete'] is expected and context.calls[0]['output_complete'] is expected


@pytest.mark.parametrize('attested,stdout,expected', [(True,'complete\n',True),
    (False,'complete\n',False),(None,'complete\n',False),(True,'x'*1201,False)])
def test_host_rejects_unattested_or_oversized_text_completion(attested,stdout,expected):
    agent=SkillAgent(registry=None,skills_dir=ROOT/'skill_runtime/skills',
        kubectl_runner=lambda *a:{'ok':True,'executed':True,'stdout':stdout,'output_complete':attested})
    record=agent._run_kubectl('describe service gateway -n shop','shop',kubectl_available=True,
                              payload={'cluster_id':'east'})
    assert record['success'] and record['output_complete'] is expected
    assert record['data']==stdout


@pytest.mark.parametrize('returncode,stderr,expected',[(0,'',True),(0,'warning',False),(1,'failure',False)])
def test_cluster_runner_attests_only_complete_success_without_stderr(monkeypatch,returncode,stderr,expected):
    from types import SimpleNamespace
    import web_app.app as web
    monkeypatch.setattr(web,'_get_config',lambda:SimpleNamespace(kubernetes=SimpleNamespace(use_ssh=False)))
    monkeypatch.setattr(web.subprocess,'run',lambda *a,**k:SimpleNamespace(
        returncode=returncode,stdout='result\n',stderr=stderr))
    record=web._agent_skill_kubectl_runner('describe service gateway -n shop','shop',{})
    assert record['output_complete'] is expected and record['stdout']=='result\n'


def test_malformed_resource_kind_is_a_serializable_review_refusal():
    rows=commands(); rows.append(dict(rows[-1],command='get deployment/engine -n shop -o json',
        data=json.dumps({'kind':['Deployment'],'metadata':{'name':'engine','namespace':'shop'}})))
    result, stages, _=reason(records=rows)
    assert stages==['reasoning'] and result['judge']['needs_review']
    json.dumps(result['judge'],allow_nan=False)


def test_failed_review_cannot_reuse_a_prior_successful_transport_receipt():
    prior={'event':'llm_independent_review_result','provider_receipt':complete_receipt()}
    result, _, _=reason(RuntimeError('unavailable'),seeded_events=[prior])
    assert result['judge']['needs_review']
    assert result['judge']['skill_review']['provider_receipt'] is None


def test_long_unreviewed_tail_cannot_receive_a_pass():
    result, _, _ = reason(root='有界观测结论。'*100+'未经观测的尾部原因')
    assert result['judge']['needs_review']
    assert 'review_input_exceeds_budget' in result['judge']['review_blockers']


def test_ontology_and_strategy_use_the_persisted_review_but_deny_execution():
    from operational_ontology import build_investigation, action_context
    result, _, _ = reason()
    view = build_investigation({'id': 'review-test', 'cluster_id': 'east', 'namespace': 'shop',
        'status': 'completed', 'result': result})
    assert view['decision']['review_status'] == 'reviewed'
    assert view['review_evidence_links']
    assert all(row['status'] == 'resolved' for row in view['review_evidence_links'])
    action = action_context(view)
    assert 'independent_review_required' not in action['blockers']
    assert 'diagnosis_gate_not_allowed' in action['blockers']
    assert not action['recorded_conditions_met']
    reviews = result['diagnostic_strategy']['independent_reviews']
    assert len(reviews) == 1 and reviews[0]['needs_review'] is False
    typed = result['diagnostic_strategy']['scale_zero_evidence']
    assert typed['execution_authorized'] is False
    assert typed['eligible_for_further_review'] is False
    assert 'review_receipt_incomplete' in typed['blockers']
    from diagnostic_strategy import strategy_view
    saved_view = strategy_view({'id': 'review-test', 'status': 'completed', 'result': result})
    assert saved_view['scale_zero_evidence'] == typed


def test_saved_skill_review_binds_guarded_scale_contract_without_opening_public_gate(monkeypatch):
    from types import SimpleNamespace
    import web_app.app as web
    from operational_ontology import build_investigation, action_context
    from orchestrator.skill_scale_evidence import assess_scale_zero_evidence
    scope = {'status':'collected','gaps':[], 'candidate_workloads':['engine'],
             'selected_pod_count':0, 'relation':'matches_workload_template'}
    result, _, _ = reason(scope=scope)
    result['fault_type'] = 'ServiceUnavailable'
    result['judge']['skill_review']['provider_receipt'] = complete_receipt()
    proof = assess_scale_zero_evidence(root_entity=result['root_entity'], service='gateway', scope=scope, judge=result['judge'])
    assert proof['eligible_for_further_review'] is True
    result['diagnostic_strategy']['scale_zero_evidence'] = proof
    run = {'id':'rca-test','status':'completed','cluster_id':'east','namespace':'shop',
           'guarded_auto_recovery':True,'result':result}
    model = build_investigation(run)
    assert any(relation['type'] == 'matches_workload_template' for relation in model['relations'])
    assert all(observation['origin'] == 'committed_tool' for observation in model['observations'])
    cfg = SimpleNamespace(remediation=SimpleNamespace(auto_loop_enabled=True, auto_scale_targets=[{
        'cluster_id':'east','namespace':'shop','service':'gateway','deployment':'engine','replicas':1}]))
    monkeypatch.setattr(web, '_get_config', lambda:cfg)
    assert action_context(model)['recorded_conditions_met'] is False
    context=web._guarded_skill_scale_context(run, model)
    assert context['recorded_conditions_met'] is True
    assert context['guarded_skill_scale_contract']['service'] == 'gateway'


@pytest.mark.parametrize('crowded', [False, True])
def test_skill_followup_executes_and_rechecks_without_erasing_rejection(monkeypatch, crowded):
    from diagnostic_strategy import tool_evidence_catalog
    agent = SkillAgent(registry=None, skills_dir=ROOT/'skill_runtime/skills')
    if crowded:
        agent.llm_hypothesis_timeout_s = 3
    entity = {'cluster_id':'east','namespace':'shop','kind':'Deployment','name':'engine',
              'uid':'engine-Deployment-uid','resource_version':'opaque-a'}
    calls, stages, review_deadlines = [], [], []
    def model(stage, messages, **kwargs):
        stages.append(stage)
        if stage == 'reasoning':
            return {'root_cause':'Deployment/engine 的期望副本为零', 'root_entity':entity,
                'confidence':.9, 'reasoning_chain':'当前对象状态', 'hypothesis_assessments':[
                    {'id':'H2','status':'rejected','confidence':.4,'supporting_evidence_ids':[],
                     'contradicting_evidence_ids':[],'unresolved_questions':['缺少直接反证'],'next_agents':[]}]}
        if stage == 'hypothesis_followup':
            return {'hypotheses':[{'id':'H2','status':'active','confidence':.4,
                'supporting_evidence_ids':[], 'contradicting_evidence_ids':[],
                'unresolved_questions':[], 'next_agents':[]}]}
        assert stage == 'independent_review'
        review_deadlines.append(kwargs.get('request_timeout_s'))
        return review_answer(hypothesis_reviews=[{'id':'H2','status':'uncertain',
            'supporting_evidence_ids':[], 'contradicting_evidence_ids':[], 'reason':'仍缺少直接反证'}])
    agent._call_llm_json = model
    def read(command, namespace, **kwargs):
        calls.append(command)
        data = ('No resources found in shop namespace.' if command.startswith('get events')
                else commands()[-1]['data'])
        return {'command':command,'success':True,'executed':True,'data':data,'sample':data}
    monkeypatch.setattr(agent, '_run_kubectl', read)
    rows = commands()
    if crowded:
        for i in range(25):
            pod = {'kind':'Pod', 'metadata':{'namespace':'shop', 'name':f'pod-{i}',
                'uid':f'pod-uid-{i}', 'resourceVersion':'v1'}}
            rows.append({'command':projection_command('Pod','shop',f'pod-{i}'), 'namespace':'shop',
                'cluster_id':'east','success':True,'executed':True,'timestamp':AT,'data':json.dumps(pod)})
    old_ids = {r['id'] for r in tool_evidence_catalog(rows, limit=24)}
    evidence = {'agent_evidence_collection': {'commands':rows, 'service_scope':{
        'status':'collected','candidate_workloads':['engine'],'gaps':[]}}}
    result = {'diagnosis':{'root_cause':'待诊断','confidence':.6}, 'skill_runtime':{'runs':[]}}
    agent.reason_about_result(SkillAgentRequest('HTTP 502','shop',{'payload':{'cluster_id':'east'}}),
        hypotheses=[{'id':'H2','description':'需排除的候选机制','confidence':.4}],
        verification_plan={},evidence=evidence,skill_result=result)
    strategy = evidence['diagnostic_strategy']
    assert len(calls) == 3 and calls[1].startswith('get events')
    assert stages == ['reasoning','independent_review','hypothesis_followup','independent_review']
    assert review_deadlines == [agent.llm_hypothesis_timeout_s, min(20, agent.llm_hypothesis_timeout_s)]
    assert strategy['followup']['stop_reason'] == 'followup_collected_review_required'
    assert len(strategy['independent_reviews']) == 2 and not strategy['adaptive_skill_replanning_enabled']
    assert len(strategy['rounds'][0]['catalog']) >= 5
    if crowded:
        assert {r['id'] for r in strategy['rounds'][0]['catalog']} - old_ids, 'follow-up observations must reach reassessment'
    candidate = strategy['rounds'][0]['after'][0]
    assert candidate['proposed_status'] == 'rejected' and 'unverified_rejection' in candidate['validation_errors']
    assert result['diagnosis']['judge']['needs_review'] and not result['diagnosis']['automation_gate']['allowed']


def test_pod_previous_termination_reaches_reasoning_review_and_strategy_without_becoming_cause():
    rows = commands()
    pod = {'kind':'Pod','projection':PROJECTION,'metadata':{'namespace':'shop','name':'engine-pod',
        'uid':'pod-uid','resourceVersion':'pod-version'},'status':{'phase':'Running','containerStatuses':[
        {'name':'app','state':{'running':{}},'lastState':{'terminated':{'reason':'OOMKilled',
            'exitCode':137,'finishedAt':'2026-10-27T01:59:00Z'}}}]}}
    rows.append({'command':projection_command('Pod','shop','engine-pod'),'namespace':'shop','cluster_id':'east',
        'success':True,'executed':True,'timestamp':AT,'data':json.dumps(pod)})
    result, stages, prompts = reason(records=rows)
    initial = json.loads(prompts[0][-1]['content'])['pod_termination_evidence']
    item = initial['items'][0]
    assert item['state']=='previous_state' and item['pod_uid']=='pod-uid' and item['reason']=='OOMKilled'
    assert not item['causality_proven'] and not initial['incident_window_bound']
    assert 'independent_review' in stages and 'Pod lastState describes a previous termination' in prompts[-1][-1]['content']
    final = result['diagnostic_strategy']['pod_termination_evidence']
    assert final['items'][0]['observation_id']==item['observation_id']
    assert not final['execution_authorized'] and not final['absence_is_refutation']


@pytest.mark.parametrize('invented',[False,True])
def test_selector_followup_is_visible_to_reassessment_and_rejects_unresolved_ids(monkeypatch,invented):
    from diagnostic_strategy import tool_evidence_catalog
    import orchestrator.skill_agent as module
    agent=SkillAgent(registry=None,skills_dir=ROOT/'skill_runtime/skills')
    entity={'cluster_id':'east','namespace':'shop','kind':'Deployment','name':'engine',
            'uid':'engine-Deployment-uid','resource_version':'opaque-a'}
    ref=tool_evidence_catalog(commands())[0]['id']
    calls=[]
    def model(stage,messages,**kwargs):
        if stage=='reasoning':
            return {'root_cause':'Deployment/engine 副本为零','root_entity':entity,'confidence':.9,
                'reasoning_chain':'已观察对象状态','hypothesis_assessments':[{'id':'H2','status':'rejected',
                    'confidence':.4,'supporting_evidence_ids':[],'contradicting_evidence_ids':[]}]}
        if stage=='hypothesis_followup':
            calls.append(json.loads(messages[-1]['content'])['selector_ownership_evidence'])
            return {'hypotheses':[{'id':'H2','status':'active','confidence':.4,
                'supporting_evidence_ids':[],'contradicting_evidence_ids':[]}]}
        assert stage=='independent_review'
        return review_answer(hypothesis_reviews=[{'id':'H2','status':'uncertain',
            'supporting_evidence_ids':[],'contradicting_evidence_ids':[],'reason':'缺少直接反证'}])
    agent._call_llm_json=model
    def read(command,namespace,**kwargs):
        data='No resources found in shop namespace.' if command.startswith('get events') else commands()[-1]['data']
        return {'command':command,'success':True,'executed':True,'data':data,'sample':data}
    monkeypatch.setattr(agent,'_run_kubectl',read)
    def selector(**kwargs):
        return ({'attempted':True,'stop_reason':'selector_observations_collected',
            'items':[{'pod':'engine-pod','observation_ids':['obs-invented' if invented else ref]}],
            'absence_is_refutation':False,'execution_authorized':False},[])
    monkeypatch.setattr(module,'collect_selector_ownership',selector)
    evidence={'agent_evidence_collection':{'commands':commands(), 'service_scope':{
        'status':'collected','candidate_workloads':['engine'],'gaps':[]}}}
    result={'diagnosis':{'root_cause':'待诊断','confidence':.6},'skill_runtime':{'runs':[]}}
    agent.reason_about_result(SkillAgentRequest('HTTP 502','shop',{'payload':{'cluster_id':'east','service':'gateway'}}),
        hypotheses=[{'id':'H2','description':'Service selector 与 Pod 标签不匹配','confidence':.4}],
        verification_plan={},evidence=evidence,skill_result=result)
    recorded=evidence['diagnostic_strategy']['selector_ownership_evidence']
    assert calls and calls[0]==recorded and result['diagnosis']['judge']['needs_review']
    if invented:
        assert recorded['items']==[] and recorded['stop_reason']=='selector_evidence_catalog_limit'
        assert 'selector_ownership_incomplete' in result['diagnosis']['judge']['review_blockers']
    else:
        assert recorded['items'][0]['observation_ids']==[ref]


def cpu_pressure_snapshot():
    records = commands()
    pod = copy.deepcopy(records[0])
    pod['command'] = projection_command('Pod', 'shop', 'worker-a')
    pod['data'] = json.dumps({
        'kind': 'Pod', 'projection': PROJECTION, 'observed_at': AT,
        'metadata': {'namespace': 'shop', 'name': 'worker-a', 'uid': 'worker-a-uid',
                     'resourceVersion': 'pod-version'},
        'status': {'phase': 'Running'},
    })
    records.append(pod)
    sample = {
        'signal': 'service_backend_cpu_throttle', 'namespace': 'shop',
        'service': 'gateway', 'service_uid': 'gateway-Service-uid', 'service_resource_version': 'opaque-a',
        'pod': 'worker-a', 'pod_uid': 'worker-a-uid', 'cpu_throttle_ratio': .93,
        'threshold': .25, 'timestamp': 1793066400.0, 'collected_at': 1793066403.0,
    }
    return records, sample


def test_resource_metric_enters_independent_review_without_authorizing_recovery():
    from operational_ontology import build_investigation
    from orchestrator.skill_review import review_skill_diagnosis

    records, sample = cpu_pressure_snapshot()
    sample.update(cpu_usage_cores=.18, cpu_reported_limit_cores=.2, cpu_limit_ratio=.01)
    prompts = []

    def review(messages):
        prompts.append(messages[-1]['content'])
        return review_answer(supported_evidence_ids=['E1'])

    outcome = review_skill_diagnosis(
        root_cause='Pod/worker-a 发生 CPU 配额节流，业务影响未确定',
        reasoning='近一分钟节流比例超过阈值，缺少证明业务影响的请求指标。',
        confidence=.7,
        root_entity={'cluster_id': 'east', 'namespace': 'shop', 'kind': 'Pod',
                     'name': 'worker-a', 'uid': 'worker-a-uid', 'resource_version': 'pod-version'},
        commands=records, cluster_id='east', namespace='shop', service_scope={'status': 'collected'},
        hypotheses=[], call_model=review, resource_observations=[sample],
    )
    receipt = outcome['skill_review']
    assert receipt['independent_role_call']
    assert len(receipt['resource_observation_ids']) == 1
    assert receipt['cited_resource_observation_ids'] == receipt['resource_observation_ids']
    assert receipt['review_state_count'] == 4
    assert 'service_backend_cpu_throttle' in prompts[0]
    assert '90.0%' in prompts[0]
    assert outcome['review_evidence'][0]['raw_ref']['cpu_limit_ratio'] == pytest.approx(.9)
    assert 'independent request evidence' in prompts[0]
    assert outcome['review_evidence'][0]['raw_ref']['pod_uid'] == 'worker-a-uid'
    assert receipt['execution_authorized'] is False
    investigation = build_investigation({'id': 'rca-unit', 'cluster_id': 'east', 'namespace': 'shop',
                                         'result': {'judge': outcome}})
    observation = next(item for item in investigation['observations']
                       if item['id'] == receipt['resource_observation_ids'][0])
    assert observation['origin'] == 'committed_metric'
    entity = next(item for item in investigation['objects'] if item['id'] == observation['entity_id'])
    assert entity['identity_status'] == 'uid_bound'
    assert observation['observed_at'] == sample['collected_at']
    assert float(observation['sampled_at']) == sample['timestamp']


@pytest.mark.parametrize('change', [
    {'pod_uid': 'replacement-pod'}, {'service_uid': 'recreated-service'},
    {'service_resource_version': 'another-selector-version'}, {'namespace': 'other'},
    {'collected_at': 1793066470.0}, {'timestamp': float('nan')}, {'cpu_throttle_ratio': .17},
])
def test_unbound_or_invalid_resource_measurements_are_excluded(change):
    from orchestrator.skill_review import bind_resource_review_facts
    from skill_runtime.service_evidence import observed_entity_catalog

    records, sample = cpu_pressure_snapshot()
    catalog = observed_entity_catalog(records, 'east', 'shop')
    assert bind_resource_review_facts([{**sample, **change}], catalog, cluster_id='east', namespace='shop') == []


def test_conflicting_named_read_blocks_the_resource_citation():
    from orchestrator.skill_review import bind_resource_review_facts
    from skill_runtime.service_evidence import observed_entity_catalog

    records, sample = cpu_pressure_snapshot()
    catalog = observed_entity_catalog(records, 'east', 'shop')
    pod = next(item for item in catalog if item['kind'] == 'Pod')
    conflict = {**pod, 'uid': 'replacement-pod'}
    assert bind_resource_review_facts([sample], catalog + [conflict], cluster_id='east', namespace='shop') == []
    assert bind_resource_review_facts([sample], catalog, cluster_id='west', namespace='shop') == []


def test_skipped_review_reports_input_problem_without_provider_failure():
    result, stages, _ = reason(proposal={'source_command_index': -1}, hypotheses=[candidate()])
    judge = result['judge']
    assert stages == ['reasoning']
    assert judge['skill_review']['independent_role_call'] is False
    assert judge['skill_review']['source_observation_count'] == 3
    assert judge['skill_review']['recording_status'] == 'skipped_input_incomplete'
    assert judge['review_blockers'] == ['root_identity_unresolved']
    assert judge['needs_review'] and not result['automation_gate']['allowed']


def test_skill_business_probe_only_uses_host_profiles_and_redacts_payload(monkeypatch):
    from agents import business_http_probe
    from types import SimpleNamespace
    from orchestrator.skill_review import bind_business_fact
    from skill_runtime.service_evidence import observed_entity_catalog
    target = dict(cluster_id='east', namespace='shop', service='gateway', service_uid='gateway-Service-uid',
                  url='http://127.0.0.1:1234/catalog', samples=2, interval_seconds=1, timeout_seconds=.5)
    reads = []
    def read(**kw):
        reads.append(kw)
        return SimpleNamespace(success=True, data=json.loads(commands()[0]['data']))
    def sample(settings, **kw):
        assert settings['url'] == target['url'] and kw['require_persistent_failure']
        return {'required_samples':2, 'recovered':False, 'observations':[
            {'status_code':200, 'passed':False, 'assertions_passed':False} for _ in range(2)]}
    monkeypatch.setattr(business_http_probe, 'observe_business_http', sample)
    agent = SkillAgent(registry={'kubectl':SimpleNamespace(execute=read)},
                       skills_dir=ROOT/'skill_runtime/skills', business_profiles=[target])
    assert agent._sample_business_path('west', 'shop', 'gateway') is None
    assert agent._sample_business_path('east', 'shop', 'other') is None
    assert not reads
    path = agent._sample_business_path('east', 'shop', 'gateway')
    assert len(reads) == 2 and path['reason'] == 'business_probe_failed'
    assert target['url'] not in json.dumps(agent.events)
    catalog = observed_entity_catalog(commands(), 'east', 'shop')
    def bound(p):
        return bind_business_fact(p, catalog, cluster_id='east', namespace='shop')
    fact = bound(path)
    assert 'JSON 断言通过 [False, False]' in fact['observation']
    assert fact['raw_ref']['primary'][0]['status_code'] == 200
    assert not bound(dict(path, service_uid='recreated'))
    assert not bound(dict(path, service_resource_version='different'))
    assert not bound(dict(path, status='unknown'))
    assert not bound(dict(path, status='healthy'))
    assert not bound(dict(path, port_observation={'target_port':18081, 'expected_target_port':8080}))


def test_failed_business_window_must_reach_reviewer_and_be_cited():
    from orchestrator.skill_review import review_skill_diagnosis
    from skill_runtime.service_evidence import observed_entity_catalog
    catalog = observed_entity_catalog(commands(), 'east', 'shop')
    path = dict(service='gateway', cluster_id='east', namespace='shop', service_uid='gateway-Service-uid',
        service_resource_version='opaque-a', status='unavailable', completed_at=1700000000,
        primary={'required_samples':2, 'observations':[{'status_code':502, 'passed':False}]*2},
        control={'required_samples':2, 'observations':[{'status_code':200, 'passed':True}]*2},
        port_observation={'target_port':18081, 'expected_target_port':8080}, reason='service_target_port_mismatch')
    def judge(p, refs):
        def review(messages):
            assert '实际转发端口 18081' in messages[-1]['content']
            return review_answer(supported_evidence_ids=refs)
        return review_skill_diagnosis(root_cause='业务请求失败，实际转发端口与配置契约不符', reasoning='对照后端正常',
            confidence=.8, root_entity=catalog[0], commands=commands(), cluster_id='east', namespace='shop',
            service_scope={'status':'collected'}, hypotheses=[], call_model=review, business_path=p)
    assert 'business_observation_not_cited' in judge(path, ['E2'])['review_blockers']
    accepted = judge(path, ['E1', 'E2'])
    assert not accepted['needs_review'] and not accepted['skill_review']['execution_authorized']
    stale = judge(dict(path, service_resource_version='new'), ['E1'])
    assert stale['review_blockers'] == ['business_observation_unresolved']
    assert not stale['skill_review']['independent_role_call']

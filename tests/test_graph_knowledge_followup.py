from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agents.event_agent import EventAgent
from diagnostic_strategy import InvestigationController, evidence_catalog
from memory.diagnostic_guides import search_guides
from operational_ontology import build_investigation
from web_app import app as web


def test_search_terms_and_exact_guide():
    assert search_guides(' EndpointSlices ')[0]['id'] == 'service-endpoints'
    assert search_guides('旧事件')[0]['id'] == 'resource-identity'
    assert [g['id'] for g in search_guides('service-selector')] == ['service-selector']
    assert search_guides(' ') == search_guides('Kafka') == []


@pytest.mark.asyncio
async def test_browse_guides_without_learned_records(monkeypatch):
    factory = Mock(side_effect=OSError())
    monkeypatch.setattr(web, '_get_fault_store', factory)
    guides = (await web.knowledge_guides())['guides']
    assert len({g['id'] for g in guides}) == len(guides) >= 12
    for guide in guides:
        assert guide['group'] and guide['applies'] and guide['evidence']
        assert len(guide['steps']) >= 3 and 'terms' not in guide
        assert search_guides(guide['title']) == [guide]
    factory.assert_not_called()
    result = await web.knowledge_search('CPU节流')
    assert result['guides'][0]['id'] == 'cpu-throttling'
    assert result['unavailable'] == ['rules', 'faults']


@pytest.mark.parametrize('query,expected', [
    ('OOMKilled', 'memory-oom'), ('转发端口', 'service-port'), ('ImagePullBackOff', 'image-pull'),
    ('HTTP 200 断言失败', 'business-response'), ('configmap', 'missing-config'),
    ('副本归零', 'replicas-zero'), ('链路追踪', 'trace-scope'), ('CrashLoopBackOff', 'restart-loop'),
])
def test_guide_search_for_operational_symptoms(query, expected):
    assert search_guides(query)[0]['id'] == expected


@pytest.mark.asyncio
async def test_guide_lookup_is_independent_and_search_reports_partial_failure(monkeypatch):
    store = Mock()
    store.query_similar_rules.side_effect = OSError()
    store.query_similar_faults.return_value = [{'description': 'case', 'source_incident_id': 'rca-test'}]
    factory = Mock(return_value=store)
    monkeypatch.setattr(web, '_get_fault_store', factory)
    guide = await web.knowledge_search('Service 无就绪端点', guides_only=True)
    assert len(guide['guides']) == 1 and guide['rules'] == guide['faults'] == []
    factory.assert_not_called()
    result = await web.knowledge_search('端点')
    assert result['guides'] and result['unavailable'] == ['rules']
    assert result['faults'][0]['source_incident_id'] == 'rca-test'


@pytest.mark.asyncio
@pytest.mark.parametrize('generation,service_version,expect_read,expect_receipt', [
    (3, '12', True, True), (2, '12', False, False), (3, '13', True, False),
])
async def test_observed_relation_drives_read_and_graph_citation(generation, service_version, expect_read, expect_receipt):
    def meta(name, uid, version):
        return {'name': name, 'namespace': 'shop', 'uid': uid, 'resourceVersion': version}
    dep = {'kind': 'Deployment', 'metadata': {**meta('engine', 'dep-uid', '11'), 'generation': 3},
           'spec': {'replicas': 1, 'template': {'metadata': {'labels': {'backend': 'api'}}}},
           'status': {'observedGeneration': generation, 'unavailableReplicas': 1}}
    svc = {'kind': 'Service', 'metadata': meta('gateway', 'svc-uid', '12'), 'spec': {'selector': {'backend': 'api'}}}
    slice_ = {'kind': 'EndpointSlice', 'metadata': {**meta('slice', 'slice-uid', '14'),
              'labels': {'kubernetes.io/service-name': 'gateway'},
              'ownerReferences': [{'kind': 'Service', 'name': 'gateway', 'controller': True, 'uid': 'svc-uid'}]},
              'addressType': 'IPv4', 'endpoints': []}
    commands = []
    def execute(command, namespace, **kwargs):
        commands.append(command)
        data = {'items': []}
        if command == 'get deployment,service,endpoints -o json':
            data['items'] = [dep, svc]
        elif command == 'get service gateway -o json':
            data = {**svc, 'metadata': meta('gateway', 'svc-uid', service_version)}
        elif 'endpointslices' in command:
            data['items'] = [slice_]
        return SimpleNamespace(success=True, data=data)
    agent = EventAgent(None, SimpleNamespace(get=lambda name: SimpleNamespace(execute=execute) if name == 'kubectl' else None))
    agent.summarize = False
    agent._fetch_events = lambda *args, **kwargs: ('', '')
    agent._fetch_node_status = lambda: ''
    agent._fetch_problem_pods = lambda _: []
    result = await agent.analyze('service endpoint diagnosis', 'shop')
    assert ('get service gateway -o json' in commands) == expect_read
    observations = [{**item, 'source_agent': 'event_agent'} for item in result['evidence_items']]
    def graph(items):
        model = build_investigation({'id': 'rca-test', 'cluster_id': 'qa', 'namespace': 'shop',
                                     'result': {'observations': items}})
        edge = next(e for e in model['relations'] if e['type'] == 'matches_workload_template')
        return edge.get('endpoint_followups', []), {o['id']: o for o in model['observations']}
    receipts, evidence = graph(observations)
    assert bool(receipts) == expect_receipt
    if expect_receipt:
        receipt, = receipts
        assert receipt['ready_endpoints'] == 0 and receipt['status'] == 'unavailable'
        raw = evidence[receipt['observation_id']]['raw_ref']
        assert raw['trigger_signal'] == 'deployment_not_ready' and raw['slice_versions'][0]['uid'] == 'slice-uid'
        catalog = evidence_catalog({'event_agent': result}, observations)
        def decision(support, budget, agents):
            ctrl = InvestigationController(agents, max_iterations=2, confidence_threshold=.9)
            return ctrl.decide(iteration=1, before=[], after=[{'id': 'H1', 'supporting_evidence_ids': support}],
                               catalog=catalog, novelty=ctrl.observe(catalog), selected_agents=['event_agent'],
                               results={'event_agent': result}, plan={}, budget_remaining=budget)['decision']
        agents = ['event_agent', 'log_agent', 'trace_agent', 'metric_agent']
        routed = decision([receipt['observation_id']], 10, agents)
        assert routed['next_agents'][0] == 'metric_agent' and routed['endpoint_observation_ids'] == [receipt['observation_id']]
        target = routed['metric_target']
        assert (target['service'], target['namespace'], target['uid']) == ('gateway', 'shop', 'svc-uid')
        def after_metrics(attempts, measured):
            ctrl = InvestigationController(agents, max_iterations=3, confidence_threshold=.9)
            ctrl.attempts['metric_agent'] = attempts
            rows = [*catalog, {'agent':'metric_agent','id':'metric-1','semantic_fingerprint':'http-1',
                               'http_series':{'service':measured,'namespace':'shop','latest':target['end']}}]
            return ctrl.decide(iteration=2, before=[], after=[{'id':'H1','supporting_evidence_ids':[receipt['observation_id']]}],
                               catalog=rows, novelty=ctrl.observe(rows), selected_agents=['event_agent'],
                               results={'event_agent':result}, plan={}, budget_remaining=10)['decision']
        assert after_metrics(1, 'unrelated')['metric_target'] == target
        assert 'metric_target' not in after_metrics(1, 'gateway')
        assert 'metric_target' not in after_metrics(2, 'unrelated')
        assert decision([], 10, agents).get('endpoint_observation_ids') is None
        assert decision([receipt['observation_id']], 0, agents)['next_agents'] == []
        assert decision([receipt['observation_id']], 10, agents[:-1]).get('endpoint_observation_ids') is None
        for field, bad in [('uid', 'recreated'), ('resource_version', 'stale')]:
            raw = next(item['raw_ref'] for item in observations if item['signal_type'] == 'service_endpoint_slice_followup')
            old = raw['related_workload']
            raw['related_workload'] = {**old, field: bad}
            assert not graph(observations)[0]
            raw['related_workload'] = old

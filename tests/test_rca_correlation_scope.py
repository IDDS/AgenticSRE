"""Exercise the engine handoff, including the real correlation matrix builder."""
import asyncio
import json

import pytest


@pytest.mark.parametrize('multiple_objects', [False, True])
def test_lifecycle_correlation_keeps_query_scope_and_full_review_audit(monkeypatch, tmp_path, multiple_objects):
    import orchestrator.rca_engine as engine
    from configs.config_loader import AppConfig
    from tools.base_tool import ToolRegistry
    from tools.llm_client import LLMClient

    cfg = AppConfig()
    cfg.llm.api_key = 'offline-regression-placeholder'
    cfg.memory.enabled = cfg.memory.auto_learn = cfg.evolution.enabled = False
    cfg.pipeline.enable_collaboration_optimization = cfg.pipeline.enable_recovery = False
    cfg.pipeline.max_evidence_iterations = 1
    monkeypatch.chdir(tmp_path)
    facts = [{'source': 'kubectl get pods -o json', 'signal_type': 'pod_waiting_state',
              'service': name, 'observation': f'Pod/{name} state is ImagePullBackOff',
              'raw_ref': {'namespace': 'shop', 'name': name, 'reason': 'ImagePullBackOff'}}
             for name in ('target', 'peer')]

    summary_modes = []

    class Collector:
        def __init__(self, *args):
            pass

        async def analyze(self, *args, **kwargs):
            if hasattr(self, 'summarize'):
                summary_modes.append(self.summarize)
            return {'evidence_items': facts, 'summary': 'namespace audit',
                    'problem_pods': [{'namespace': 'shop', 'name': n} for n in ('target', 'peer')],
                    'anomaly_details': {'cpu:peer': {'anomalies': [1] * 20}}}

    report_prompts = []

    def chat(self, messages, **kwargs):
        kwargs['_receipt']['completion_status'] = 'complete'
        if '最终 RCA 报告' in messages[0]['content']:
            report_prompts.append(messages[-1]['content'])
        if 'independent RCA evidence reviewer' in messages[0]['content']:
            return json.dumps(dict(judge_level=0, coherence_score=.9, evidence_score=.9,
                specificity_score=.9, actionability_score=.9, supported_evidence_ids=['E1'],
                unsupported_claims=[], contradictions=[]))
        return json.dumps({'hypotheses': [{'id': 'H1', 'confidence': .95}],
            'root_cause': 'Pod/target observed ImagePullBackOff', 'confidence': .9,
            'root_entity': {'namespace': 'shop', 'kind': 'Pod', 'name': 'target'},
            'fault_type': 'image_pull_error', 'reasoning_chain': 'observed image pull failure'})

    monkeypatch.setattr(LLMClient, 'chat', chat)
    for name in ('MetricAgent', 'LogAgent', 'TraceAgent', 'EventAgent', 'LLMInferenceAgent'):
        monkeypatch.setattr(engine, name, Collector)
    captured = []
    original = engine.CorrelationAgent.correlate

    def correlate(self, evidence):
        result = original(self, evidence)
        captured.append((evidence, result))
        return result

    monkeypatch.setattr(engine.CorrelationAgent, 'correlate', correlate)
    query = 'ImagePullBackOff: Pod/target' + (' and Pod/peer' if multiple_objects else '')
    result = asyncio.run(engine.run_rca(query, 'shop', config=cfg, registry=ToolRegistry()))
    assert result['status'] == 'completed' and captured
    evidence, correlation = captured[0]
    ranked = {row['service'] for row in correlation['anomaly_matrix']['ranked_services']}
    assert ('peer' in ranked) is multiple_objects
    assert any(item['service'] == 'target' for value in evidence.values()
               if isinstance(value, dict) for item in value.get('evidence_items', []))
    # Narrowing a reasoning input must not erase independent observations from review.
    assert any(fact['service'] == 'peer' for fact in result['judge']['review_evidence'])
    assert report_prompts and ('Pod/peer' in report_prompts[0]) is multiple_objects
    assert summary_modes and all(mode is multiple_objects for mode in summary_modes)


@pytest.mark.parametrize('available', ['initial', 'followup', 'neither', 'initial_timeout', 'unknown_probe', 'bad_body'])
def test_service_snapshots_are_collected_before_inference_and_retained(monkeypatch, tmp_path, available):
    import orchestrator.rca_engine as engine
    from agents import business_http_probe, service_resource_evidence
    from configs.config_loader import AppConfig
    from tools.base_tool import ToolRegistry
    from tools.llm_client import LLMClient

    cfg = AppConfig()
    cfg.kubernetes.cluster_id = 'qa'
    cfg.llm.api_key = 'offline-regression-placeholder'
    cfg.memory.enabled = cfg.memory.auto_learn = cfg.evolution.enabled = False
    cfg.pipeline.enable_collaboration_optimization = cfg.pipeline.enable_recovery = False
    cfg.pipeline.max_evidence_iterations = 1
    cfg.detection.sources_enabled['business_http'] = True
    monkeypatch.chdir(tmp_path)
    calls, model_prompts, events = [], [], []
    sample = {'signal': service_resource_evidence.CPU_THROTTLE_SIGNAL, 'namespace': 'shop',
              'service': 'checkout', 'service_uid': 'service-uid', 'service_resource_version': '22',
              'pod': 'worker-a', 'pod_uid': 'pod-uid', 'cpu_throttle_ratio': .91,
              'timestamp': 100.0, 'collected_at': 101.0, 'threshold': .25}

    def measure(registry, namespace, service, thresholds):
        assert (namespace, service) == ('shop', 'checkout')
        stage = 'followup' if model_prompts else 'initial'
        calls.append(stage)
        if stage == 'initial' and available == 'initial_timeout':
            raise TimeoutError
        return [sample] if stage == available else []

    def business(kubectl, cluster, namespace, service, profile):
        assert not model_prompts
        assert (cluster, namespace, service) == ('qa', 'shop', 'checkout')
        calls.append('business')
        if available == 'unknown_probe':
            return {'status': 'unknown', 'reason': 'service_changed_during_sampling'}
        if available == 'bad_body':
            return {'status': 'unavailable', 'reason': 'business_probe_failed',
                    'primary': {'observations': [{'status_code': 200, 'assertions_passed': False}]}}
        return {'status': 'healthy', 'reason': 'business_probe_passed',
                'namespace': namespace, 'service': service, 'service_uid': 'service-uid'}

    def chat(self, messages, **kwargs):
        kwargs['_receipt']['completion_status'] = 'complete'
        model_prompts.append(messages[0]['content'])
        return json.dumps({'root_cause': '业务影响未确定', 'confidence': .6, 'fault_type': 'unknown',
                           'reasoning_chain': '资源状态需根据实际观测判断',
                           'resource_observations': [{'pod': 'model-invented'}],
                           'business_path_observation': {'status': 'model-invented'},
                           'hypotheses': [{'id': 'H1', 'description': '另有观测待核实', 'confidence': .5}]})

    class Collector:
        def __init__(self, *args):
            pass

        async def analyze(self, *args, **kwargs):
            return {'evidence_items': [], 'summary': '无额外观测'}

    monkeypatch.setattr(service_resource_evidence, 'observe_service_cpu_pressure', measure)
    monkeypatch.setattr(business_http_probe, 'probe_profiles', lambda *args: [{'service': 'checkout'}])
    monkeypatch.setattr(business_http_probe, 'observe_business_service', business)
    monkeypatch.setattr(LLMClient, 'chat', chat)
    for name in ('MetricAgent', 'LogAgent', 'TraceAgent', 'EventAgent', 'LLMInferenceAgent'):
        monkeypatch.setattr(engine, name, Collector)
    registry = ToolRegistry()
    monkeypatch.setattr(registry, 'get', {'kubectl': object(), 'prometheus': object()}.get)
    result = asyncio.run(engine.run_rca('请调查 Service/checkout 的资源和可用性', 'shop',
        config=cfg, registry=registry, log_callback=events.append))
    assert result['status'] == 'completed'
    assert calls.count('business') == 1
    assert [call for call in calls if call != 'business'] == (
        ['initial'] if available == 'initial' else ['initial', 'followup'])
    final = result['result']
    expected_status = {'unknown_probe': 'unknown', 'bad_body': 'unavailable'}.get(available, 'healthy')
    assert final['business_path_observation']['status'] == expected_status
    facts = [item for item in result['diagnostic_strategy']['rounds'][0]['catalog']
             if item['signal_type'] == 'service_business_http_observed']
    if available == 'unknown_probe':
        assert not facts
        assert all(item['signal_type'] != 'service_business_http_observed'
                   for item in result['judge']['review_evidence'])
    if available == 'bad_body':
        assert 'HTTP [200]' in facts[0]['observation'] and '断言通过 [False]' in facts[0]['observation']
    assert final['business_path_observation']['completed_at'] >= final['business_path_observation']['started_at']
    if available in ('initial', 'followup'):
        expected = [{**sample, 'capture_stage': available}]
        assert final['resource_observations'] == expected
        assert any(obs['raw_ref'].get('capture_stage') == available for obs in result['observations'])
        for event in events:
            if isinstance(event, dict) and event.get('event') == 'result':
                assert event['data'].get('resource_observations') == expected
    else:
        assert 'resource_observations' not in final


@pytest.mark.parametrize('outcome', ['stable', 'recovered', 'timeout', 'new_version', 'late', 'absent',
                                    'changed_before_report', 'replacement_pod'])
def test_service_snapshot_precedes_review_and_refreshes_on_closure(monkeypatch, tmp_path, outcome):
    from unittest.mock import MagicMock
    import orchestrator.rca_engine as engine
    from orchestrator import service_findings
    from orchestrator.diagnosis_closure import ClosurePlan
    from configs.config_loader import AppConfig
    from tools.base_tool import ToolRegistry
    from tools.llm_client import LLMClient

    cfg = AppConfig()
    cfg.kubernetes.cluster_id = 'east'
    monkeypatch.setattr('tools.llm_client.OpenAI', MagicMock())
    cfg.memory.enabled = cfg.memory.auto_learn = cfg.evolution.enabled = False
    cfg.pipeline.enable_collaboration_optimization = cfg.pipeline.enable_recovery = False
    cfg.pipeline.max_evidence_iterations = 1
    monkeypatch.chdir(tmp_path)
    prompts, reviews, checks = [], [], []
    trace_scopes = []

    class Collector:
        def __init__(self, *args):
            pass

        async def analyze(self, *args, **kwargs):
            return {'evidence_items': [], 'summary': '无额外观测'}

    class TraceCollector(Collector):
        async def analyze(self, *args, **kwargs):
            trace_scopes.append(kwargs)
            return await super().analyze(*args, **kwargs)

    def verify(tool, service, namespace, snapshot):
        assert (service, namespace) == ('payment', 'shop')
        checks.append(snapshot)
        later = len(checks) > 2
        if outcome == 'changed_before_report' and len(checks) > 1:
            return []
        if outcome == 'timeout' and later:
            raise TimeoutError
        if outcome == 'absent' or (outcome == 'late' and not later) or (outcome == 'recovered' and later):
            return []
        version = '12' if later and outcome == 'new_version' else '11'
        pod_uid = 'new' if later and outcome == 'replacement_pod' else 'original'
        return [{'scope': {'service': service, 'namespace': namespace, 'uid': 'service-uid'},
                 'selector_match': {'kind': 'Pod', 'count': 1, 'objects': [{'name': 'p-3', 'uid': pod_uid}]},
                 'endpoint_observation': {'service_resource_version': version},
                 'observed_at': '2026-12-10T12:00:00+00:00', 'code': 'oom_killed',
                 'description': 'Service/payment 的可用后端数为 0',
                 'details': ['Pod/p-3 · worker · 容器终止原因为 OOMKilled']}]

    def chat(self, messages, **kwargs):
        kwargs['_receipt']['completion_status'] = 'complete'
        if any(term in messages[0]['content'] for term in ('最终 RCA 报告', 'RCA closure agent')):
            prompts.append(messages[-1]['content'])
        return json.dumps({'root_cause': '当前状态待确认', 'confidence': .6, 'fault_type': 'unknown',
                           'reasoning_chain': '需进一步核验', 'root_entity': None,
                           'service_findings': [{'code': 'model-invented'}],
                           'hypotheses': [{'id': 'H1', 'description': '可用性待核验', 'confidence': .5}]})

    original = engine.RCAJudge.judge

    def review(self, *args, **kwargs):
        verdict = original(self, *args, **kwargs)
        reviews.append(any(row['signal_type'] == 'service_backend_snapshot'
                           for row in verdict['review_evidence']))
        return verdict

    monkeypatch.setattr(service_findings, 'service_findings', verify)
    monkeypatch.setattr(engine.DiagnosisClosureManager, 'build_plan',
                        lambda *args, **kwargs: ClosurePlan(should_iterate=True, target_agents=['event_agent', 'trace_agent']))
    monkeypatch.setattr(engine, '_planned_evidence_agents', lambda *args, **kwargs: ['trace_agent'])
    monkeypatch.setattr(engine, '_selected_evidence_agents', lambda *args, **kwargs: ['trace_agent', 'event_agent'])
    monkeypatch.setattr(engine.RCAJudge, 'judge', review)
    monkeypatch.setattr(LLMClient, 'chat', chat)
    for name in ('MetricAgent', 'LogAgent', 'TraceAgent', 'EventAgent', 'LLMInferenceAgent'):
        monkeypatch.setattr(engine, name, Collector)
    monkeypatch.setattr(engine, 'TraceAgent', TraceCollector)
    result = asyncio.run(engine.run_rca('调查 Service/payment 的可用性', 'shop',
                                       config=cfg, registry=ToolRegistry()))
    assert result['status'] == 'completed' and len(checks) == 3
    assert trace_scopes == [{'namespace': 'shop', 'service': 'payment'}] * 2
    initial = outcome not in ('late', 'absent')
    current = outcome in ('stable', 'new_version', 'late', 'replacement_pod')
    first_report = initial and outcome != 'changed_before_report'
    assert ['Pod/p-3' in prompt for prompt in prompts] == [first_report, current]
    assert reviews == [first_report, current]
    first_catalog = result['diagnostic_strategy']['rounds'][0]['catalog']
    backend = [row for row in first_catalog if row['signal_type'] == 'service_backend_snapshot']
    assert bool(backend) == initial
    if initial:
        assert 'Pod/p-3' in backend[0]['observation']
        assert backend[0]['entity']['uid'] == 'service-uid'
    snapshots = [row for row in result['observations'] if row['signal_type'] == 'service_backend_snapshot']
    assert len(snapshots) == int(initial) + int(current)
    final = result['result']
    if current:
        assert final['service_findings'][0]['code'] == 'oom_killed'
    else:
        assert 'service_findings' not in final
    if outcome in ('recovered', 'timeout', 'new_version', 'changed_before_report', 'replacement_pod'):
        assert 'service_snapshot_changed_or_unverified' in final['automation_gate']['blockers']
        assert not final['automation_gate']['allowed']

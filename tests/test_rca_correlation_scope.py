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


@pytest.mark.parametrize('available', ['initial', 'followup', 'neither', 'initial_timeout'])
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
    assert final['business_path_observation']['status'] == 'healthy'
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

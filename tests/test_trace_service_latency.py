"""Service latency must not be substituted with the longest span in a trace."""
import asyncio
from types import SimpleNamespace

import pytest

from agents.trace_agent import TraceAgent
from tools.observability import JaegerTool


def jaeger(trace):
    tool = JaegerTool('http://jaeger.invalid')
    tool.session.get = lambda *args, **kwargs: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {'data': [trace]})
    return tool


def trace():
    return {'traceID': 'a' * 32,
            'processes': {'frontend': {'serviceName': 'frontend'}, 'rate': {'serviceName': 'rate'}},
            'spans': [{'processID': 'frontend', 'duration': 100000},
                      {'processID': 'rate', 'duration': 5000},
                      {'processID': 'rate', 'duration': 3000}]}


def test_jaeger_reports_distinct_trace_and_selected_service_span_duration():
    result = jaeger(trace()).execute(service='rate')
    assert result.success
    summary = result.data['traces'][0]
    assert summary['total_duration_us'] == 100000
    assert summary['service_max_span_duration_us'] == 5000


def test_trace_agent_calculates_percentiles_from_selected_service_spans():
    class Model:
        async def async_chat(self, *args, **kwargs):
            return 'reviewed summary'
    tool = jaeger(trace())
    agent = TraceAgent(Model(), SimpleNamespace(get=lambda name: tool if name == 'jaeger' else None))
    result = asyncio.run(agent.analyze('latency', service='rate'))
    assert result['latency_results']['rate']['p95_us'] == 5000
    assert result['latency_results']['rate']['count'] == 1


def test_missing_service_span_does_not_become_a_zero_or_trace_duration():
    result = jaeger(trace()).execute(service='unrelated')
    assert result.success
    assert result.data['traces'][0]['service_max_span_duration_us'] is None
    class Model:
        async def async_chat(self, *args, **kwargs):
            raise AssertionError('no usable latency evidence')
    tool = jaeger(trace())
    agent = TraceAgent(Model(), SimpleNamespace(get=lambda name: tool if name == 'jaeger' else None))
    result = asyncio.run(agent.analyze('latency', service='unrelated'))
    assert result['error'] and not result.get('latency_results')
    assert result['services_analyzed'] == 0 and result['services_fetched'] == 1


def namespace_tag(value):
    return {'key': 'k8s.namespace.name', 'value': value}


def test_qualified_target_is_selected_before_limit_and_scoped_before_maximum():
    sample = trace()
    for process_id, ns in [('frontend', 'other'), ('rate', 'shop')]:
        sample['processes'][process_id] = {'serviceName': 'rate.shop', 'tags': [namespace_tag(ns)]}
    sample['processes']['peer'] = {'serviceName': 'peer', 'tags': [namespace_tag('shop')]}
    sample['spans'].append({'processID': 'peer', 'duration': 300000})
    services = [f'peer{i}' for i in range(15)] + ['rate.other', 'rate.shop']
    queries = []

    def get(url, **kwargs):
        rows = services
        if url.endswith('/api/traces'):
            queries.append(kwargs['params']['service'])
            rows = [sample]
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {'data': rows})

    tool = jaeger(sample)
    tool.session.get = get
    agent = TraceAgent(object(), {'jaeger': tool})
    result = asyncio.run(agent.analyze('latency', service='rate', namespace='shop'))
    assert queries == ['rate.shop']
    item, = result['evidence_items']
    assert item['signal_type'] == 'trace_service_latency_observed'
    assert item['raw_ref']['namespace'] == 'shop'
    assert item['raw_ref']['p95_us'] == 5000 and item['raw_ref']['count'] == 1


@pytest.mark.parametrize('tags', [None, {}, [], [namespace_tag('elsewhere')],
                                  [namespace_tag('shop'), namespace_tag('elsewhere')]])
def test_namespace_must_be_unambiguous_for_both_lookup_modes(tags):
    sample = trace()
    sample['processes']['rate']['tags'] = tags
    agent = TraceAgent(object(), {'jaeger': jaeger(sample)})
    for lookup in ({'service': 'rate'}, {'trace_ids': [sample['traceID']]}):
        result = asyncio.run(agent.analyze('latency', namespace='shop', **lookup))
        assert result['error'] and not result['evidence_items']

"""
AgenticSRE Trace Agent
Fetches and analyzes distributed traces from Jaeger with Hero latency analysis.
"""

import logging
import math
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from tools.base_tool import ToolRegistry, ToolResult
from tools.llm_client import LLMClient
from tools.hero_analysis import HeroTraceAnalyzer
from tools.observability import jaeger_namespace_matches
from agents.evidence import make_evidence_item

logger = logging.getLogger(__name__)


class TraceAgent:
    """
    Trace analysis agent: fetches traces from Jaeger, runs Hero latency
    analysis + WeRCA time-window comparison, identifies slow spans and
    service bottlenecks.
    """

    SYSTEM_PROMPT = """You are a Kubernetes SRE distributed tracing expert.
Analyze the provided trace data and latency statistics.
Identify:
1. Services with abnormal latency (p95/p99 violations)
2. Bottleneck spans in the request chain
3. Latency degradation compared to baseline
4. Service-to-service call patterns that indicate issues
5. Error spans and their propagation

Be precise about latency values and service names. Per-service latency here is
the maximum duration of a span recorded by that service in each trace, including
child work; it is not exclusive CPU time, a proven bottleneck, or an SLO breach.
Do not assert a violation or degradation without its threshold or baseline.
Format as structured analysis."""

    def __init__(self, llm: LLMClient, registry: ToolRegistry):
        self.llm = llm
        self.registry = registry
        self.analyzer = HeroTraceAnalyzer()
        self.summary_max_tokens = 1024

    async def analyze(self, query: str, service: str = "",
                      namespace: str = "", trace_ids: Optional[List[str]] = None) -> Dict:
        """Run trace analysis for the given incident query."""
        if trace_ids is not None:
            return await self._analyze_exact(query, namespace, trace_ids)
        
        # Jaeger may index the bare name or a namespace-qualified name.
        # Discovery only identifies query candidates; process tags are still required.
        services = [s for s in self._list_services() if isinstance(s, str) and s] if namespace or not service else []
        if service:
            qualified = f'{service}.{namespace}'
            target_services = [s for s in (service, qualified) if s in services] or [service]
        else:
            target_services = list(dict.fromkeys(services))
            if namespace:
                target_services.sort(key=lambda name: not name.endswith('.' + namespace))
        all_traces = {}
        for svc in target_services[:10]:  # Limit
            traces = self._fetch_traces(svc, namespace)
            if traces:
                all_traces[svc] = traces
        if not all_traces:
            return {'agent':'trace_agent','services_analyzed':0,'error':True,'evidence_items':[],
                    'summary':'未取得范围匹配的链路，不能确认传播或判断业务健康。'}

        # Run Hero latency analysis per service
        latency_results = {}
        for svc, traces in all_traces.items():
            measured = [{**trace, 'duration': trace['service_max_span_duration_us']} for trace in traces
                        if isinstance(trace, dict)
                        and type(trace.get('service_max_span_duration_us')) in (int, float)
                        and math.isfinite(trace['service_max_span_duration_us'])
                        and trace['service_max_span_duration_us'] >= 0]
            analysis = self.analyzer.latency_analysis(measured)
            if analysis and analysis.get("count", 0) > 0:
                analysis['measurement_scope'] = 'maximum matched service span per trace; includes child work'
                analysis['traces_without_service_duration'] = len(traces) - len(measured)
                latency_results[svc] = analysis
        if not latency_results:
            return {'agent': 'trace_agent', 'services_analyzed': 0, 'services_fetched': len(all_traces), 'error': True,
                    'evidence_items': [], 'latency_results': {},
                    'summary': '链路中没有可用的目标服务 Span 时长，无法计算服务延迟。'}

        # Aggregated durations have no parent links, error tags or baseline.
        # Render them directly and let the RCA agents evaluate the raw evidence.
        items = []
        collected_at = datetime.now(timezone.utc).isoformat()
        for svc, result in latency_results.items():
            label = (f"Jaeger 服务 {svc} 近 1 小时采样 {result['count']} 条链路，"
                     f"每条链路中该服务最长 Span 的 P95 为 {result['p95_us']} μs，"
                     f"P99 为 {result['p99_us']} μs，包含子调用耗时。")
            stats = {key: result[key] for key in ('count', 'mean_us', 'p50_us', 'p95_us', 'p99_us', 'measurement_scope')}
            items.append(make_evidence_item('trace_service_latency_observed', label, service=svc,
                source='jaeger', timestamp=collected_at, raw_ref={**stats, 'namespace': namespace,
                    'jaeger_service': svc, 'lookback': '1h', 'collected_at': collected_at}))

        return {
            "agent": "trace_agent",
            "query": query,
            "services_analyzed": len(latency_results),
            "services_fetched": len(all_traces),
            "latency_results": latency_results,
            "evidence_items": items,
            "summary": '\n'.join(item['observation'] for item in items) + '\n未比较基线，不能单独证明性能退化或传播。',
        }

    async def _analyze_exact(self, query, namespace, trace_ids):
        """Read original spans; service summaries omit errors and parent links."""
        jaeger = self.registry.get('jaeger')
        ids = list(dict.fromkeys(t for t in trace_ids if isinstance(t,str)
                   and re.fullmatch(r'(?:[a-fA-F0-9]{16}|[a-fA-F0-9]{32})',t)))[:3]
        items, missing, seen = [], [], set()
        for trace_id in ids:
            response = jaeger.execute(trace_id=trace_id) if jaeger else None
            data = response.data if response and response.success and isinstance(response.data,dict) else {}
            traces = [t for t in data.get('data',[]) if t.get('traceID')==trace_id]
            if not traces:
                missing.append(trace_id)
                continue
            for trace in traces[:1]:
                for span in trace.get('spans',[])[:1000]:
                    process=trace.get('processes',{}).get(span.get('processID'),{})
                    if not jaeger_namespace_matches(process, namespace):
                        continue
                    resource={t['key']:t.get('value') for t in process.get('tags',[]) if isinstance(t,dict) and 'key' in t}
                    key=(trace_id,span.get('spanID'))
                    if key in seen:continue
                    seen.add(key)
                    tags={t['key']:t.get('value') for t in span.get('tags',[]) if isinstance(t,dict) and 'key' in t}
                    observation=dict(operation=span.get('operationName'),duration_us=span.get('duration'),
                        error=tags.get('error'),http_status=tags.get('http.status_code',tags.get('http.response.status_code')),
                        parent_links=span.get('references',[]))
                    items.append(make_evidence_item('trace_span_observed',str(observation),
                        service=resource.get('k8s.pod.name') or process.get('serviceName',''),source='jaeger',
                        timestamp=str(span.get('startTime','')),raw_ref=dict(trace_id=trace_id,span_id=span.get('spanID'),
                            namespace=namespace,pod_uid=resource.get('k8s.pod.uid'),**observation)))
        if not items:
            return dict(agent='trace_agent',error=True,evidence_items=[],missing_trace_ids=missing,
                        summary='未取得同 namespace 的原始 Span，传播假设未验证。')
        context='原始 Span 观测，不代表因果确认。\n'+str(items[:12])
        summary_error=''
        try:
            summary=await self.llm.async_chat([{'role':'system','content':self.SYSTEM_PROMPT},
                {'role':'user','content':context[:8000]}],max_tokens=self.summary_max_tokens,thinking=False)
        except Exception as exc:
            summary,summary_error='',type(exc).__name__
        return dict(agent='trace_agent',query=query,services_analyzed=len({i['service'] for i in items}),
            evidence_items=items[:30],missing_trace_ids=missing,partial=bool(missing) or len(items)>30,
            summary=summary or f'已取得 {len(items)} 份原始 Span；请核对错误标志与父子引用。',summary_error=summary_error)

    def _list_services(self) -> List[str]:
        """List available services in Jaeger."""
        jaeger = self.registry.get("jaeger")
        if jaeger is None:
            return []
        result = jaeger.execute()
        if result.success and isinstance(result.data, dict):
            rows = result.data.get("data")
            return rows if isinstance(rows, list) else []
        return []

    def _fetch_traces(self, service: str, namespace: str = "") -> List[Dict]:
        """Fetch traces for a service."""
        jaeger = self.registry.get("jaeger")
        if jaeger is None:
            return []
        result = jaeger.execute(service=service, limit=50, lookback="1h",
                                **({'namespace': namespace} if namespace else {}))
        if result.success and isinstance(result.data, dict):
            rows = result.data.get("traces")
            if not isinstance(rows, list):
                return []
            return [row for row in rows if isinstance(row, dict) and (not namespace or
                    (row.get('namespace') == namespace and row.get('service') == service))]
        return []

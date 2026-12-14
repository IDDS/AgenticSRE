"""Bounded service telemetry. No log bodies, unrestricted labels or trace attributes leave this module."""
from concurrent.futures import ThreadPoolExecutor, wait
import math
import re
import time

import requests

from tools.observability import jaeger_namespace_matches
from tools.source_http import endpoint, request_json

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_POD = re.compile(r"[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]|[a-z0-9]")
_ERROR = re.compile(r"\b(?:error|fatal|panic|exception|critical)\b", re.I)
_WINDOW = 900
_POOL = ThreadPoolExecutor(max_workers=12, thread_name_prefix="service-signals")


def _sample(n, summary):
    return {"state": "data" if n else "empty", "samples": n, "summary": summary}


def _logs(lines):
    errors = sum(bool(_ERROR.search(line)) for line in lines)
    return _sample(len(lines), f"抽样 {len(lines)} 行，含错误关键词 {errors} 行")


def _loki(url, ns, service, end):
    data = request_json(url, "/loki/api/v1/query_range", params={
        "query": f'{{namespace="{ns}",service_name="{service}"}}',
        "start": (end - _WINDOW) * 10**9, "end": end * 10**9,
        "direction": "backward", "limit": 100})
    if data["status"] != "success" or data["data"]["resultType"] != "streams":
        raise ValueError
    lines = []
    for stream in data["data"]["result"]:
        labels = stream["stream"]
        if labels.get("namespace") != ns or labels.get("service_name") != service:
            raise ValueError
        for stamp, line in stream["values"]:
            if (end - _WINDOW) * 10**9 <= int(stamp) <= end * 10**9 and len(lines) < 100:
                lines.append(line)
    return _logs(lines)


def _tempo(url, ns, service, end):
    # The same span must satisfy BOTH predicates. Root service and trace
    # duration can refer to another service, so report neither as local facts.
    query = f'{{ resource.service.name = "{service}" && resource.k8s.namespace.name = "{ns}" }}'
    data = request_json(url, "/api/search", params={
        "q": query, "start": end - _WINDOW, "end": end, "limit": 20})
    traces = data.get("traces")
    if traces is None and isinstance(data.get("metrics"), dict):
        traces = []
    if not isinstance(traces, list):
        raise ValueError
    ids = set()
    for trace in traces[:20]:
        value = trace["traceID"]
        if not re.fullmatch(r"[0-9a-fA-F]{16,32}", value):
            raise ValueError
        ids.add(value.lower())
    return _sample(len(ids), f"匹配目标服务与命名空间的调用链样本 {len(ids)} 条")


def _jaeger(url, ns, service, end):
    traces = set()
    durations = []
    unmatched = False
    for name in (f"{service}.{ns}", service):
        data = request_json(url, "/api/traces", params={
            "service": name, "start": (end - _WINDOW) * 10**6, "end": end * 10**6, "limit": 5})
        for trace in data["data"]:
            for span in trace["spans"]:
                process = trace["processes"].get(span.get("processID"), {})
                if process.get("serviceName") != name:
                    continue
                if not jaeger_namespace_matches(process, ns):
                    unmatched = True
                    continue
                duration = span["duration"]
                if not (type(duration) in (int, float) and math.isfinite(duration) and duration >= 0):
                    raise ValueError
                traces.add(trace["traceID"])
                durations.append(duration)
        if traces:
            break
    if not traces and unmatched:
        return {"state":"unverified", "summary":"存在同名服务，缺少匹配的命名空间标签"}
    text = f"匹配调用链 {len(traces)} 条"
    if durations:
        text += f"，目标服务最长 Span {max(durations) / 1000:.2f} ms"
    return _sample(len(traces), text)


def _metrics(url, ns, pods, end):
    names = "|".join(name.replace(".", r"\\.") for name in pods)
    query = ('sum by (namespace,pod) (rate(container_cpu_usage_seconds_total{'
             f'namespace="{ns}",pod=~"{names}",container!="",container!="POD"' + '}[5m]))')
    data = request_json(url, "/api/v1/query", params={"query":query, "time":end})
    if data["status"] != "success" or data.get("warnings"):
        raise ValueError
    values = {}
    for row in data["data"]["result"]:
        metric = row["metric"]
        pod = metric.get("pod")
        if metric.get("namespace") != ns or pod not in pods or pod in values:
            raise ValueError
        timestamp, value = map(float, row["value"])
        if not (end - 60 <= timestamp <= end + 5 and math.isfinite(value) and value >= 0):
            raise ValueError
        values[pod] = value
    return _sample(len(values), f"近 5 分钟 {len(values)}/{len(pods)} 个匹配 Pod 有 CPU 样本"
                   + (f"，合计 {sum(values.values()):.4f} 核" if values else ""))


def _pod_logs(reader, pod, namespace):
    lines = reader(pod, namespace)
    if not isinstance(lines, list):
        raise ValueError
    return _logs(lines[-100:])


def _run(fn, *args):
    try:
        return fn(*args)
    except (requests.RequestException, KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError, OSError):
        return {"state":"error", "summary":"读取失败或响应范围不符"}


def collect(urls, namespace, service, *, pods=(), read_logs=None):
    """Use only server-configured endpoints. All observations are context, never causal proof."""
    if not all(isinstance(v, str) and _LABEL.fullmatch(v) for v in (namespace, service)):
        return []
    end = int(time.time())
    selected = list(dict.fromkeys(p for p in pods if isinstance(p, str) and _POD.fullmatch(p)))[:10]
    tasks = {}
    for source, fn in (("Loki", _loki), ("Tempo", _tempo), ("Jaeger", _jaeger), ("Prometheus", _metrics)):
        raw = urls.get(source.lower() + "_url")
        if not raw or (fn is _metrics and not selected):
            continue
        try:
            url = endpoint(raw)
        except ValueError:
            url = ""
        if url:
            target = selected if fn is _metrics else service
            tasks[source] = _POOL.submit(_run, fn, url, namespace, target, end)
    if read_logs and selected:
        tasks["Kubernetes"] = _POOL.submit(_run, _pod_logs, read_logs, selected[0], namespace)
    if not tasks:
        return []
    done, pending = wait(tasks.values(), timeout=7)
    for job in pending:
        job.cancel()
    rows = []
    for source, job in tasks.items():
        if job in done and not job.exception():
            sample = job.result()
        else:
            sample = {"state":"error", "summary":"采集超时或不可用"}
        rows.append({"source":source, "namespace":namespace, "service":service, "end":end,
                     "window_s":300 if source == "Prometheus" else _WINDOW, "is_causal_proof":False,
                     **({"pod":selected[0]} if source == "Kubernetes" else {}), **sample})
    return rows


def configured_urls(config):
    return {key: getattr(config, key, "") for key in ("loki_url", "tempo_url") if getattr(config, key, "")}


def describe(rows):
    return "；".join(f"{row['source']} · {row['summary']}" for row in rows)

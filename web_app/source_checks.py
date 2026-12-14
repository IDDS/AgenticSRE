"""Read-only, bounded data availability checks. Return aggregates, never raw logs or spans."""
import ipaddress
import json
import re
import time
from urllib.parse import urlsplit

import requests


def endpoint(value):
    """Only accept a base address. Credentials belong at the deployment gateway."""
    if not isinstance(value, str):
        raise ValueError
    value = value.strip()
    if not value:
        return ""
    parsed = urlsplit(value)
    host = parsed.hostname
    if (parsed.scheme not in ("http", "https") or not host or parsed.username is not None
            or parsed.port == 0 or len(value) > 1024 or re.search(r"[^a-zA-Z0-9._:/\[\]~-]", value)
            or ".." in parsed.path.split("/") or host.endswith(".internal.google")):
        raise ValueError
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[a-zA-Z0-9._-]+", host) or re.fullmatch(r"[.0-9]+", host):
            raise ValueError
    else:
        address = getattr(address, "ipv4_mapped", None) or address
        if address.is_link_local or address.is_multicast or address.is_unspecified:
            raise ValueError
    return value.rstrip("/")


def _request(url, path, *, params=None, body=None):
    # No redirects, ambient .netrc credentials or forwarding client headers.
    with requests.Session() as session:
        session.trust_env = False
        with session.request("POST" if body else "GET", url + path, params=params, json=body,
                             allow_redirects=False, timeout=(3, 5), stream=True) as response:
            if response.status_code != 200:
                raise requests.HTTPError(response=response)
            result = bytearray()
            for chunk in response.iter_content(65536):
                result.extend(chunk)
                if len(result) > 2_000_000:
                    raise ValueError
            data = json.loads(result)
            if not isinstance(data, dict) or data.get("errors") or data.get("error"):
                raise ValueError
            return data


def _sample(count, unit, prefix=""):
    if not isinstance(count, int) or count < 0:
        raise ValueError
    return {"state": "data" if count else "empty", "detail": f"{prefix}{count} {unit}"}


def _items(values):
    if not isinstance(values, list):
        raise ValueError
    return values


def _query(key, url):
    end = int(time.time())
    start = end - 3600
    if key in ("prometheus_url", "otel_prometheus_url"):
        data = _request(url, "/api/v1/query", params={"query": "count(up)"})
        if data["status"] != "success":
            raise ValueError
        result = _items(data["data"]["result"])
        return _sample(int(result[0]["value"][1]) if result else 0, "个目标有 up 样本", "当前 · ")
    if key == "elasticsearch_url":
        data = _request(url, "/filebeat-*/_count", body={
            "query": {"range": {"@timestamp": {"gte": "now-1h", "lte": "now"}}}})
        if data.get("_shards", {}).get("failed"):
            raise ValueError
        return _sample(data["count"], "条日志", "近 1 小时 · filebeat-* · ")
    if key == "loki_url":
        data = _request(url, "/loki/api/v1/query_range", params={
            "query": '{namespace=~".+"}', "start": str(start * 10**9), "end": str(end * 10**9), "limit": 10})
        if data["status"] != "success":
            raise ValueError
        n = sum(len(_items(row["values"])) for row in _items(data["data"]["result"]))
        return _sample(n, "条日志样本", "近 1 小时 · 带 namespace 标签 · ")
    if key == "tempo_url":
        data = _request(url, "/api/search", params={"start": start, "end": end, "limit": 10})
        return _sample(len(_items(data["traces"])), "条调用链样本", "近 1 小时 · ")
    if key == "jaeger_url":
        services = _items(_request(url, "/api/services")["data"])
        if not services:
            return _sample(0, "个服务")
        for service in services[:3]:
            traces = _items(_request(url, "/api/traces", params={
                "service": service, "start": start * 10**6, "end": end * 10**6, "limit": 1})["data"])
            if traces:
                return _sample(len(traces), "条调用链样本", f"{len(services)} 个服务 · 近 1 小时 · ")
        return _sample(0, "条调用链", f"近 1 小时 · 抽查 {min(3, len(services))}/{len(services)} 个服务 · ")
    if key == "skywalking_url":
        def minute(ts):
            return time.strftime("%Y-%m-%d %H%M", time.gmtime(ts))
        data = _request(url, "/graphql", body={
            "query": "query Check($c: TraceQueryCondition!) {queryBasicTraces(condition:$c){ traces {start} }}",
            "variables": {"c": {"queryDuration": {"start": minute(start), "end": minute(end), "step": "MINUTE"},
                                "traceState": "ALL", "queryOrder": "BY_START_TIME",
                                "paging": {"pageNum": 1, "pageSize": 10}}}})
        return _sample(len(_items(data["data"]["queryBasicTraces"]["traces"])), "条调用链样本", "近 1 小时 · ")
    if key == "grafana_url":
        if _request(url, "/api/health")["database"] != "ok":
            raise ValueError
        return {"state": "connected", "detail": "健康检查通过，仅验证连接"}
    raise ValueError


def probe(key, value):
    try:
        url = endpoint(value)
        if not url:
            return {"state": "missing", "detail": "未配置或未发现可用地址"}
        return _query(key, url)
    except requests.HTTPError as exc:
        code = exc.response.status_code
        hint = "请检查网关认证和读取权限" if code in (401, 403) else "请检查查询 API 路径"
        return {"state": "error", "detail": f"HTTP {code} · {hint}"}
    except requests.RequestException:
        return {"state": "error", "detail": "连接失败，请检查网络、证书和服务状态"}
    except (KeyError, ValueError, IndexError, TypeError, OverflowError):
        return {"state": "error", "detail": "未获得有效查询结果，请核对数据源和接口版本"}


def pod_sample(shell, cluster_id, namespace):
    """Only count recent lines. Do not send log contents to the browser."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", namespace):
        raise ValueError
    result = shell(f"kubectl get pods -n {namespace} --field-selector=status.phase=Running -o json", 6, cluster_id)
    if not result.get("ok"):
        return {"state": "error", "detail": "无法列出 Pod，请检查集群和权限"}
    pods = json.loads(result["stdout"])["items"][:3]
    if not pods:
        return {"state": "empty", "detail": f"{namespace} 中没有运行中的 Pod"}
    readable = 0
    for item in pods:
        name = item["metadata"]["name"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", name):
            continue
        response = shell(f"kubectl logs -n {namespace} {name} --since=1h --tail=1 --all-containers", 5, cluster_id)
        if response.get("ok"):
            readable += 1
            if response.get("stdout", "").strip():
                return {"state": "data", "detail": f"{namespace} · 近 1 小时有容器日志"}
    if readable:
        return {"state": "empty", "detail": f"{namespace} · 抽查 {readable} 个 Pod，近 1 小时无日志"}
    return {"state": "error", "detail": "无法读取容器日志，请检查 pods/log 权限"}

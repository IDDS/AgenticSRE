"""Data-source routing, persistence and aggregate preview contracts."""
import json

import pytest
import requests
from fastapi.testclient import TestClient

import web_app.app as dashboard
from configs.config_loader import AppConfig
from web_app import source_checks as checks


@pytest.fixture
def client(tmp_path, monkeypatch):
    cfg = AppConfig()
    cfg.fault_targets.k8s_clusters = [
        {"id": "a", "name": "A", "context": "context-a"},
        {"id": "b", "name": "B", "jaeger_url": "https://b.test"}]
    monkeypatch.setattr(dashboard, "_state", {"config": cfg, "platform_config_revision": "default"})
    monkeypatch.setattr(dashboard, "reload_config", AppConfig)
    monkeypatch.setattr(dashboard, "_PLATFORM_CONFIG_FILE", tmp_path / "platform.json")
    monkeypatch.setattr(dashboard, "_FAULT_TARGETS_FILE", tmp_path / "profiles.json")
    return TestClient(dashboard.app)


def test_scope_version_and_cache(client, monkeypatch):
    catalog = "/api/observability/sources"
    default, a, b = client.get(catalog).json()["scopes"]
    dashboard._state.update(jaeger_urls={"a": "https://old.test"}, prometheus_url="https://old.test")
    urls = {k: "https://global.test/" + k for k in default["urls"]}
    change = {"base_revision": default["revision"], "observability": urls}
    response = client.put("/api/platform/config", json=change)
    assert response.status_code == 200
    assert client.put("/api/platform/config", json=change).status_code == 409
    assert client.get(catalog).json()["scopes"][0]["urls"] == urls
    assert dashboard._discover_prometheus_url() == urls["prometheus_url"]
    assert dashboard._discover_otel_prometheus_url() == urls["otel_prometheus_url"]
    assert dashboard._discover_jaeger_url() == urls["jaeger_url"] and "jaeger_urls" not in dashboard._state
    assert dashboard._discover_skywalking_url() == urls["skywalking_url"]


def test_cluster_patch_isolated_and_persistent(client, monkeypatch):
    catalog = "/api/observability/sources"
    patch = "/api/observability/cluster"
    _, a, b = client.get(catalog).json()["scopes"]
    for key in ("prometheus_url", "jaeger_url", "elasticsearch_url", "skywalking_url"):
        body = {"cluster_id": "a", "revision": a["revision"], "key": key, "url": "https://a.test/"}
        reply = client.patch(patch, json=body)
        assert reply.status_code == 200
        assert client.patch(patch, json=body).status_code == 409
        a["revision"] = reply.json()["revision"]
    dashboard._load_fault_targets()
    scoped = dashboard._cluster_scoped_config("a")
    assert scoped.observability.elasticsearch_url == "https://a.test"
    assert scoped.observability.prometheus_url == "https://a.test"
    assert dashboard._discover_jaeger_url("a") == "https://a.test"
    assert dashboard._discover_jaeger_url("b") == "https://b.test"
    assert dashboard._discover_skywalking_url("a") == "https://a.test"
    assert client.get(catalog).json()["scopes"][2] == b
    assert dashboard._find_k8s_cluster("a")["context"] == "context-a"
    assert not dashboard._get_config().observability.elasticsearch_url
    assert client.get("/api/observability/check?key=pods&cluster_id=unknown").status_code == 404
    assert client.get("/api/observability/check?key=unknown").status_code == 400
    called = []
    monkeypatch.setattr(checks, "probe", lambda key, url: called.append(url) or {"state": "empty"})
    client.get("/api/observability/check?key=jaeger_url&cluster_id=a&url=https://other.test")
    assert called == ["https://a.test"]
    monkeypatch.setattr(dashboard, "_save_fault_targets", lambda: (_ for _ in ()).throw(OSError()))
    assert client.patch(patch, json={**body, "revision": a["revision"], "url": ""}).status_code == 500
    assert dashboard._discover_skywalking_url("a") == "https://a.test"


@pytest.mark.parametrize("url", ["http://name@host", "http://host?x", "http://host/#fragment", "ftp://host",
                                 "http://169.254.169.254", "http://host:65536", "http://test/path/../p", 5])
def test_reject_invalid_address(client, url):
    response = client.put("/api/platform/config", json={"observability": {"jaeger_url": url}})
    assert response.status_code == 400
    assert not dashboard._PLATFORM_CONFIG_FILE.exists()


def test_no_otel_service_is_not_an_exception(client, monkeypatch):
    monkeypatch.setattr(dashboard, "_kubectl_sync", lambda cmd: "{}")
    assert client.get("/api/observability/check?key=otel_prometheus_url").json()["state"] == "missing"


@pytest.mark.parametrize("key, response, state", [
    ("prometheus_url", {"status":"success","data":{"result":[{"value":[0,"8"]}]}}, "data"),
    ("otel_prometheus_url", {"status":"success","data":{"result":[]}}, "empty"),
    ("prometheus_url", {"status":"error"}, "error"),
    ("jaeger_url", {"data":[]}, "empty"),
    ("elasticsearch_url", {"count":2}, "data"),
    ("elasticsearch_url", {"count":0,"_shards":{"failed":1}}, "error"),
    ("loki_url", {"status":"success","data":{"result":[{"values":[[1,"private line"]]}]}}, "data"),
    ("tempo_url", {"traces":[]}, "empty"),
    ("skywalking_url", {"data":{"queryBasicTraces":{"traces":[{"start":"1"}]}}}, "data"),
    ("grafana_url", {"database":"ok"}, "connected"),
    ("grafana_url", {"database":"failing"}, "error"),
])
def test_aggregate_checks(monkeypatch, key, response, state):
    monkeypatch.setattr(checks, "_request", lambda *args, **kwargs: response)
    result = checks.probe(key, "https://example.test")
    assert result["state"] == state
    assert "private line" not in str(result)


def test_jaeger_catalog_alone_does_not_prove_recent_traces(monkeypatch):
    def answer(url, path, **kwargs):
        return {"data": ["first","second"] if path == "/api/services" else []}
    monkeypatch.setattr(checks, "_request", answer)
    assert checks.probe("jaeger_url", "https://trace.test")["state"] == "empty"


def test_pod_log_sample_bounded(monkeypatch):
    def shell(cmd, timeout, cluster):
        assert cluster == "a" and "-n shop" in cmd
        if "get pods" in cmd:
            return {"ok": True, "stdout": json.dumps({"items":[{"metadata":{"name":"frontend"}}]})}
        assert "--tail=1" in cmd and "--since=1h" in cmd
        return {"ok": True, "stdout":"private line"}
    sample = checks.pod_sample(shell, "a", "shop")
    assert sample["state"] == "data" and "private line" not in str(sample)
    with pytest.raises(ValueError):
        checks.pod_sample(shell, "a", "invalid namespace")


def test_http_failure_is_safe(monkeypatch):
    def unavailable(*args, **kwargs):
        raise requests.Timeout("private details")
    monkeypatch.setattr(checks, "_request", unavailable)
    result = checks.probe("prometheus_url", "https://example.test")
    assert result["state"] == "error" and "private" not in str(result)


def test_diagnosis_tools_do_not_switch_cluster_on_failure(client, monkeypatch):
    from tools import build_tool_registry
    profile = dashboard._find_k8s_cluster("a")
    profile.update(prometheus_url="https://a.test", jaeger_url="https://traces.test",
                   elasticsearch_url="https://logs.test")
    cfg = dashboard._cluster_scoped_config("a")
    registry = build_tool_registry(cfg, isolated=True)
    assert registry.get("jaeger").base_url == "https://traces.test"
    assert registry.get("elasticsearch").base_url == "https://logs.test"
    prom = registry.get("prometheus")
    assert prom.pinned and prom.base_url == "https://a.test"
    calls = []

    def offline(url, **kwargs):
        calls.append(url)
        raise requests.ConnectionError()

    monkeypatch.setattr(prom.session, "get", offline)
    monkeypatch.setattr(prom, "_discover_prometheus_url", lambda: pytest.fail("unexpected global fallback"))
    assert not prom.execute(query="up").success
    assert not prom.execute(query="up", url="https://b.test").success
    assert calls == ["https://a.test/api/v1/query"]

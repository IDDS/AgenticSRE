"""Regression checks for scope, privacy and model-selected secondary reads."""
import json
from pathlib import Path
import time

import pytest
import requests

from orchestrator.skill_agent import SkillAgent, SkillAgentRequest
from skill_runtime.service_evidence import PROJECTION, projection_command
from tools import service_signals as signals
from tools.base_tool import ToolRegistry


def test_service_selectors_and_no_log_body(monkeypatch):
    def query(url, path, params):
        if path == "/api/search":
            assert 'resource.k8s.namespace.name = "shop"' in params["q"]
            assert 'resource.service.name = "cart"' in params["q"]
            row = {"traceID":"abc1234567890123", "rootServiceName":"peer"}
            return {"traces":[row,row]}
        assert params["query"] == '{namespace="shop",service_name="cart"}'
        stamp = params["end"]
        return {"status":"success", "data":{"resultType":"streams","result":[{
            "stream":{"namespace":"shop","service_name":"cart"},
            "values":[[str(stamp-1),"ERROR private text"],[str(stamp+1),"outside"]]}]}}
    monkeypatch.setattr(signals, "request_json", query)
    rows = signals.collect({"loki_url":"http://logs", "tempo_url":"http://trace"}, "shop", "cart")
    assert [r["samples"] for r in rows] == [1,1]
    assert all(r["is_causal_proof"] is False for r in rows)
    assert "关键词 1 行" in rows[0]["summary"]
    assert "private" not in str(rows) and "peer" not in str(rows)


@pytest.mark.parametrize("ns,name", [("","cart"),("shop",""),("other/ns","cart"),("shop",'cart"')])
def test_missing_or_ambiguous_scope_never_queries(ns,name,monkeypatch):
    monkeypatch.setattr(signals, "request_json", lambda *a, **kw: pytest.fail("out of scope"))
    assert signals.collect({"loki_url":"http://logs"},ns,name)==[]


def test_one_source_down_and_other_scope_is_not_a_healthy_response(monkeypatch):
    def query(url, path, params):
        if path == "/api/search":
            raise requests.Timeout("not for display")
        return {"status":"success","data":{"resultType":"streams","result":[{
            "stream":{"namespace":"peer","service_name":"cart"}, "values":[]} ]}}
    monkeypatch.setattr(signals,"request_json",query)
    rows = signals.collect({"loki_url":"http://logs","tempo_url":"http://trace"}, "shop", "cart")
    assert [r["state"] for r in rows] == ["error","error"]
    assert "not for display" not in str(rows)


def test_jaeger_process_scope_and_metric_target(monkeypatch):
    def query(url,path,params):
        if path == "/api/traces":
            return {"data":[{"traceID":"t","spans":[{"processID":"p","duration":400}],
                "processes":{"p":{"serviceName":params["service"],"tags":[{"key":"k8s.namespace.name","value":"other"}]}}}]}
        return {"status":"success","data":{"result":[{"metric":{"namespace":"shop","pod":"peer"},
                                                         "value":[time.time(),"1"]}]}}
    monkeypatch.setattr(signals,"request_json",query)
    rows = signals.collect({"jaeger_url":"http://trace","prometheus_url":"http://metrics"},
                           "shop","cart",pods=["bad/name","cart-1"],read_logs=lambda pod,ns:["one private line"])
    assert [r["state"] for r in rows]==["unverified","error","data"]
    assert rows[2]["pod"]=="cart-1" and "private" not in str(rows)


@pytest.mark.parametrize("variant", ["same","changed","recreated","other_namespace","no_read","failed","no_scope","write"])
def test_followup_requires_matching_service_identity(monkeypatch,variant):
    root = Path(__file__).resolve().parents[1]
    agent = SkillAgent(registry=ToolRegistry.isolated(),skills_dir=root/"skill_runtime"/"skills")
    agent._skill_owned_investigation=True
    agent._last_decision={"skill_calls":[{"skill_id":name,"stages":["detect","diagnose"]}
        for name in ("k8s.service_unavailable","tool.k8s_readiness")]}
    def item(uid,version,ns):
        return dict(tool="kubectl",executed=True,success=True,
            args={"command":projection_command("Service","shop","cart"),"namespace":ns},
            data=json.dumps({"kind":"Service","projection":PROJECTION,"metadata":
                dict(namespace="shop",name="cart",uid=uid,resourceVersion=version)}))
    command=item("v1","1","shop")
    other=item("v2" if variant=="recreated" else "v1","2" if variant=="changed" else "1",
               "other" if variant=="other_namespace" else "shop")
    class Run:
        def __init__(self,name): self.name=name
        def to_dict(self):
            if self.name=="k8s.service_unavailable":
                return {"skill":{"id":self.name},"stages":{"detect":{"status":"skipped"},
                    "diagnose":{"status":"error" if variant=="failed" else "skipped"}}}
            output={"tool_results":[command],"service_scope":{"status":"incomplete" if variant=="no_scope" else "collected"}}
            return {"skill":{"id":self.name},"run_id":self.name,"stages":{"diagnose":{"status":"ok","output":output}},
                    "trace":[{"stage":"diagnose","status":"ok","tool_calls":[] if variant=="no_read" else [other]}]}
    monkeypatch.setattr(agent.skill_executor,"run",lambda name,*a,**kw:Run(name))
    target=dict(cluster_id="east",namespace="shop",service="cart")
    request=SkillAgentRequest(query="inspect service", namespace="shop",skill_workflow={"payload":target})
    result=agent.select_and_invoke_skills(request,evidence={"agent_evidence_collection":{"commands":[]}},
        hypotheses=[{"id":"H1"}],stages=["detect","diagnose"],dry_run=variant!="write")
    if variant=="same":
        assert result["skill_runtime"]["selection_mode"]=="service_read_followup"
        assert result["skill_runtime"]["primary_skill_id"]=="generic.evidence_collection"
    else:
        assert result is None

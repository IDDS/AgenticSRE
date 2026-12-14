"""Read-only Service diagnosis using openJiuwen's WorkSwarm process SDK."""
import asyncio
import json
from datetime import datetime, timezone
import os
import re
import shutil
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from agents.business_http_probe import observe_business_path, probe_profiles
from integrations.hermes_skill_runtime import HermesSkillRuntimeClient
from skill_runtime.service_topology import project_resource

DNS_LABEL = r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
TOOLS = {
    "read_service": "Read the selected Kubernetes Service, ports, selector and configured business HTTP checks.",
    "read_endpoints": "Read EndpointSlices for the selected Service, including Pod references and readiness.",
    "read_pods": "Read readiness and phase of Pods matching the selected Service selector.",
}
CLUSTER_TOOLS = frozenset(TOOLS)
TOOLS.update({
    "list_diagnostic_skills": "List AgenticSRE diagnostic skills available to this Agent.",
    "run_diagnostic_skill": "Run a discovered Skill in detect and diagnose stages, dry-run only.",
})
SKILL_INPUT = {
    "type": "object", "properties": {"skill_id": {"type": "string", "maxLength": 128}},
    "required": ["skill_id"], "additionalProperties": False,
}
EMPTY_INPUT = {"type": "object", "properties": {}, "additionalProperties": False}
TOOL_DEFINITIONS = [
    {"name": name, "description": description,
     "input_schema": SKILL_INPUT if name == "run_diagnostic_skill" else EMPTY_INPUT}
    for name, description in TOOLS.items()
]


class Turn(BaseModel):
    cluster_id: str = Field(default="", max_length=128)
    namespace: str = Field(pattern=DNS_LABEL)
    service: str = Field(pattern=DNS_LABEL)
    question: str = Field(min_length=1, max_length=4000)
    session_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


def process_client(llm):
    from jiuwenswarm_sdk import Client
    binary = shutil.which(os.getenv("WORKSWARM_BIN", "/opt/workswarm/bin/jiuwenswarm-process"))
    if not binary:
        raise RuntimeError("WorkSwarm 运行时未安装")
    workspace = Path(os.getenv("WORKSWARM_WORKSPACE", "/tmp/agenticsre-workswarm-workspace"))
    workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    client = Client([binary], cwd=str(workspace), env={
        "JIUWENSWARM_DATA_DIR": os.getenv("WORKSWARM_DATA_DIR", "/opt/workswarm/.jiuwenswarm"),
        "API_KEY": llm.api_key or "", "API_BASE": llm.base_url or "",
        "MODEL_NAME": llm.model or "", "MODEL_PROVIDER": "OpenAI",
    })
    # The SDK merges env with the host environment. Its model transport treats
    # a present but empty proxy as a URL, so omit it only in the child.
    proxy_keys = {"http_proxy", "https_proxy", "all_proxy", "ftp_proxy"}
    client.env = {key: value for key, value in client.env.items()
                  if key.lower() not in proxy_keys or value.strip()}
    return client


class EvidenceUnavailable(ValueError):
    """Safe diagnostic for display to users and the Agent."""


def endpoint_observation(slices):
    readiness = {"true": 0, "false": 0, "unspecified": 0}
    sample = []
    shown = 0
    for item in slices:
        endpoints = item.get("endpoints") or []
        rows = []
        include_slice = len(sample) < 20
        for endpoint in endpoints:
            ready = (endpoint.get("conditions") or {}).get("ready")
            state = "true" if ready is True else "false" if ready is False else "unspecified"
            readiness[state] += 1
            if include_slice and len(rows) < 30:
                ref = endpoint.get("targetRef") or {}
                rows.append({"target": ref.get("name"), "target_kind": ref.get("kind"), "ready": ready})
        if include_slice:
            shown += len(rows)
            sample.append({"name": item["metadata"]["name"], "count": len(endpoints), "endpoints": rows})
    total = sum(readiness.values())
    return {"count": len(slices), "slices": sample, "readiness": readiness,
            "endpoint_count": total, "shown_endpoint_count": shown,
            "truncated": shown < total or len(sample) < len(slices)}


class InvestigationEvidence:
    """Host-side observations from the same GET responses used for the diagnosis."""

    def __init__(self, cluster_id, namespace):
        self.cluster_id = cluster_id
        self.namespace = namespace
        self.rows = []
        self.remaining_bytes = 256 * 1024
        self.incomplete = False

    def capture(self, tool, call_id, kind, resources):
        observed = datetime.now(timezone.utc).isoformat()
        limit = {"Service": 1, "EndpointSlice": 20, "Pod": 30}[kind]
        if len(resources) > limit:
            self.incomplete = True
        for resource in resources[:limit]:
            if resource.get("kind", kind) != kind or resource.get("metadata", {}).get("namespace") != self.namespace:
                self.incomplete = True
                continue
            # Keep typed topology only. Container status messages and last-termination
            # records can contain application output and are unnecessary for this graph.
            item = {**resource, "kind": kind}
            status = item.get("status") or {}
            item["status"] = {k: status[k] for k in ("phase", "podIP") if k in status}
            if kind == "EndpointSlice" and len(item.get("endpoints") or []) > 30:
                item.update(endpoints=item["endpoints"][:30], truncated=True)
                self.incomplete = True
            projected = project_resource(item)
            if not projected:
                self.incomplete = True
                continue
            if item.get("truncated"):
                projected["truncated"] = True
            if not projected["topology_fields_complete"]:
                self.incomplete = True
            projected.update(cluster_id=self.cluster_id, observed_at=observed)
            row = {"signal_type": "resource_topology_observed", "source_agent": "workswarm",
                   "source": f"{tool} · {call_id}", "timestamp": observed, "raw_ref": projected,
                   "observation": f"{kind}/{projected['metadata']['name']} 的只读资源观测"}
            size = len(json.dumps(row, ensure_ascii=False).encode())
            if size > self.remaining_bytes:
                self.incomplete = True
                continue
            self.remaining_bytes -= size
            self.rows.append(row)


async def read_evidence(name, namespace, service, read_json, *, evidence=None, call_id="",
                        cluster_id="", business_profiles=None):
    async def read(command):
        result = await read_json(command, namespace)
        if not isinstance(result, dict):
            raise EvidenceUnavailable("集群返回了无法解析的数据")
        if "error" in result or result.get("status") == "Failure":
            detail = str(result.get("reason") or result.get("error") or "").lower()
            if "forbidden" in detail:
                raise EvidenceUnavailable("集群拒绝读取权限")
            if "notfound" in detail or "not found" in detail:
                raise EvidenceUnavailable("集群中未找到目标对象")
            if "timeout" in detail or "timed out" in detail:
                raise EvidenceUnavailable("集群读取超时")
            raise EvidenceUnavailable("集群读取失败")
        return result

    if name == "read_endpoints":
        result = await read(f"get endpointslices -l kubernetes.io/service-name={service}")
        observation = endpoint_observation(result["items"])
        if evidence is not None:
            evidence.capture(name, call_id, "EndpointSlice", result["items"])
        return observation
    resource = await read(f"get service {service}")
    spec = resource["spec"]
    selector = spec.get("selector") or {}
    if evidence is not None:
        evidence.capture(name, call_id, "Service", [resource])
    if name == "read_service":
        ports = [{key: port[key] for key in ("name", "protocol", "port", "targetPort") if key in port}
                 for port in (spec.get("ports") or [])[:30]]
        observation = {"name": resource["metadata"]["name"], "type": spec.get("type"),
                       "selector": selector, "ports": ports, "ports_truncated": len(spec.get("ports") or []) > 30}
        if business_profiles:
            try:
                path = await asyncio.wait_for(observe_business_path(
                    read, resource, cluster_id, namespace, service, business_profiles), timeout=9)
            except Exception:
                # A failed supplemental probe must not erase a successful Service read.
                path = {"status": "unknown", "reason": "business_observation_unavailable", "service": service}
            if path is not None:
                observation["business_path"] = path
        return observation
    if name != "read_pods":
        raise ValueError("未知工具")
    if not selector:
        return {"selector": {}, "reason": "Service 未设置 Pod 选择器"}
    # These values originate in the API server but also cross the shell boundary.
    if not all(re.fullmatch(r"[A-Za-z0-9._/-]+", key) and re.fullmatch(r"[A-Za-z0-9._-]*", value)
               for key, value in selector.items()):
        raise ValueError("无效的 Service 选择器")
    labels = ",".join(f"{key}={value}" for key, value in sorted(selector.items()))
    pods = (await read(f"get pods -l {labels}"))["items"]
    if evidence is not None:
        evidence.capture(name, call_id, "Pod", pods)
    return {"selector": selector, "count": len(pods), "truncated": len(pods) > 30, "pods": [
        {"name": pod["metadata"]["name"], "phase": pod.get("status", {}).get("phase"),
         "scope_verified": (resource.get("metadata", {}).get("name") == service
                            and resource["metadata"].get("namespace") == namespace
                            and pod["metadata"].get("namespace") == namespace
                            and all((pod["metadata"].get("labels") or {}).get(key) == value
                                    for key, value in selector.items())),
         "ready": next((c.get("status") for c in pod.get("status", {}).get("conditions", [])
                        if c.get("type") == "Ready"), None)} for pod in pods[:30]]}


class WorkSwarmRuntime:
    def __init__(self, get_config, configured, read_json, cluster_reader=None, signal_reader=None):
        self.signal_reader = signal_reader
        self.get_config = get_config
        self.configured = configured
        self.read_json = read_json
        self.cluster_reader = cluster_reader
        self.sessions = {}
        self.tasks = set()

    def target_reader(self, cluster_id):
        if not cluster_id:
            return self.read_json
        if self.cluster_reader is None:
            raise HTTPException(422, "此运行时没有配置集群路由")
        return self.cluster_reader(cluster_id)

    async def services(self, namespace: str = Query("", pattern=r"^$|" + DNS_LABEL),
                       cluster_id: str = Query("", max_length=128)):
        read = self.target_reader(cluster_id)
        command = "get services" if namespace else "get services --all-namespaces"
        try:
            data = await read(command, namespace)
            items = data.get("items")
            if not isinstance(items, list):
                raise ValueError("missing ServiceList")
            targets = {(item["metadata"]["namespace"], item["metadata"]["name"]) for item in items}
        except Exception as exc:
            raise HTTPException(503, "无法读取服务列表，请检查集群连接和 Service 列表权限") from exc
        return {"services": [{"namespace": ns, "name": name} for ns, name in sorted(targets)
                             if not namespace or ns == namespace]}

    async def capabilities(self):
        llm = self.get_config().llm
        error = ""
        try:
            client = process_client(llm)
            reply = await client.query("protocol.capabilities", deadline_seconds=12)
            if not reply.get("data", {}).get("features", {}).get("host_tools"):
                error = "运行时缺少宿主工具协议"
        except ImportError:
            error = "WorkSwarm SDK 未安装"
        except Exception:
            error = "WorkSwarm 运行时不可用"
        if not error and not self.configured(llm):
            error = "模型未配置"
        return {"available": not error, "error": error, "model": llm.model,
                "runtime": "openJiuwen / WorkSwarm", "tools": list(TOOLS),
                "cluster_tools": [name for name in TOOLS if name in CLUSTER_TOOLS]}

    async def run(self, session, turn, client, question, read_json, finished, profiles=None):
        skills = HermesSkillRuntimeClient(timeout_s=30, source="workswarm")

        evidence = InvestigationEvidence(session["cluster_id"], session["namespace"]) if finished else None
        allowed = CLUSTER_TOOLS if session["cluster_id"] else TOOLS

        async def tool(event):
            payload = event["payload"]
            name = payload["name"]
            arguments = payload.get("arguments") or {}
            if name not in allowed or (name != "run_diagnostic_skill" and arguments):
                raise ValueError("无效的工具调用")
            record = {"tool": name, "call_id": payload["call_id"], "status": "reading"}
            turn["evidence"].append(record)
            try:
                if name == "list_diagnostic_skills":
                    catalog = await asyncio.to_thread(skills.list_skills, stage="diagnose", limit=30)
                    observation = {"count": catalog["matched_count"], "skills": catalog["skills"]}
                elif name == "run_diagnostic_skill":
                    skill_id = arguments["skill_id"]
                    if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}", skill_id):
                        raise ValueError("无效的 Skill ID")
                    record["skill_id"] = skill_id
                    observation = await asyncio.to_thread(
                        skills.run_skill, skill_id, question, namespace=session["namespace"],
                        stages=["detect", "diagnose"], context={"service": session["service"]},
                    )
                    if observation["status"] not in {"ok", "success", "completed"}:
                        record.update(status="error", observation=observation)
                        return observation
                else:
                    observation = await read_evidence(name, session["namespace"], session["service"], read_json,
                                                      evidence=evidence, call_id=record["call_id"],
                                                      cluster_id=session["cluster_id"], business_profiles=profiles)
                    if name == "read_pods" and session.get("signals"):
                        # Additional sources never replace the required Kubernetes reads.
                        try:
                            observation["signals"] = await asyncio.to_thread(
                                session["signals"], session["namespace"], session["service"], observation)
                        except Exception:
                            observation["signals"] = [{"state": "error", "source": "观测",
                                                       "summary": "补充观测不可用"}]
            except Exception as exc:
                message = str(exc) if isinstance(exc, EvidenceUnavailable) else "工具读取失败，证据不足"
                record.update(status="error", observation={"error": message})
                return record["observation"]
            record.update(status="ok", observation=observation)
            return observation

        async def retain_business_evidence():
            # An unavailable model can fail before invoking any tool. A host read
            # is never a model invocation and must not satisfy missing_tools.
            calls = [row for row in turn["evidence"] if row["tool"] == "read_service"]
            if calls:
                path = calls[-1].get("observation", {}).get("business_path")
                if path:
                    turn.update(business_path_observation=path, business_path_source="read_service")
                return
            cluster, ns, service = session["cluster_id"], session["namespace"], session["service"]
            if not any(p["service"] == service for p in probe_profiles(profiles, cluster, ns)):
                return
            try:
                observation = await asyncio.wait_for(read_evidence(
                    "read_service", ns, service, read_json, cluster_id=cluster, business_profiles=profiles), 12)
                path = observation.get("business_path")
            except Exception:
                path = {"status": "unknown", "reason": "business_observation_unavailable", "service": service}
            if path:
                turn.update(business_path_observation=path, business_path_source="host_probe")

        interrupted = False
        try:
            request = {
                "input": f"目标 {session['namespace']}/{session['service']}。用户问题：{question}",
                "mode": "agent.work.normal",
                "agent": {"name": "agenticsre-service-diagnosis", "tools": [name for name in TOOLS if name in allowed],
                          "instructions": "以中文回答。每轮使用只读工具核对目标 Service、EndpointSlice 和 Pod。"
                                          "先给出结论，再用简短列表引用具体对象和就绪状态，说明证据不足或列表截断。"
                                          "区分 Kubernetes 就绪与业务可用性。没有有效业务探测时，只能报告资源状态，业务可用性待核验。"
                                          "优先引用本轮 read_service 的 business_path，说明入口和对照的响应及断言结果。"
                                          "HTTP 200 但断言失败也是业务异常。unknown 不得归因，只有 service_target_port_mismatch"
                                          " 才报告端口契约偏差并列出实际和预期端口。"
                                          "read_pods 返回的 signals 是补充抽样，引用时说明来源和时间窗口。"
                                          "样本缺失不证明服务健康，不能仅凭关键词、耗时或 CPU 使用量推断根因。"},
                "skills": [], "mcp": [], "host_tools": [spec for spec in TOOL_DEFINITIONS if spec["name"] in allowed],
                "timeout_seconds": 180, "max_turns": 10,
            }
            if session["runtime_session"]:
                request["session_id"] = session["runtime_session"]
            result = await client.run(request, on_tool_call=tool, deadline_seconds=210)
            latest = {item["tool"]: item["status"] for item in turn["evidence"]}
            observed = {name for name in CLUSTER_TOOLS if latest.get(name) == "ok"}
            turn["missing_tools"] = sorted(CLUSTER_TOOLS - observed)
            if result.get("status") != "completed":
                code = (result.get("error") or {}).get("code", "RUNTIME_ERROR")
                turn["error"] = f"WorkSwarm 运行失败（{code}）"
            elif not observed:
                turn["error"] = "本轮未取得集群证据"
            elif not result.get("output"):
                turn["error"] = "WorkSwarm 未返回诊断结论"
            else:
                session["runtime_session"] = result["session_id"]
                turn["answer"] = result["output"]
                turn["partial"] = bool(turn["missing_tools"]) or "error" in latest.values()
        except asyncio.CancelledError:
            interrupted = True
            turn["error"] = "WorkSwarm 诊断中断"
            raise
        except Exception as exc:
            turn["error"] = f"WorkSwarm 调用失败（{type(exc).__name__}）"
        finally:
            try:
                if not interrupted and profiles:
                    await retain_business_evidence()
            except asyncio.CancelledError:
                turn["error"] = "WorkSwarm 诊断中断"
                raise
            finally:
                turn.setdefault("missing_tools", sorted(CLUSTER_TOOLS - {
                    row["tool"] for row in turn["evidence"] if row["status"] == "ok"}))
                session["status"] = "error" if turn.get("error") else ("partial" if turn.get("partial") else "completed")
                if finished is not None:
                    finished(session["status"], {**turn, "observations": evidence.rows,
                                                 "graph_incomplete": evidence.incomplete})

    async def start(self, body: Turn, finished=None):
        question = body.question.strip()
        if not question:
            raise HTTPException(422, "请输入诊断问题")
        config = self.get_config()
        llm = config.llm
        if not self.configured(llm):
            raise HTTPException(503, "模型未配置")
        try:
            client = process_client(llm)
        except (ImportError, OSError, RuntimeError):
            raise HTTPException(503, "WorkSwarm SDK 或运行时不可用")
        if len(self.tasks) >= 4:
            raise HTTPException(429, "运行中的诊断已达上限")
        sid = body.session_id
        if sid:
            session = self.sessions.get(sid)
            if not session:
                raise HTTPException(404, "会话已过期")
            target = (session["cluster_id"], session["namespace"], session["service"])
            if session["status"] == "running" or target != (body.cluster_id, body.namespace, body.service):
                raise HTTPException(409, "会话忙或诊断对象已改变")
            if len(session["turns"]) >= 20:
                raise HTTPException(409, "此会话已满，请新建会话")
        else:
            read_json = self.target_reader(body.cluster_id)
            signals = self.signal_reader(body.cluster_id) if self.signal_reader else None
            if len(self.sessions) >= 100:
                oldest = next(key for key, item in self.sessions.items() if item["status"] != "running")
                del self.sessions[oldest]
            sid = uuid.uuid4().hex
            session = self.sessions[sid] = {"cluster_id": body.cluster_id, "namespace": body.namespace, "service": body.service,
                                           "turns": [], "runtime_session": None, "read_json": read_json, "signals": signals}
        turn = {"question": question, "evidence": [], "started": time.time()}
        session["turns"].append(turn)
        session["status"] = "running"
        detection = getattr(config, "detection", None)
        profiles = (getattr(detection, "business_http_probes", None)
                    if getattr(detection, "sources_enabled", {}).get("business_http") else None)
        task = asyncio.create_task(self.run(session, turn, client, question, session["read_json"], finished, profiles))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return {"session_id": sid}

    async def get_session(self, sid: str):
        if sid not in self.sessions:
            raise HTTPException(404, "会话已过期")
        return {key: value for key, value in self.sessions[sid].items() if key not in {"runtime_session", "read_json", "signals"}}


def build_router(get_config, configured, read_json, *, runtime=None):
    runtime = runtime or WorkSwarmRuntime(get_config, configured, read_json)
    router = APIRouter(prefix="/api/workswarm")
    router.add_api_route("/services", runtime.services, methods=["GET"])
    router.add_api_route("/capabilities", runtime.capabilities, methods=["GET"])
    router.add_api_route("/sessions/{sid}", runtime.get_session, methods=["GET"])

    @router.post("/turn", status_code=202)
    async def start(body: Turn):
        return await runtime.start(body)

    return router

"""Model-based initial hypothesis generation shared by both RCA runtimes."""

GENERATION_PROMPT = """你是 Kubernetes 集群根因分析专家，需要输出中文诊断内容。

请根据当前故障信号和历史上下文，生成 3-5 个按置信度排序的根因假设。

Incident Signal:
{incident_signal}

{historical_context}

每个假设需要包含：
1. 中文根因描述，要求具体、可执行
2. 初始置信度 (0.0-1.0)
3. 可能受影响的服务或组件
4. 故障类型分类，fault_type 可以保留英文枚举值
5. 调查计划，命令可以保留 kubectl/PromQL 原文，但说明应为中文

根因粒度约束：
- 只能描述当前信号或历史证据能够支持的故障机制和对象
- 不得猜测未观测到的配置参数、参数取值、内部实现细节或人为操作
- 如果证据只能支持“KV Cache 压力导致排队”，不得进一步猜测具体由哪个 vLLM 参数配置错误造成
- 假设应代表可区分的机制；调查计划写出支持和反驳条件，优先选择能区分前两名的只读证据
- 历史规则仅用于产生候选，不是当前事故的观测证据；初始置信度是排序建议，不是正确率

只返回 JSON：
{{
    "hypotheses": [
        {{
            "id": "H1",
            "description": "具体的中文根因解释",
            "confidence": 0.7,
            "service": "affected_service",
            "fault_type": "cpu_throttling|memory_leak|network_partition|config_error|dependency_failure|...",
            "investigation_plan": ["kubectl get pods -n ...", "check prometheus metric ..."],
            "supports_if": "何种当前观测支持此机制",
            "refutes_if": "何种当前观测会反驳此机制"
        }}
    ]
}}"""


def propose_hypotheses(model, incident_signal, historical_context):
    result = model.json_chat([
        {"role": "system", "content": "你是资深 SRE 根因分析专家。除 fault_type、命令和资源名外，诊断内容必须使用中文。"},
        {"role": "user", "content": GENERATION_PROMPT.format(
            incident_signal=incident_signal[:3000],
            historical_context=historical_context if historical_context else "No historical context available.",
        )}
    ], max_tokens=2048, thinking=False)

    if not isinstance(result, dict) or not isinstance(result.get("hypotheses"), list) or not result.get("hypotheses"):
        result = model.json_chat([
            {
                "role": "system",
                "content": "根据运行期观测生成最多3个中文根因假设。不得猜测未观测配置，只返回包含 hypotheses 数组的 JSON。",
            },
            {
                "role": "user",
                "content": (
                    f"事件与观测：{incident_signal[:3000]}\n"
                    "输出格式：{\"hypotheses\":[{\"id\":\"H1\",\"description\":\"证据支持的故障机制\","
                    "\"confidence\":0.8,\"service\":\"目标对象\",\"fault_type\":\"类型\","
                    "\"investigation_plan\":[\"最小只读验证\"]}]}"
                ),
            },
        ], max_tokens=2048, thinking=False)

    return result if isinstance(result, dict) else {}

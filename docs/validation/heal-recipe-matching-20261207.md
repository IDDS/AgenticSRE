# 自愈知识库匹配与只读策略验收

2026-12-07 在远端 QA 通过 Dashboard 建议接口核验了实际加载的 34 条策略、95 个动作模板。策略库版本为 `2026-08-06`，内容修订指纹为 `715549ef7e87368567353a3a98c17930b3081c54a0bc4446fd743bb3d9033a20`。

| 请求方式 | 修改前 | 修改后 |
|---|---|---|
| 显式指定故障类型，提供 QA 目标 | 34/34 可生成建议 | 34/34 可生成建议 |
| 逐条将库中声明的信号作为唯一故障描述 | 66 条命中原策略、18 条命中其他策略、31 条没有匹配到有效条目 | 93 条唯一命中；22 条共享声明返回 `UnknownFault` |
| 原始条目缺少逐项覆盖记录 | 34 条均显示 `tested` | 34 条均显示“缺少逐条验证记录” |

115 是声明次数，其中 11 个跨策略共享的信号各计两次。共享指标如 `container_cpu` 需要更具体的上下文或明确诊断。上述样本衡量策略声明与实际检索的一致性。真实告警的准确率仍需用独立标注的事故样本评估。

- `CUDA out of memory` 命中 GPU 资源压力；`no endpoints` 命中服务不可用。单凭无端点或就绪副本为零，不生成将期望副本从零恢复的建议。
- `TargetDown` 明确作为故障类型时，只读检查仍可使用。提供 Pod 和 Deployment 后也不会生成滚动重启。只读策略的自定义执行和回滚命令均经过检查。
- 知识卡片分别展示结构校验、动作类型和条目验证状态。编辑或检索成功不会生成真实业务恢复凭据。
- 34 条实际加载的策略均经远端 API 预演。浏览器在 320、390、768、1024、1440 像素宽度检查了 22 个页面及知识卡片标签。此次验收没有逐条向业务工作负载注入故障。

复现时先读取 `GET /api/heal/recipes`，再对每条策略的每个 `signals` 值调用 `POST /api/heal/suggest`，仅传 `message` 和测试命名空间。单独提供 `fault_type` 可核对已知分类的建议路径。专项覆盖位于 `tests/test_knowledge_editing.py`、`tests/e2e/test_self_healing_flow.py` 和 `tests/e2e/test_skill_runtime.py`。

发布后已在 QA Skill Runtime 的桥接接口复测。`container_cpu` 的检测结果为 `skipped`，处置结果为 `blocked`；`CUDA out of memory` 匹配 `LLMGPUResourcePressure` 并生成候选建议。Dashboard 发布后的逐条审计与候选服务一致。[QA 审计明细](evidence/heal-recipes-20261207/qa-audit.json) · [知识卡片截图](evidence/heal-recipes-20261207/targetdown-card.png)

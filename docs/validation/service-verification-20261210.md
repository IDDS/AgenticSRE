# Service 异常检测与现场核验复测

在远程 QA 集群创建七个临时命名空间。各轮随机命名 Service、Deployment、容器和标签，先测健康窗口，再注入单一故障。每个窗口至少三次连续业务探测满足预期，另一路查询保持正常。采集完成后七个命名空间均已清理。[七轮原始记录](evidence/service-verification-20261210.json)

启用按命名空间发现 Service 的端点检测后，故障窗口检出 **6/7**，健康窗口误报 **0/7**，样本准确率 **13/14（92.9%）**。上一批同类盲测为 4/7 检出、0/7 误报。变化来自新增的端点检测，对照采样每类只有一轮。[上一批验证](live-accuracy-20261210.md)

| 实际故障 | 当前告警 | Service 现场核验 | 运行 ID |
|---|---|---|---|
| Deployment 副本归零 | 检出 | 零可用端点，唯一匹配 Deployment 的期望副本为 0 | `rca-edef3f9b` |
| 镜像拉取失败 | 检出 | 零可用端点，同一 Pod 的容器报告镜像拉取失败 | `rca-49c5a6d7` |
| 容器反复退出 | 检出 | 零可用端点，同一 Pod 的容器处于重启退避 | `rca-8a195d95` |
| 就绪探针持续失败 | 检出 | 零可用端点，Pod 的 Ready=False 与近期 kubelet 就绪探针事件相互印证 | `rca-1a40d3d7` |
| Service 选择器失配 | 检出 | 零可用端点，没有现存 Pod 或 Deployment 模板匹配当前选择器 | `rca-c2334425` |
| Service 目标端口错误 | 漏报 | 端点仍 Ready，阶段明确标为未完成 | `rca-a5e961ef` |
| 缺少 ConfigMap 引用 | 检出 | 零可用端点，容器等待消息报告随机命名的配置引用缺失 | `rca-4f168cd7` |

七次 RCA 的模型端使用同机隔离的 HTTP 402 测试替身，集群资源、业务流量、探测和 Kubernetes 证据均为实测。共享 QA 的真实模型连接也另行返回 HTTP 402。七轮完整 RCA 均待复核，自动处置门均关闭。现场核验只报告观测到的直接机制。选择器场景没有推断原始目标或改动来源。目标端口场景仍需能区分 Service 转发和后端应用监听的业务路径证据。

按运行 ID `rca-8a195d95` 在浏览器打开真实记录，检查「根因待复核」标签、「Service 现场核验」阶段，以及可展开的 Service 和 EndpointSlice 版本凭据。相关回归通过 126 项测试与 7 项子测试。[CrashLoop 现场核验截图](evidence/service-verification-20261210.png)

QA 启用了 `detection.sources_enabled.service_endpoints` 和 `detection.discover_service_endpoints`。命名空间扫描沿用 Service UID 和 EndpointSlice 控制者绑定，遇到不完整清单或对象身份不一致时不生成对应端点告警。跨命名空间的扫描继续使用显式登记的 Service UID。

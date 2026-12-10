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

## 单动作真实故障补验

12 月 7 日随后在两个独立临时命名空间复测了 `ServiceUnavailable` 的“恢复 Deployment 至 1 个副本”动作。每次先验证单副本 QA 车站入口正常，再缩至零并观测故障。只读 Skill 根据实际 Endpoints 读数诊断。知识库在取得目标 Deployment 的期望副本数后给出缩放建议，预演及未批准请求均保持零副本。测试通过隔离 Dashboard 的审批入口执行所选库内动作，原 Deployment UID 保持一致。

两轮首次业务探针都返回 502，执行记录保留失败。稍后的独立车站查询连续三次返回 200、业务状态为数值 1、首条车站名称非空，同入口的路由对照持续正常。第二轮还覆盖仅建议策略拒绝回滚、批准回滚至零、重复回滚不再次写入和最后恢复单副本。两轮均确认临时命名空间已清理。

自愈中心只为与实测策略内容及动作模板指纹同时匹配的动作展示凭据。四个动作中仅此动作获得这项 QA 记录；这次观察针对已知单副本基线，未检验其他容量目标或无人值守执行。[逐阶段采样和审批回执](../../web_app/static/recipe-validation/station-scale-dec07.json)

在已配置车站演练依赖的远端 QA 主机使用已构建的 Dashboard 镜像复测，输出文件应为新路径。运行时使用本机 19542 端口的 QA Skill Runtime。

```sh
python3 deploy/remote/qa-station/gateway/accept.py \
  --recipe-image agenticsre-qa:gateway-recheck-dec07 --output recipe-run.json
```

[自愈中心动作卡片截图](evidence/heal-recipes-20261207/station-scale-card.png)

## 运行记录中的延迟复验

在随后一次独立的 QA 演练中，车站服务从零副本恢复时首次业务探测仍返回 502。自愈中心先保存这次观察，等待 8 秒，再按原业务验收条件检查一次。审批恢复、回滚至零、再次审批恢复共生成两条正向运行记录。每条都保留了首次 502、复验的三次 200 和最终状态 `succeeded`。每次成功采样还检查了业务状态为数值 1、首条车站名称非空。测试从详情接口重新读取并比对了两条记录，随后确认演练命名空间已删除。[两条运行的实测回执](evidence/heal-recipes-20261207/gateway-recheck.json)

这项自动复验用于动作已执行成功、业务探针返回 502、503 或 504 的情况，每次执行最多自动复验一次。若网关仍报上述错误，可在「自愈中心 → 运行记录」手动复验。已发生真实回滚的运行会关闭复验入口。延迟观察用于更新运行状态，不计入动作成功经验。

## 有期望副本、无就绪端点时的滚动重启

另两轮独立 QA 演练保持期望副本为 1，在正在服务的 Pod 内触发就绪探针失败。为检验知识库动作的效果，演练工作负载关闭了存活探针的自动重启。车站查询出现网关错误时，同入口的路由查询仍然正常。Skill 使用目标 Endpoints 的结构化地址和 Deployment 的就绪读数进行诊断。Dashboard 的建议包含滚动重启，未出现从零扩容的建议。

两轮均通过正常预演和审批入口。新就绪 Pod 的 UID 与故障 Pod 不同，每轮车站查询连续三次返回 200，业务状态为数值 1，首条车站名称非空。仅建议模式拦截了真实回滚，批准回滚后 Deployment 的完整 spec 恢复至演练前状态，重复提交回滚没有增加 generation。回滚后又验证了车站和路由查询。Pod 内的临时故障会随替换消失。此项证据适用于该故障机制，其他原因造成的端点不可用仍需单独诊断。[逐次回执与业务采样](../../web_app/static/recipe-validation/station-restart-dec07.json)

可在同一远端 QA 环境运行以下命令复现。自愈中心在「服务不可用」的两个对应动作下分别提供零副本和有副本场景的实测摘要。

```sh
python3 deploy/remote/qa-station/gateway/accept.py \
  --restart-image agenticsre-qa:recipe-restart-dec07 --output restart-run.json
```

同轮也复测了原有零副本场景。两次审批恢复中，一次首次检查就连续三次返回 200，另一次首次返回 502，自动复验连续三次返回 200。两条运行都成功，首次已恢复的记录没有产生额外复验。[零副本复验时序回执](evidence/heal-recipes-20261207/scale-verification-timing.json)

[展开两个已实测动作的知识卡截图](evidence/heal-recipes-20261207/station-actions-card.png)

## 故障和恢复后的只读取证

在两个独立的临时 QA 命名空间，分别从知识库选择「检查 Service Endpoints」和「检查 Deployment 状态」，通过 Dashboard 执行接口实际查询。每轮在两个时间点各运行两个动作，共产生八条独立的查询记录。

| 观测点 | 就绪端点数 | Deployment READY | 车站 HTTP |
| --- | ---: | --- | ---: |
| 注入零副本故障后 | 0 | 0/0 | 502 |
| 批准扩至一个副本后 | 1 | 1/1 | 200 |

查询前后还核对了 Deployment 的 UID、generation 和完整 spec。端点表格与同一 Service 的结构化 Endpoints 地址、端口相符。恢复后的 HTTP 采样检查了业务状态和车站名称，两轮均确认临时命名空间已清理。这两项实测衡量查询与现场状态是否一致，恢复动作由单独的扩容运行承担。[端点查询记录](../../web_app/static/recipe-validation/station-endpoints-dec07.json) · [Deployment 查询记录](../../web_app/static/recipe-validation/station-deployment-dec07.json)

自愈中心支持按「只读检查」筛选。只执行查询时，系统记录命令结果，跳过处置后的业务复验。历史查询保留原始验证结果供审计，按当前口径展示和统计。包含实际变更的混合计划仍按恢复流程验证。

[包含四项实测动作的知识卡截图](evidence/heal-recipes-20261207/station-all-actions.png)

## PodCrashLoop 的日志取证和发布回滚

在两个独立的 QA 命名空间，先确认单副本车站服务正常，再发布一个会输出测试错误标记、以退出码 42 结束的容器版本。测试 Deployment 使用 Recreate 策略，便于单独观察故障版本对业务的影响。两轮中 kubelet 均报告 CrashLoopBackOff，上一次容器的退出码为 42；车站入口出现网关错误，同入口的路由对照保持正常。

`k8s.pod_crashloop` Skill 根据实际 Pod 状态参与诊断。通过 Dashboard 的知识库动作执行 `kubectl logs --previous` 后取得了故障容器的错误标记，记录状态为「查询完成」，车站请求仍然失败。人工选择并审批发布回滚后，原 Deployment UID 和单副本配置得到保留，Pod 模板与演练前通过业务验证的版本哈希相同。每轮的三个业务探测样本均返回 200，且业务状态为数值 1、首个车站名称非空。两个命名空间均已清理。[上一次容器日志实测](../../web_app/static/recipe-validation/crashloop-previous-log-dec07.json) · [发布回滚及业务校验](../../web_app/static/recipe-validation/crashloop-rollout-undo-dec07.json)

PodCrashLoop 方案默认勾选只读检查。删除 Pod、滚动重启和回滚属于不同的处置选择；回滚前需确认上一发布版本曾正常服务。本次实测针对坏版本引发的崩溃，未覆盖外部依赖故障、数据迁移兼容性或无人审批的回滚。

在已配置车站演练环境的 QA 主机可复测，输出文件应使用新路径。

```sh
python3 deploy/remote/qa-station/gateway/accept.py \
  --crashloop-image agenticsre-qa:crashloop-dec07 --output crashloop-run.json
```

[PodCrashLoop 知识卡及逐动作实测摘要](evidence/heal-recipes-20261207/crashloop-actions.png)

### 镜像拉取失败后的诊断与发布回滚

两次演练各自创建单副本车站目录和独立路由对照，先确认原版本能够返回车站名称，再将目录镜像改为仅指向节点回环地址的不可用引用。两个 Pod 均出现 `ErrImagePull`。车站请求返回 502，同一入口的路由查询继续通过。演练按 Deployment、ReplicaSet 和 Pod 的 UID 核对归属，使用 Agent 的只读 kubectl 执行器运行 `k8s.image_pull_error` 的检测和诊断阶段。

自愈方案默认勾选只读检查。两轮均从 Pod 事件读到目标镜像的连接拒绝错误，Deployment 上配置的镜像引用与出错容器一致。执行这两个动作后仍返回 502，执行记录均为「查询完成」。显式选择回滚动作后，未审批的请求被拒绝。经审批回滚后，原 Deployment 的 UID 和 Pod 模板哈希均与健康基线相同；每轮连续三次查询返回 HTTP 200、业务状态数值 1，首条车站名称非空。临时命名空间均已删除。[Pod 拉取事件](../../web_app/static/recipe-validation/image-pull-events-dec07.json) · [Deployment 镜像引用](../../web_app/static/recipe-validation/image-deployment-image-dec07.json) · [回滚与业务响应](../../web_app/static/recipe-validation/image-rollout-undo-dec07.json)

这组记录覆盖该配方四个动作中的三个。剩余的滚动重启没有本场景的实测记录。镜像仓库拒绝认证、标签不存在以及上一版本本身不可拉取，均需单独验证。

在已配置车站演练环境的 QA 主机执行下列命令，输出路径须为新文件。

```sh
python3 deploy/remote/qa-station/gateway/accept.py \
  --image-pull-image agenticsre-qa:imagepull-dec07 --output image-pull-run.json
```

[镜像拉取失败知识卡及逐动作实测摘要](evidence/heal-recipes-20261207/image-pull-actions.png)

### 12 月 10 日补测镜像重新拉取

两轮均在临时命名空间注入相同故障。标签尚未发布时，节点请求 manifest 收到 404；审批重启替换了 Pod，车站查询仍然失败，自愈记录为失败。发布同一标签后再次审批重启，新 Pod 产生成功拉取事件，运行镜像摘要匹配仓库 manifest，每轮三次车站查询均返回 200 并通过业务字段校验。两个命名空间均已清理。当前该配方四项动作都有场景级记录。[实测记录](../../web_app/static/recipe-validation/image-repull-dec10.json) · [知识卡截图](evidence/heal-recipes-20261207/image-repull-dec10.png)

复测需要 QA 主机上的已缓存镜像 `nginx:stable-alpine` 和节点上的 `nginx:1.27-alpine`。在 QA 主机运行 `python3 deploy/remote/qa-station/gateway/accept.py --repull-image agenticsre-qa:repull-dec07 --output repull-run.json`。输出路径须为空。

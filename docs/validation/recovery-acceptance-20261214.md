# AgenticSRE 故障检测与审批恢复验收

2026 年 12 月 14 日在隔离的 Kubernetes QA 命名空间执行。可用于受控试用，生产验收仍需补测模型根因判断和无人值守自愈。验收对象为 GitHub `3067bc8` 和 GitCode `4ab59c1` 对应的应用版本。

- Dashboard 运行镜像 ID 为 `sha256:21035a1e562ce0ad83162ba5f2abfb6495d7a76ce3afcafdba327a1adf5bc086`。
- 恢复知识库指纹为 `715549ef7e87368567353a3a98c17930b3081c54a0bc4446fd743bb3d9033a20`。
- 本轮 14 个临时命名空间包括 4 个检测用例和 2 轮各 5 个恢复用例。已核实全部释放。下表的恢复结果仅统计固定镜像 ID 的第二轮。

## 检测和诊断

| 注入条件 | 独立观测 | 实际命中的目标信号 |
|---|---|---|
| CPU 配额 320m 下持续负载 | 采样期间 cgroup 33 个周期中 33 个限流，Prometheus 另一次采样约 89.9% | ContainerCPUThrottle，首次命中出现在轮询开始后 40.51 秒，业务请求仍通过 |
| 容器内存限额 64 MiB 下内存耗尽 | kubelet 记录 OOMKilled，退出码 137 | Pod 健康、端点、业务探测 |
| Service 选择器与 Pod 不匹配 | 入口请求失败，独立后端探测通过 | 无就绪端点、业务探测 |
| 容器引用缺失的 ConfigMap | 容器处于 CreateContainerConfigError | Pod 健康、端点、业务探测 |

4 个故障窗口均出现对应异常信号，4 个正常基线窗口均未出现目标告警。每个场景只测了一个独立样本。CPU 的 cgroup 和 Prometheus 时间窗口不同，40.51 秒包含查询和轮询间隔。选择器场景仅计入端点异常检测。以上结果不能用于推算生产准确率。

模型供应商拒绝请求，返回 HTTP 402。每个场景调用了多智能体、Agent + Skill、WorkSwarm 三条链路。12 条记录均待复核且自动执行关闭。多智能体的 4 条流程记录虽然状态为 completed，仍缺少有效模型裁决。Agent + Skill 与 WorkSwarm 各有 4 条失败记录，WorkSwarm 的业务观测来自平台独立探测。未将这些记录计入模型诊断成功数。

## 审批后执行和回滚

测试使用真实临时工作负载，运行独立 Skill 和知识库动作，经测试客户端调用应用审批接口。测试驱动程序提供目标和已知故障上下文，模拟审批。没有对共享业务执行变更。每项均先验证正常基线，观察故障，再验证入口连续三次 HTTP 200 且响应内容有效。对照路由全程正常。

| 场景 | 观察与验证 |
|---|---|
| 副本数降为零 | 恢复到 1 个副本，回滚至零后再次恢复。两次执行均先观测到 502，随后各复核到连续三次 200 |
| 单 Pod 就绪失败 | 替换 Pod 后恢复，回滚还原原始规格。此项与缩容项均验证未审批返回 400、策略禁止回滚时返回 409、重复回滚不再修改对象 |
| 崩溃循环 | kubelet 报告 CrashLoopBackOff，诊断查询后故障仍在，回退发布后模板摘要与基线一致 |
| 镜像拉取失败 | 诊断查询未被计为恢复。回退错误发布后模板摘要与基线一致 |
| 同一镜像标签重新拉取 | 仓库返回 404 时重启动作成功，恢复仍标为失败。发布镜像后核实拉取事件、镜像摘要和业务响应 |

## 复核和复现

验收包中的 `suite.json` 包含五份回执的 SHA256 及执行编号，`acceptance-signals.json` 保存四组独立检测结果，`business-path.json` 保存此前端口偏差及 HTTP 200 内容错误的实测记录。数据包不含模型凭据。复核程序检查记录内部一致性，不能单凭回执证明其来源。可将复算结果与交付的汇总逐字节对照。

在远程 QA 主机的验收包目录中，使用 Dashboard 运行时的镜像 ID 只读复核。运行负向测试时只会改动临时副本。

```sh
candidate=$(docker inspect -f '{{.Image}}' sre-native7-dashboard)
python3 gateway/verify_recovery.py pinned --image-id "$candidate" > recomputed.json
cmp suite.json recomputed.json
python3 gateway/check_verifier.py pinned --image-id "$candidate"
```

如需重新注入，须在获准的远程 QA 环境使用仓库的 `deploy/remote/qa-station/gateway` 目录。要求已配置对应 Kubernetes 上下文、Docker 和节点上的测试镜像。以下命令会创建隔离命名空间并执行真实写操作。使用新目录保留旧回执。

```sh
set -eu
candidate=$(docker inspect -f '{{.Image}}' sre-native7-dashboard)
out=$(mktemp -d)
for mode in recipe restart crashloop image-pull repull
do
    python3 accept.py --"$mode"-image "$candidate" --output "$out/$mode.json"
done
python3 verify_recovery.py "$out" --image-id "$candidate"
python3 check_verifier.py "$out" --image-id "$candidate"
```

后续验收需在供应商服务恢复后重新注入并独立评价故障对象、根因、误报、耗时和自动化决策。还需增加延迟、丢包和依赖故障等样本。

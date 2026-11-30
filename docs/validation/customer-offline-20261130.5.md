# AgenticSRE 20261130.5 交付验收

本版修复配置中心多管理员并发保存时的覆盖问题。管理页面只提交改动字段和读取时的 `base_revision`。后端在同一文件锁内校验版本，过期写入返回 HTTP 409。页面重新读取配置后，独立字段可以合并一次；同一字段发生冲突时，当前输入保留，并显示需要核对的字段。旧版无版本号的 API 请求保留原有更新语义，自动化客户端可在 PUT 时携带 GET 返回的版本号。

| 在 snail 验证的场景 | 结果 |
| --- | --- |
| 两个 Chromium 会话同时打开配置中心 | 一人切换模型来源并启用审批，另一人修改模型名称，三项改动均保留。同字段冲突时整次提交被拒绝，自愈审批保持生效。 |
| 页面加载失败、慢响应和保存失败 | 1280 和 390 像素浏览器通过，读取失败时不能保存，保存失败保留输入。 |
| 同一版本同时写入、嵌套检测阈值和配置文件损坏 | 同时写入一个成功、一个返回 409；修改一个阈值保留相邻值；损坏的 JSON 返回 503 并保留原文件。 |
| 隔离 Kubernetes 自愈演练 | 审批后恢复测试 Deployment。业务探测暂不可用时保持待验证。重启 Dashboard 后只读复核，Deployment generation 保持不变。三次业务 HTTP 采样后确认恢复；重复回滚返回同一回执。 |
| 全量回归 | 2,932 项 Python 测试和 7 项 JavaScript 测试通过。Python 输出 40 条警告。 |
| 断网首装 | Linux amd64，安装包校验、双服务健康、备份恢复、重启及数据检查通过。 |
| 从 20261130.3 断网升级 | 旧版模型来源、自愈审批和持久化标记保留。Dashboard 与 Skill Runtime 均健康，数据检查通过。 |

## 交付物

`agenticsre-offline-20261130.5-linux-amd64.run` 对应应用源码提交 `931eb26`（GitCode），SHA-256 为 `66c0dd2c99ede0628307c418b8c254fd2ab630ae934a4ecd49666635a039da25`。安装包及同名 `.sha256` 文件在交付目录中。核验后可执行安装器。

```bash
sha256sum -c agenticsre-offline-20261130.5-linux-amd64.run.sha256
sudo ./agenticsre-offline-20261130.5-linux-amd64.run
sudo agenticsrectl --status
sudo agenticsrectl --data-check
```

本次已有平台模型接入点的真实 Responses 请求返回 HTTP 402。额度恢复后仍需以真实 Codex 计划再完成一次 RCA。openJiuwen 原生执行覆盖有界 RCA 规划，其他 Agent 的执行底座与上一版本一致。本轮部署范围为远端验收环境。

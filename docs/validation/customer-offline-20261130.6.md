# AgenticSRE 20261130.6 交付验收

Codex 规划失败时，RCA 调查进度、最终结果与历史回放显示本轮实际使用的模型来源及备用计划原因。后端从 Codex CLI 的终态事件识别 HTTP 状态，只在规划回执中保存固定错误码。较早的调查继续展示原记录中的原因。

| 验收项 | 远端结果 |
| --- | --- |
| 真实平台模型 | Responses 接口返回 HTTP 402。调查 `rca-fae6d79f` 使用备用计划，最终结果和刷新后的历史回放均提示检查余额或计费状态。真实模型成功生成计划仍待服务方恢复后复验。 |
| 协议与兼容 | 断网容器内，真实 Codex CLI 对模拟服务的 401、402、403、429、503 响应均返回预期分类。成功用例覆盖平台和专用模型来源。Python 和 openJiuwen 规划器分别在隔离镜像中使用固定模型响应完成规划。打包时通过 WorkSwarm SDK 与宿主工具协议检查。 |
| 浏览器回放 | 320、390 和 1440 像素视口下复查真实回执，费用提示的文字均位于可见区域内，页面无横向溢出。 |
| 回归 | 最终远端全量 pytest 2,940 项通过，40 条警告。8 项 JavaScript 测试通过。 |
| 断网安装 | Linux amd64 首装、备份恢复、重启及双服务健康检查通过。由 20261130.5 升级后，模型来源、自愈审批和持久化标记保留，数据检查通过。 |

交付包为 `agenticsre-offline-20261130.6-linux-amd64.run`，对应 GitCode 应用提交 `6184498`。SHA-256 为 `66b73a512447902d4b1cd49b43b16973819c32bf880d41bb79b9402e467afce7`。同名 `.sha256` 文件用于收件校验。本轮部署范围为远端验收环境。

```bash
sha256sum -c agenticsre-offline-20261130.6-linux-amd64.run.sha256
sudo ./agenticsre-offline-20261130.6-linux-amd64.run
sudo agenticsrectl --status
sudo agenticsrectl --data-check
```

# AgenticSRE 20261201.1 交付验收

本版把多智能体 RCA 中需要模型参与的初始假设生成接入 openJiuwen BaseAgent 和 Runner。假设生成和规划分别记录执行路径，前端实时调查和历史回放展示各自的回执。模型沿用宿主客户端及调查预算。规则命中时记录为本地规则，候选重排继续由宿主执行。

## 远端部署与真实调查

2026 年 12 月 1 日在原验收机 `snail` 部署了独立的 Dashboard（回环端口 19541）和 Skill Runtime（回环端口 19542），两个服务均通过健康检查。验收实例已关闭自动修复。远程访问 Dashboard 可使用 SSH 转发。

```bash
ssh -N -L 19541:127.0.0.1:19541 snail
```

转发生效后在浏览器打开 `http://127.0.0.1:19541`。

| 验证场景 | 结果 |
| --- | --- |
| 平台模型与 openJiuwen | `rca-fac3a4ad` 由原生 Agent 生成 4 个初始候选，并完成首轮调查规划。候选作为待核实假设保存。 |
| 平台模型与 Codex | `rca-693cea3a` 由 Python 生成初始假设，真实 Codex CLI 使用平台模型成功生成调查计划，RCA 完成。 |
| 浏览器与兼容性 | 在有 SDK 的隔离镜像中，用固定模型响应从浏览器运行 openJiuwen、Python、Codex 和自动模式，四种模式的初始假设回执均与实际路径一致。专项用例覆盖 SDK 路径缺失、显式选择失败、本地规则命中和模型无有效候选。 |
| 回归 | 远端全量 pytest 2,944 项通过，另有 58 项子测试通过、40 条警告。9 项 JavaScript 测试通过。 |
| 重启持久化 | 重启验收 Dashboard 后，两条真实调查的初始假设和首轮规划回执均可从历史打开。390 和 1280 像素宽度下均验证通过。 |
| 离线交付 | 断网 Linux amd64 首装、备份恢复和重启通过。从 20261130.6 断网升级后，模型来源、自愈审批设置及持久化标记保留，Dashboard 与 Skill Runtime 健康，数据检查通过。 |

## 交付文件

安装包为 `agenticsre-offline-20261201.1-linux-amd64.run`，对应 GitCode 应用提交 `ad91f56`。远端与收件端均核对 SHA-256 为 `40d4abbc88baf6912cd2d35bd97d3d035c8edfc691d2af15f96b5705fc001be7`。

```bash
sha256sum -c agenticsre-offline-20261201.1-linux-amd64.run.sha256
sudo ./agenticsre-offline-20261201.1-linux-amd64.run
sudo agenticsrectl --status
sudo agenticsrectl --data-check
```

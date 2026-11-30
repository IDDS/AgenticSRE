# AgenticSRE 20261130.1 · WorkSwarm 调查图谱

从「高级工具 → 独立根因分析」选择 WorkSwarm，填写命名空间、Service 名称和问题。需要核验服务与后端的结构关系时，填写实际配置的集群 ID。运行结束后，点击「打开本次调查图谱」，选择对象或「查看依据」。从图谱返回或从历史打开，均指向原来的 RCA 记录。

## 数据来源与覆盖范围

WorkSwarm 使用本次 Kubernetes GET 响应保存观测，包括资源 UID、资源版本、读取时间和宿主工具调用 ID。模型回答单独展示。图谱打开、刷新和导出均读取留存的快照。端点和 Pod 列表按上限抽样，页内保留工具总数与截断提示。默认路由缺少集群身份时可查看资源观测，部分依赖集群身份的关系会缺失。旧记录继续提供原有工具明细。

## 远程验收

| 项目 | 结果 |
| --- | --- |
| WorkSwarm、Service 拓扑和 Semantica 专项 | 65 项通过 |
| 完整 pytest | 2,915 项通过，40 条警告 |
| JavaScript | 5 项通过 |
| 具名集群浏览器实测 | frontend 的 1 个端点、1 个 Pod 与 kubectl 一致；同一次 RCA 的图谱产生 5 个对象、7 条边，包含服务选择 Pod、端点指向 Pod |
| 默认路由与缺失目标 | 默认路由产生 5 个对象、3 条边；缺失目标显示证据不全 |
| 持久化 | 独立查询核对 Service、EndpointSlice、Pod 的 UID；重启验收实例后调查版本及观测 ID 保持一致 |
| 旧版兼容 | 使用 20261126.6 的真实结果检查历史展示，工具明细仍可展开 |

浏览器复验命令（远程机器的 kubectl 应连接与 Dashboard 配置相同的集群）：

```bash
python tests/browser_workswarm_rca.py <Dashboard地址> <命名空间> <带选择器的Service> --cluster-id <集群配置ID>
```

## Linux amd64 离线安装

安装器和同名 .sha256 文件应放在同一目录。已有安装的主机先运行 `agenticsrectl --backup` 并指定备份文件路径，保留上一版安装器。

```bash
sha256sum -c agenticsre-offline-20261130.1-linux-amd64.run.sha256
chmod +x agenticsre-offline-20261130.1-linux-amd64.run
sudo ./agenticsre-offline-20261130.1-linux-amd64.run
sudo agenticsrectl --status
sudo agenticsrectl --data-check
```

断网容器靶机已验证首装、备份恢复、重启和双服务健康；另一靶机从 20261126.6 升级，持久化标记匹配，数据检查通过。实际诊断需有可用的模型与集群读取权限。客户生产环境升级另行安排。

安装器 SHA-256 为 `f4732853525ae75858f5fd639ee5e0fb111186cd87e1d56282337086d41af536`。代码对应 GitHub `9321254`、GitCode `4a6c767`，打包清单使用 GitCode 提交号。

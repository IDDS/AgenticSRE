"""Curated read-only investigation guides, indexed separately from learned rules."""
import re


GUIDES = (
    {
        'id': 'service-endpoints', 'title': 'Service 无就绪端点', 'group': '服务与请求',
        'terms': ('service', 'endpoint', 'endpoints', 'endpointslice', 'endpointslices', '端点', '无就绪', '服务不可用', '503'),
        'applies': '服务请求失败，或关联的 Deployment 已缩容到零、没有就绪副本。',
        'steps': (
            '在本次调查中核对集群、命名空间和 Service UID，展开 Service 与工作负载的选择器关系。',
            '打开端点复核记录，核对 EndpointSlice 的所有者 UID、就绪端点数和采集时间。缺少读取结果时保留“未知”。',
            '有就绪端点时，继续核对同一时段的请求错误和链路。无就绪端点时，检查工作负载副本、Pod 就绪条件和事件。',
        ),
        'evidence': 'Service UID、EndpointSlice UID 与资源版本、就绪端点数、业务请求结果',
    },
    {
        'id': 'service-selector', 'title': 'Service 选择器与后端 Pod', 'group': '服务与请求',
        'terms': ('selector', 'service', 'pod', '选择器', '标签', '后端', '流量'),
        'applies': '服务端点缺失，或需要区分同名工作负载与实际接收流量的 Pod。',
        'steps': (
            '逐项比较 Service 选择器和同命名空间的 Pod 标签，记录不匹配的键与值。',
            '从 EndpointSlice 的 targetRef 核对 Pod UID，再沿控制器引用检查 ReplicaSet 和 Deployment。',
            '对照端点就绪条件及业务请求。同一选择器可能匹配多个工作负载，分别核对其实际端点。',
        ),
        'evidence': 'spec.selector、metadata.labels、targetRef.uid、ownerReferences',
    },
    {
        'id': 'resource-identity', 'title': '同名资源重建后的证据核验', 'group': '证据核验',
        'terms': ('uid', '重建', '同名', '历史事件', '旧事件', '资源版本', 'resourceversion'),
        'applies': 'Pod 或 Service 重建后，旧告警、事件和当前状态指向相同名称。',
        'steps': (
            '从调查快照记录集群、命名空间、资源类型和 UID。',
            '核对事件的 involvedObject 或 regarding 引用。将指向旧 UID 的观测保留为历史背景。',
            '对当前 UID 重新取证并核对采集时间。不同资源的 resourceVersion 不能用于推断事件先后。',
        ),
        'evidence': '对象 UID、事件引用的 UID、采集时间、业务异常时间窗',
    },
    {
        'id': 'service-port', 'title': 'Service 转发端口不匹配', 'group': '服务与请求',
        'terms': ('targetport', 'port', '端口', '转发', '502', '连接拒绝', 'connection refused'),
        'applies': '入口请求失败，直连对照成功，且 Service 仍有就绪后端。',
        'steps': (
            '选定同一 Service UID 和资源版本，按协议与入口端口定位对应的 targetPort。',
            '比较 EndpointSlice 的实际端口和部署契约。命名端口需在目标 Pod 上解析。',
            '核对相同时间窗的入口请求和直连对照。若没有进程监听证据，只报告配置差异，保留网络和代理层的其他解释。',
        ),
        'evidence': 'Service 端口映射、EndpointSlice 端口、目标 Pod UID、入口和对照探测',
    },
    {
        'id': 'business-response', 'title': 'HTTP 200 但业务响应异常', 'group': '服务与请求',
        'terms': ('http', '200', 'json', '响应', '断言', '业务探测', 'payload'),
        'applies': '请求返回成功状态码，响应内容却未通过业务断言。',
        'steps': (
            '核对探针的请求路径和预期响应契约，逐次比较状态码、断言结果与耗时。',
            '对同一请求核对入口和后端对照。只有入口失败时，优先检查路由、代理及响应转换。',
            '两处均失败时，沿同一请求的日志和链路定位首次异常。缺少原始响应时，保留具体字段值和响应来源为未知。',
        ),
        'evidence': '连续采样、断言结果、对照请求、请求标识和应用日志',
    },
    {
        'id': 'replicas-zero', 'title': 'Deployment 副本归零', 'group': '工作负载',
        'terms': ('replicas', '副本', '归零', '缩容', 'scale', 'deployment', 'hpa'),
        'applies': 'Service 无就绪端点，关联工作负载没有运行中的 Pod。',
        'steps': (
            '比对 Service 的选择器和 Deployment 模板标签，列出所有匹配工作负载。',
            '区分期望副本数为零和期望非零但就绪数为零，核对控制器是否已观测到当前配置。',
            '查阅扩缩容策略、变更记录与维护窗口，确认是否符合预期。缺少审计记录时不推断操作人。',
        ),
        'evidence': 'spec.replicas、readyReplicas、observedGeneration、选择器和扩缩容事件',
    },
    {
        'id': 'missing-config', 'title': '容器配置引用缺失', 'group': '工作负载',
        'terms': ('createcontainerconfigerror', 'configmap', 'secret', '配置', '配置项', '挂载'),
        'applies': '容器处于 CreateContainerConfigError，启动事件指向配置对象。',
        'steps': (
            '定位失败的容器或初始化容器，记录当前等待原因和同一 Pod UID 的 kubelet 事件。',
            '核对命名空间、引用名称、所需键名和可选标志。仅查看授权的元数据，不读取或记录敏感值。',
            '区分对象不存在、键缺失和读取权限不足。故障消失后复核新实例的就绪状态和入口请求。',
        ),
        'evidence': 'Pod UID、容器等待状态、引用路径、事件和配置对象元数据',
    },
    {
        'id': 'image-pull', 'title': '镜像拉取失败', 'group': '工作负载',
        'terms': ('errimagepull', 'imagepullbackoff', '镜像', '拉取', 'registry'),
        'applies': 'Pod 长时间 Pending，容器显示 ErrImagePull 或 ImagePullBackOff。',
        'steps': (
            '将失败事件关联到当前 Pod 和容器，核对实际镜像仓库、标签或摘要。',
            '依据首次拉取失败消息区分镜像不存在、授权失败、解析失败与网络超时。退避状态本身无法区分原因。',
            '比较同节点、同镜像和近期发布的实例，确定受影响范围。恢复后复核镜像摘要及就绪端点。',
        ),
        'evidence': '镜像引用、节点、首次失败事件、容器状态和最近发布版本',
    },
    {
        'id': 'restart-loop', 'title': '容器反复重启', 'group': '工作负载',
        'terms': ('crashloopbackoff', '重启', '崩溃', '退避', '探针', 'readiness', 'liveness'),
        'applies': '容器反复退出、进入退避，或就绪状态频繁波动。',
        'steps': (
            '按容器核对最近一次终止时间、原因和退出码，确认重启计数在故障窗口内增加。',
            '对齐上一实例日志、探针事件和发布变更。就绪探针失败通常影响流量接入，需另查重启原因。',
            '区分进程主动退出、内存终止和存活探针失败。确认重启停止后，再检查实际业务请求。',
        ),
        'evidence': 'Pod UID、restartCount、lastState、探针事件和上一次容器日志',
    },
    {
        'id': 'cpu-throttling', 'title': 'CPU 配额节流', 'group': '资源压力',
        'terms': ('cpu', 'cfs', '节流', '限流', '配额', 'throttling', 'containercputhrottle', '资源消耗'),
        'applies': '容器 CPU 用量看似不高，但节流频繁或请求变慢。',
        'steps': (
            '通过就绪端点确认目标 Pod UID，在同一时间窗读取平均 CPU 用量和已上报的限额合计。',
            '分别计算用量占限额的比例和发生节流的周期占比。后者不能换算成损失的 CPU 时间。限额缺失时保留未知。',
            '对照延迟分位数、错误率和业务探测。探测正常时记录资源压力，继续检查负载变化和配额调整记录。',
        ),
        'evidence': 'Pod UID、CPU 用量与限额、CFS 总周期及节流周期、请求延迟和错误率',
    },
    {
        'id': 'memory-oom', 'title': '内存超限与 OOMKilled', 'group': '资源压力',
        'terms': ('oom', 'oomkilled', '内存', 'memory', '137', '资源消耗'),
        'applies': '容器突然退出、重启，或最近一次终止显示 OOMKilled。',
        'steps': (
            '核对同一 Pod UID 和容器的终止原因、时间与重启次数。仅凭退出码 137 无法确认内存超限。',
            '对照终止前的工作集、内存限额、节点压力和驱逐事件，区分容器与节点层面的资源问题。',
            '按负载和版本比较多次重启前的曲线。单次 OOM 记录不足以确认内存泄漏。',
        ),
        'evidence': '终止原因、内存工作集、容器限额、节点压力、重启时间和请求量',
    },
    {
        'id': 'trace-scope', 'title': '链路追踪缺失或跨命名空间', 'group': '证据核验',
        'terms': ('jaeger', 'trace', 'span', '链路', '追踪', 'otel', '采样', '延迟'),
        'applies': '业务请求已发生，Jaeger 却没有目标链路，或同名服务的耗时明显不符。',
        'steps': (
            '用请求时间和 Trace ID 确定查询窗口，核对采样策略、采集器和导出状态。',
            '比较服务名与进程的 k8s.namespace.name 标签。标签缺失或冲突时，保留归属未知。',
            '按目标服务筛选 Span 后再计算耗时分位数。定位传播方向还需要父子引用和错误标记，缺少链路不能说明业务健康。',
        ),
        'evidence': 'Trace ID、服务名、命名空间标签、父子引用、采样与导出统计',
    },
)


def list_guides():
    return [{k: v for k, v in guide.items() if k != 'terms'} for guide in GUIDES]


def search_guides(query):
    query = query.strip().casefold()
    if not query:
        return []
    words = set(re.findall(r'[a-z0-9]+|[\u3400-\u9fff]+', query))
    matches = []
    for guide in GUIDES:
        if query in (guide['id'], guide['title'].casefold()):
            return [{k: v for k, v in guide.items() if k != 'terms'}]
        terms = (*guide['terms'], guide['title'].casefold())
        score = sum(term in query if not term.isascii() or ' ' in term else term in words
                    for term in terms)
        if query in guide['title'].casefold() or score:
            matches.append((score, guide))
    return [{k: v for k, v in row.items() if k != 'terms'}
            for _, row in sorted(matches, key=lambda hit: hit[0], reverse=True)]

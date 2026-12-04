"""Curated read-only investigation guides, indexed separately from learned rules."""
import re


GUIDES = (
    {
        'id': 'service-endpoints', 'title': 'Service 无就绪端点',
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
        'id': 'service-selector', 'title': 'Service 选择器与后端 Pod',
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
        'id': 'resource-identity', 'title': '同名资源重建后的证据核验',
        'terms': ('uid', '重建', '同名', '历史事件', '旧事件', '资源版本', 'resourceversion'),
        'applies': 'Pod 或 Service 重建后，旧告警、事件和当前状态指向相同名称。',
        'steps': (
            '从调查快照记录集群、命名空间、资源类型和 UID。',
            '核对事件的 involvedObject 或 regarding 引用。将指向旧 UID 的观测保留为历史背景。',
            '对当前 UID 重新取证并核对采集时间。不同资源的 resourceVersion 不能用于推断事件先后。',
        ),
        'evidence': '对象 UID、事件引用的 UID、采集时间、业务异常时间窗',
    },
)


def search_guides(query):
    query = query.strip().casefold()
    if not query:
        return []
    words = re.findall(r'[a-z0-9]+|[\u3400-\u9fff]+', query)
    matches = []
    for guide in GUIDES:
        if query in (guide['id'], guide['title'].casefold()):
            return [{k: v for k, v in guide.items() if k != 'terms'}]
        terms = (*guide['terms'], guide['title'].casefold())
        score = sum(any(term in word if not term.isascii() else term == word
                        for word in words) for term in terms)
        if query in guide['title'].casefold() or score:
            matches.append((score, guide))
    return [{k: v for k, v in row.items() if k != 'terms'}
            for _, row in sorted(matches, key=lambda hit: hit[0], reverse=True)]

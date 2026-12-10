"""Identify readiness warnings superseded by a newer, UID-bound Ready transition."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
import json
import re


_NAMESPACE = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
_POD_NAME = re.compile(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?')


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return result if result.tzinfo is not None and result.year >= 1970 else None


def _warning(event):
    """Normalize core and events.k8s.io warning records without using creation time."""
    obj = event.get('involvedObject') or event.get('regarding') or {}
    if not isinstance(obj, dict) or obj.get('kind') != 'Pod' or event.get('reason') != 'Unhealthy':
        return None
    message = event.get('message') or event.get('note') or ''
    if not isinstance(message, str) or not message.strip().startswith('Readiness probe failed:'):
        return None
    namespace, name, uid = (obj.get(key) for key in ('namespace', 'name', 'uid'))
    if not (isinstance(namespace, str) and _NAMESPACE.fullmatch(namespace)
            and isinstance(name, str) and _POD_NAME.fullmatch(name)
            and isinstance(uid, str) and uid.strip()):
        return None
    # For repeated events, the series timestamp is authoritative. Missing
    # repeat timestamps cannot be replaced by the initial occurrence.
    series = event.get('series')
    if series is not None:
        last = _timestamp(series.get('lastObservedTime')) if isinstance(series, dict) else None
    else:
        last = _timestamp(event.get('lastTimestamp') or event.get('deprecatedLastTimestamp'))
        count = event.get('count', event.get('deprecatedCount', 1))
        if last is None and type(count) is int and count == 1:
            last = _timestamp(event.get('eventTime'))
    return ((namespace, name, uid), last) if last is not None else None


def _ready_pods(kubectl, namespace, names, timeout):
    result = kubectl.execute(command='get pods ' + ' '.join(sorted(names)) + ' -o json',
                             namespace=namespace, timeout=timeout)
    if not result.success:
        return {}
    try:
        data = json.loads(result.data) if isinstance(result.data, str) else result.data
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    items = data.get('items') if data.get('kind') in ('List', 'PodList') else [data]
    if not isinstance(items, list):
        return {}
    ready = {}
    seen = set()
    for pod in items:
        if not isinstance(pod, dict) or pod.get('kind') != 'Pod':
            continue
        meta, status = pod.get('metadata'), pod.get('status')
        if not isinstance(meta, dict) or not isinstance(status, dict):
            continue
        name, uid = meta.get('name'), meta.get('uid')
        if (meta.get('namespace') != namespace or not isinstance(name, str) or name not in names
                or not isinstance(uid, str) or not uid.strip() or name in seen):
            return {}
        seen.add(name)
        if (meta.get('deletionTimestamp') or not isinstance(meta.get('resourceVersion'), str)
                or not meta['resourceVersion'].strip() or status.get('phase') != 'Running'):
            continue
        conditions = status.get('conditions')
        if not isinstance(conditions, list):
            continue
        pod_ready = [row for row in conditions if isinstance(row, dict) and row.get('type') == 'Ready']
        if len(pod_ready) != 1 or pod_ready[0].get('status') != 'True':
            continue
        ready_since = _timestamp(pod_ready[0].get('lastTransitionTime'))
        if ready_since is not None:
            ready[(namespace, name, uid)] = ready_since
    return ready


def recovered_readiness_events(kubectl, events, namespace, timeout):
    """Return positions of warnings with demonstrably newer readiness evidence."""
    if timeout <= 0:
        return set()
    targets = defaultdict(set)
    findings = {}
    for position, event in enumerate(events):
        if not isinstance(event, dict):
            continue
        warning = _warning(event)
        if warning is None:
            continue
        (ns, pod, uid), last = warning
        if namespace and ns != namespace:
            continue
        findings[position] = (ns, pod, uid), last
        targets[ns].add(pod)
    if not targets:
        return set()

    executor = ThreadPoolExecutor(max_workers=min(4, len(targets)))
    try:
        futures = [executor.submit(_ready_pods, kubectl, ns, names, timeout) for ns, names in targets.items()]
        done, _ = wait(futures, timeout=timeout)
        ready = {}
        for future in done:
            try:
                ready.update(future.result())
            except Exception:
                # A failed lookup provides no recovery evidence.
                continue
        return {position for position, (identity, last) in findings.items()
                if identity in ready and ready[identity] > last}
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

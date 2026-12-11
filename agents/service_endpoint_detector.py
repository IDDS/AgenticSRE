"""Read-only, UID-bound service endpoint availability observation."""
import json
import re

_NAME = re.compile(r'^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$')
_NAMESPACE = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$')


def _complete_items(listing):
    if not isinstance(listing, dict):
        return None
    meta = listing.get('metadata') or {}
    items = listing.get('items')
    if (not isinstance(meta, dict) or meta.get('continue') or not isinstance(items, list)
            or len(items) > 2048 or any(not isinstance(item, dict) for item in items)):
        return None
    return items


def observe_namespace_endpoints(kubectl, namespace):
    """Read two bounded namespace inventories and join slices by Service UID."""
    if kubectl is None or not isinstance(namespace, str) or not _NAMESPACE.fullmatch(namespace):
        return []
    try:
        inventories = []
        for resource in ('services', 'endpointslices'):
            result = kubectl.execute(command=f'get {resource} -o json', namespace=namespace, timeout=2)
            if not result.success:
                return []
            rows = _complete_items(json.loads(result.data) if isinstance(result.data, str) else result.data)
            if rows is None:
                return []
            inventories.append(rows)
        services, slices = inventories
        by_service = {}
        for item in slices:
            metadata = item.get('metadata') or {}
            labels = metadata.get('labels') if isinstance(metadata, dict) else {}
            name = labels.get('kubernetes.io/service-name') if isinstance(labels, dict) else None
            if isinstance(name, str) and name:
                by_service.setdefault(name, []).append(item)
        states = []
        seen = set()
        for service in services:
            meta, spec = service.get('metadata'), service.get('spec')
            if service.get('kind') != 'Service' or not isinstance(meta, dict) or not isinstance(spec, dict):
                return []
            name, uid, version = meta.get('name'), meta.get('uid'), meta.get('resourceVersion')
            if (meta.get('namespace') != namespace or not isinstance(name, str) or not _NAME.fullmatch(name)
                    or not isinstance(uid, str) or not uid or not isinstance(version, str) or not version
                    or name in seen):
                return []
            seen.add(name)
            if (meta.get('deletionTimestamp') or not isinstance(spec.get('selector'), dict) or not spec['selector']
                    or spec.get('type') == 'ExternalName' or spec.get('publishNotReadyAddresses') is True):
                continue
            states.append(_endpoint_state(by_service.get(name, []), namespace, name, uid, version))
        return states
    except (ValueError, TypeError, AttributeError, TimeoutError):
        return []


def _endpoint_state(items, namespace, service, service_uid, resource_version, *, include_ready_pods=False):
    if not items or len(items) > 1000:
        return {'status': 'unknown', 'reason': 'missing_or_incomplete_endpointslice_list'}
    ready = uncertain = 0
    ready_pods = set()
    seen = set()
    slice_versions = []
    for item in items:
        if not isinstance(item, dict):
            return {'status': 'unknown', 'reason': 'invalid_endpointslice'}
        m = item.get('metadata') or {}
        if not isinstance(m, dict):
            return {'status': 'unknown', 'reason': 'invalid_endpointslice_metadata'}
        refs = m.get('ownerReferences') or []
        owners = [r for r in refs if isinstance(r, dict) and r.get('controller') is True] if isinstance(refs, list) else []
        labels = m.get('labels') or {}
        if (item.get('kind') != 'EndpointSlice' or m.get('namespace') != namespace
                or not isinstance(m.get('uid'), str) or not m['uid'].strip()
                or not isinstance(m.get('resourceVersion'), str) or not m['resourceVersion'].strip()
                or m.get('deletionTimestamp')
                or m['uid'] in seen or not isinstance(labels, dict)
                or labels.get('kubernetes.io/service-name') != service or len(owners) != 1
                or owners[0].get('kind') != 'Service' or owners[0].get('name') != service
                or owners[0].get('uid') != service_uid or 'endpoints' not in item):
            return {'status': 'unknown', 'reason': 'endpointslice_identity_unverified'}
        seen.add(m['uid'])
        slice_versions.append({'uid': m['uid'], 'resource_version': m['resourceVersion']})
        endpoints = item['endpoints']
        if endpoints is None:
            endpoints = []
        if not isinstance(endpoints, list):
            return {'status': 'unknown', 'reason': 'invalid_endpoint_array'}
        for endpoint in endpoints:
            if not isinstance(endpoint, dict) or not isinstance(endpoint.get('conditions'), dict):
                uncertain += 1
                continue
            condition = endpoint['conditions']
            if condition.get('terminating') is True:
                continue
            if condition.get('ready') is True:
                ready += 1
                if include_ready_pods:
                    ref = endpoint.get('targetRef')
                    if (isinstance(ref, dict) and ref.get('kind') == 'Pod'
                            and ref.get('namespace') == namespace
                            and isinstance(ref.get('name'), str) and _NAME.fullmatch(ref['name'])
                            and isinstance(ref.get('uid'), str) and 0 < len(ref['uid']) <= 256):
                        ready_pods.add((ref['name'], ref['uid']))
            elif condition.get('ready') is not False:
                uncertain += 1
    status = 'healthy' if ready else 'unknown' if uncertain else 'unavailable'
    return {'status': status, 'namespace': namespace, 'service': service, 'service_uid': service_uid,
            'service_resource_version': resource_version, 'ready_endpoints': ready,
            'uncertain_endpoints': uncertain, 'slice_uids': sorted(seen),
            'slice_versions': sorted(slice_versions, key=lambda row: row['uid']),
            **({'ready_pods': sorted(ready_pods)} if include_ready_pods else {})}


def inspect_service_endpoints(kubectl, namespace, service, service_uid):
    """Return healthy/unavailable/unknown; missing data is never an outage."""
    if not isinstance(service_uid, str) or not service_uid.strip() or len(service_uid) > 256:
        return {'status': 'unknown', 'reason': 'invalid_watched_identity'}
    return _inspect_service_endpoints(kubectl, namespace, service, service_uid)


def observe_service_backend_pods(kubectl, namespace, service):
    """Resolve the requested Service and collect its ready EndpointSlice Pod identities."""
    return _inspect_service_endpoints(kubectl, namespace, service, None, include_ready_pods=True)


def _inspect_service_endpoints(kubectl, namespace, service, service_uid, *, include_ready_pods=False):
    if (not isinstance(namespace, str) or not _NAMESPACE.fullmatch(namespace)
            or not isinstance(service, str) or not _NAME.fullmatch(service)):
        return {'status': 'unknown', 'reason': 'invalid_watched_identity'}
    if kubectl is None:
        return {'status': 'unknown', 'reason': 'kubectl_unavailable'}
    try:
        svc = kubectl.execute(command=f'get service {service} -o json', namespace=namespace, timeout=2)
        if not svc.success:
            return {'status': 'unknown', 'reason': 'service_query_failed'}
        data = json.loads(svc.data) if isinstance(svc.data, str) else svc.data
        if not isinstance(data, dict):
            return {'status': 'unknown', 'reason': 'invalid_service_response'}
        meta, spec = data.get('metadata') or {}, data.get('spec') or {}
        if (data.get('kind') != 'Service' or not isinstance(meta, dict) or not isinstance(spec, dict)
                or meta.get('namespace') != namespace or meta.get('name') != service
                or not isinstance(meta.get('uid'), str) or not meta['uid'].strip() or len(meta['uid']) > 256
                or (service_uid is not None and meta['uid'] != service_uid)
                or not isinstance(meta.get('resourceVersion'), str)
                or not meta['resourceVersion'].strip()
                or meta.get('deletionTimestamp') or not isinstance(spec.get('selector'), dict)
                or not spec.get('selector') or spec.get('type') == 'ExternalName'):
            return {'status': 'unknown', 'reason': 'service_identity_or_selector_unverified'}
        response = kubectl.execute(command=f'get endpointslices -l kubernetes.io/service-name={service} -o json',
                                   namespace=namespace, timeout=2)
        if not response.success:
            return {'status': 'unknown', 'reason': 'endpointslice_query_failed'}
        listing = json.loads(response.data) if isinstance(response.data, str) else response.data
        if not isinstance(listing, dict) or not isinstance(listing.get('items'), list):
            return {'status': 'unknown', 'reason': 'invalid_endpointslice_response'}
        items = _complete_items(listing)
        return _endpoint_state(items or [], namespace, service, meta['uid'], meta['resourceVersion'],
                               include_ready_pods=include_ready_pods)
    except (ValueError, TypeError, KeyError, AttributeError):
        return {'status': 'unknown', 'reason': 'malformed_or_unavailable_observation'}
    except Exception:
        return {'status': 'unknown', 'reason': 'observation_failed'}

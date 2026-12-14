"""Scoped HTTP detection with an optional independent backend comparison."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from urllib.parse import urlsplit

from agents.service_endpoint_detector import _NAME, _NAMESPACE
from recovery_verification import _profile_settings, observe_business_http

MAX_PROFILES = 8
_SCOPE_KEYS = ('cluster_id', 'namespace', 'service')
_EXTRA_FIELDS = {'service_uid', 'control_url', 'service_port', 'expected_target_port'}


def _scope(profile):
    return tuple(profile.get(key, '') for key in _SCOPE_KEYS)


def probe_profiles(profiles, cluster_id, namespace):
    """Select uniquely configured scopes before issuing any HTTP requests."""
    if not isinstance(profiles, list) or len(profiles) > MAX_PROFILES:
        return []
    targets = {}
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        cluster, ns, service = _scope(profile)
        if (cluster != cluster_id or not isinstance(ns, str) or not _NAMESPACE.fullmatch(ns)
                or not isinstance(service, str) or not _NAME.fullmatch(service) or namespace and ns != namespace):
            continue
        targets.setdefault((ns, service), []).append(profile)
    return [rows[0] for rows in targets.values() if len(rows) == 1]


def _settings(profile):
    settings = _profile_settings({key: value for key, value in profile.items() if key not in _EXTRA_FIELDS})
    if settings['samples'] > 3 or settings['interval'] > 1 or settings['timeout'] > 1:
        raise ValueError('Business detection needs a bounded profile')
    uid = profile.get('service_uid')
    if not isinstance(uid, str) or not uid.strip() or len(uid) > 256:
        raise ValueError('Missing Service UID')
    paired = profile.get('control_url')
    if paired:
        control = _profile_settings({**{key: value for key, value in profile.items() if key not in _EXTRA_FIELDS},
                                     'url': paired})
        primary_url, control_url = urlsplit(settings['url']), urlsplit(control['url'])
        primary_address = (primary_url.hostname, primary_url.port or (443 if primary_url.scheme == 'https' else 80))
        control_address = (control_url.hostname, control_url.port or (443 if control_url.scheme == 'https' else 80))
        if primary_address == control_address:
            raise ValueError('Control must use an independent address')
    else:
        control = None
    if 'service_port' in profile or 'expected_target_port' in profile:
        if not control or any(type(profile.get(key)) is not int or not 1 <= profile[key] <= 65535
                              for key in ('service_port', 'expected_target_port')):
            raise ValueError('Port comparison requires a control and both configured ports')
    return settings, control


def _verified_service(resource, namespace, name, uid):
    if isinstance(resource, dict):
        metadata = resource.get('metadata') or {}
        if (resource.get('kind') == 'Service' and metadata.get('uid') == uid
                and metadata.get('namespace') == namespace and metadata.get('name') == name
                and isinstance(metadata.get('resourceVersion'), str) and metadata['resourceVersion']
                and not metadata.get('deletionTimestamp')):
            return resource
    return None


def _read_service(kubectl, namespace, name, uid):
    if kubectl is None:
        return None
    try:
        reply = kubectl.execute(command=f'get service {name} -o json', namespace=namespace, timeout=1)
        if not reply.success:
            return None
        resource = json.loads(reply.data) if isinstance(reply.data, str) else reply.data
        return _verified_service(resource, namespace, name, uid)
    except (AttributeError, ValueError, TypeError, OSError, RuntimeError):
        return None


def observe_business_service(kubectl, cluster_id, namespace, service, profile):
    """Recheck Service identity and version before attributing sampled observations."""
    result = {'cluster_id': cluster_id, 'namespace': namespace, 'service': service, 'status': 'unknown'}
    if (not isinstance(namespace, str) or not _NAMESPACE.fullmatch(namespace)
            or not isinstance(service, str) or not _NAME.fullmatch(service)
            or _scope(profile) != (cluster_id, namespace, service)):
        return {**result, 'reason': 'invalid_scope'}
    try:
        settings, control_settings = _settings(profile)
    except (KeyError, TypeError, ValueError):
        return {**result, 'reason': 'invalid_profile'}
    uid = profile['service_uid']
    before = _read_service(kubectl, namespace, service, uid)
    if before is None:
        return {**result, 'reason': 'service_identity_unavailable'}
    version = before['metadata']['resourceVersion']
    primary, control = _sample_pair(settings, control_settings)
    result.update(service_uid=uid, service_resource_version=version, primary=primary, control=control)
    after = _read_service(kubectl, namespace, service, uid)
    return _assess(result, profile, after)


def _sample_pair(settings, control_settings):
    with ThreadPoolExecutor(max_workers=2) as executor:
        primary_call = executor.submit(observe_business_http, settings, require_persistent_failure=True)
        control_call = (executor.submit(observe_business_http, control_settings, require_persistent_failure=True)
                        if control_settings else None)
        primary = primary_call.result()
        control = control_call.result() if control_call else None
    return primary, control


async def observe_business_path(read, before, cluster_id, namespace, service, profiles):
    """Use the session's original read route for both snapshots. Only probe operator-owned URLs."""
    targets = probe_profiles(profiles, cluster_id, namespace)
    profile = next((p for p in targets if _scope(p) == (cluster_id, namespace, service)), None)
    if profile is None:
        return None
    result = {'cluster_id': cluster_id, 'namespace': namespace, 'service': service, 'status': 'unknown'}
    try:
        settings, control_settings = _settings(profile)
    except (KeyError, TypeError, ValueError):
        return {**result, 'reason': 'invalid_profile'}
    uid = profile['service_uid']
    if _verified_service(before, namespace, service, uid) is None:
        return {**result, 'reason': 'service_identity_unavailable'}
    version = before['metadata']['resourceVersion']
    primary, control = await asyncio.to_thread(_sample_pair, settings, control_settings)
    after = _verified_service(await read(f'get service {service}'), namespace, service, uid)
    result.update(service_uid=uid, service_resource_version=version, primary=primary, control=control)
    return _assess(result, profile, after)


def _assess(result, profile, after):
    version, primary, control = result['service_resource_version'], result['primary'], result['control']
    if after is None or after['metadata']['resourceVersion'] != version:
        return {**result, 'reason': 'service_changed_during_sampling'}
    if primary['recovered'] is None:
        return {**result, 'reason': primary['reason']}
    if primary['recovered'] is True:
        return {**result, 'status': 'healthy', 'reason': 'business_probe_passed'}

    result.update(status='unavailable', reason='business_probe_failed')
    if control is None or control['recovered'] is not True:
        return result
    result['reason'] = 'service_path_failed_control_healthy'
    ports = (after.get('spec') or {}).get('ports') or []
    service_port = profile.get('service_port')
    matches = [row for row in ports if isinstance(row, dict) and row.get('port') == service_port
               and row.get('protocol', 'TCP') == 'TCP']
    if service_port and len(matches) == 1:
        observed = matches[0].get('targetPort', service_port)
        expected = profile['expected_target_port']
        if type(observed) is int:
            result['port_observation'] = {'service_port': service_port, 'target_port': observed,
                                          'expected_target_port': expected}
            if observed != expected:
                result['reason'] = 'service_target_port_mismatch'
    return result

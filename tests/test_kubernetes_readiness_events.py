from copy import deepcopy
from types import SimpleNamespace

import pytest

from agents.detection_agent import DetectionAgent
from agents.kubernetes_readiness_events import recovered_readiness_events


def warning(name='cart', uid='pod-incarnation', when='2026-12-10T08:00:00Z'):
    return {'kind': 'Event', 'reason': 'Unhealthy', 'message': 'Readiness probe failed: HTTP 503',
            'involvedObject': {'kind':'Pod','namespace':'shop','name':name,'uid':uid},
            'lastTimestamp':when}


def pod(name='cart', uid='pod-incarnation', when='2026-12-10T08:00:10Z', status='True'):
    return {'kind':'Pod','metadata':{'namespace':'shop','name':name,'uid':uid,'resourceVersion':'101'},
            'status':{'phase':'Running','conditions':[{'type':'Ready','status':status,'lastTransitionTime':when}]}}


class Kubectl:
    def __init__(self, events, pods):
        self.events, self.pods = events, pods
        self.calls = []

    def execute(self, *, command, namespace, timeout):
        self.calls.append((command, namespace))
        if command.startswith('get events '):
            return SimpleNamespace(success=True, data={'items':self.events})
        if self.pods is None:
            return SimpleNamespace(success=False, error='forbidden')
        return SimpleNamespace(success=True, data={'kind':'List','items':self.pods})


def test_detection_retires_resolved_readiness_but_keeps_other_warning_types():
    event=warning()
    other={**event, 'message':'Liveness probe failed: HTTP 500'}
    kubectl=Kubectl([event,other], [pod(status='False')])
    agent=object.__new__(DetectionAgent)
    agent.registry=SimpleNamespace(get=lambda name:kubectl)
    agent.critical_event_reasons=set()
    assert len(agent._check_k8s_events('shop')) == 2
    kubectl.pods=[pod()]
    signal, = agent._check_k8s_events('shop')
    assert signal.description.startswith('Liveness probe failed:')
    assert kubectl.calls[-1]==('get pods cart -o json','shop')
    assert kubectl.events[0] is event and event['lastTimestamp']=='2026-12-10T08:00:00Z'


@pytest.mark.parametrize('case', ['equal','old_ready','old_uid','missing_uid','denied','delete','bad_timestamp',
                                  'duplicate_ready','new_repeat','bad_series','creation_only'])
def test_uncertain_or_older_recovery_does_not_retire_event(case):
    event=warning()
    current=pod()
    if case=='equal':
        current=pod(when=event['lastTimestamp'])
    elif case=='old_ready':
        current=pod(when='2026-12-10T07:59:59Z')
    elif case=='old_uid':
        current=pod(uid='recreated')
    elif case=='missing_uid':
        del event['involvedObject']['uid']
    elif case=='delete':
        current['metadata']['deletionTimestamp']='2026-12-10T08:00:14Z'
    elif case=='bad_timestamp':
        current=pod(when='bad-value')
    elif case=='duplicate_ready':
        current['status']['conditions'].append({'type':'Ready','status':'False'})
    elif case=='new_repeat':
        event['series']={'count':4,'lastObservedTime':'2026-12-10T08:00:11Z'}
    elif case=='bad_series':
        event['series']={'count':4,'lastObservedTime':''}
    elif case=='creation_only':
        del event['lastTimestamp']
        event['count']=3
        event['metadata']={'creationTimestamp':'2026-12-10T08:00:00Z'}
    kube=Kubectl([event], None if case=='denied' else [current])
    assert recovered_readiness_events(kube,[event],'shop',1) == set()


def test_named_pod_lookups_batch_by_namespace_and_accept_current_event_shape():
    first=warning()
    second=warning(name='billing',uid='billing-a')
    second['regarding']=second.pop('involvedObject')
    second['note']=second.pop('message')
    second['series']={'lastObservedTime':second.pop('lastTimestamp')}
    third=deepcopy(first)
    third['involvedObject']['namespace']='other'
    kubectl=Kubectl([first,second,third],[pod(),pod(name='billing',uid='billing-a')])
    assert recovered_readiness_events(kubectl,[first,second,third],'shop',1)=={0,1}
    assert kubectl.calls==[('get pods billing cart -o json','shop')]

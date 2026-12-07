"""Remote-only regression cases for durable, non-replayed remediation."""
import asyncio
import copy
from types import SimpleNamespace

import pytest

from agents.remediation_agent import RemediationAgent
from tools.base_tool import ToolResult
from orchestrator.skill_bridge import AgentSkillBridge
import web_app.app as dashboard


PLAN = {'actions': [
    {'description': 'first', 'command': 'scale deployment/a --replicas=2',
     'rollback_command': 'scale deployment/a --replicas=1'},
    {'description': 'second', 'command': 'scale deployment/b --replicas=2',
     'rollback_command': 'scale deployment/b --replicas=1'},
]}


@pytest.fixture
def setup(monkeypatch, tmp_path):
    calls = []
    failures = set()
    def execute(command, **kwargs):
        calls.append(command)
        return ToolResult(success=command not in failures, data='done', error='injected failure' if command in failures else '')
    registry = SimpleNamespace(get=lambda name: SimpleNamespace(execute=execute) if name == 'kubectl' else None)
    cfg = SimpleNamespace(remediation=SimpleNamespace(enabled=True, require_approval=True, confidence_threshold=.8,
                                                     recommend_only=False, dry_run=False),
                          kubernetes=SimpleNamespace(use_dry_run=False),
                          runtime=SimpleNamespace(enable_self_healing=True), llm=None)
    model = SimpleNamespace(json_chat=lambda *a, **kw: copy.deepcopy(PLAN))
    def agent():
        obj=RemediationAgent(model, registry, cfg)
        obj._verify_health=lambda: {'status': 'healthy', 'checks': {
            name: {'status': 'healthy'} for name in ('nodes', 'pods', 'services', 'events', 'resources')}}
        return obj
    monkeypatch.setattr(dashboard, '_RCA_HISTORY_FILE', tmp_path/'history.json')
    monkeypatch.setitem(dashboard._state, 'rca_runs', {})
    monkeypatch.setattr(dashboard, '_get_config', lambda: cfg)
    monkeypatch.setattr(dashboard, '_cluster_scoped_config', lambda cluster: cfg)
    import tools
    monkeypatch.setattr(tools, 'build_tool_registry', lambda *a, **kw: registry)
    monkeypatch.setattr(tools, 'LLMClient', lambda *a: model)
    return SimpleNamespace(calls=calls, failures=failures, agent=agent, model=model, cfg=cfg)


def pending_run():
    run={'id':'test-rem', 'status':'completed', 'namespace':'default', 'cluster_id':'',
         'started_at':1, 'result':{'root_cause':'test'},
         'events':[{'event':'remediation', 'data':{'status':'pending_approval', 'plan':copy.deepcopy(PLAN)}}]}
    dashboard._state['rca_runs'][run['id']]=run
    return run


def test_action_failure_is_not_reported_as_executed(setup):
    setup.failures.add(PLAN['actions'][0]['command'])
    result=asyncio.run(setup.agent().remediate({}, confidence=1, approved=True))
    assert result['status']=='failed'
    assert result['requires_manual_review'] is True
    assert len(setup.calls)==1


def test_empty_plan_is_not_success(setup):
    setup.model.json_chat=lambda *a, **kw: {'actions':[], 'error':'model unavailable'}
    result=asyncio.run(setup.agent().remediate({}, confidence=1, approved=True))
    assert result['status']=='failed'
    assert setup.calls==[]


def test_unhealthy_verification_is_not_execution_success(setup):
    agent=setup.agent()
    agent._verify_health=lambda: {'status':'error', 'error':'health unavailable'}
    result=asyncio.run(agent.remediate({}, confidence=1, approved=True))
    assert result['status'] != 'executed'
    assert result['requires_manual_review'] is True


@pytest.mark.parametrize('checks', [None, {}, {'pods': {}}, {'pods': {'status': 'unknown'}},
    {'pods': {'status': 'healthy'}}])
def test_missing_or_unknown_health_checks_do_not_certify_recovery(setup, checks):
    agent = setup.agent()
    agent._verify_health = lambda: {'status': 'healthy', 'checks': checks}
    result = asyncio.run(agent.remediate({}, confidence=1, approved=True))
    assert result['status'] == 'verification_failed'
    assert result['requires_manual_review'] is True


def test_approval_executes_exact_plan_without_model_regeneration(setup):
    run=pending_run()
    setup.model.json_chat=lambda *a, **kw: {'actions':[dict(PLAN['actions'][0], command='delete pod unapproved')]}
    asyncio.run(dashboard.rca_remediation_approve(run['id']))
    assert setup.calls==[a['command'] for a in PLAN['actions']]


@pytest.mark.parametrize('operation', ['approve', 'rollback'])
@pytest.mark.parametrize(('section','field','value'), [
    ('remediation','enabled',False), ('remediation','recommend_only',True), ('kubernetes','use_dry_run',True),
])
def test_current_policy_blocks_recorded_writes(setup, operation, section, field, value):
    run = pending_run()
    if operation == 'rollback':
        asyncio.run(dashboard.rca_remediation_approve(run['id']))
    before = list(setup.calls)
    execution = copy.deepcopy(run.get('remediation_result'))
    setattr(getattr(setup.cfg, section), field, value)
    with pytest.raises(dashboard.HTTPException) as exc:
        dashboard._run_recorded_rca_remediation(run['id'], rollback=operation == 'rollback')
    assert exc.value.status_code == 409
    assert setup.calls == before and run.get('remediation_result') == execution


@pytest.mark.parametrize(('section','field','value'), [
    ('remediation','require_approval',True), ('remediation','dry_run',True),
    ('runtime','enable_self_healing',False), ('remediation','recommend_only',True),
])
def test_automatic_dispatch_rechecks_current_policy(setup, section, field, value):
    run = pending_run()
    setup.cfg.remediation.require_approval = False
    setattr(getattr(setup.cfg, section), field, value)
    result = dashboard._execute_automatic_rca_plan(run['id'], setup.agent(), PLAN)
    assert result['status'] == 'pending_approval' and result['plan'] == PLAN
    assert not setup.calls and run.get('remediation_result') is None


@pytest.mark.parametrize('final', ['healthy', 'unknown', 'unavailable'])
def test_endpoint_convergence_is_bounded_and_never_reissues_action(setup, monkeypatch, final):
    from agents import remediation_agent as module
    clock = [0.]
    reads = []
    def observe(*args):
        reads.append(args)
        return {'status': 'unavailable' if len(reads) == 1 else final}
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: clock[0],
                        sleep=lambda delay: clock.__setitem__(0, clock[0] + delay)))
    monkeypatch.setattr('agents.service_endpoint_detector.inspect_service_endpoints', observe)
    result = setup.agent()._observe_service_after_write({'service':'api','uid':'service-1'})
    assert result['status'] == final and len(reads) == (16 if final == 'unavailable' else 2)
    assert not setup.calls and result['elapsed_seconds'] <= 30


def test_repeated_approval_does_not_reexecute(setup):
    run=pending_run()
    asyncio.run(dashboard.rca_remediation_approve(run['id']))
    with pytest.raises(dashboard.HTTPException) as exc:
        asyncio.run(dashboard.rca_remediation_approve(run['id']))
    assert exc.value.status_code==409
    assert len(setup.calls)==2


def test_rollback_survives_reload_and_runs_once_in_reverse_order(setup):
    run=pending_run()
    asyncio.run(dashboard.rca_remediation_approve(run['id']))
    dashboard._state['rca_runs'].clear()
    dashboard._load_rca_history()
    result=asyncio.run(dashboard.rca_remediation_rollback(run['id']))
    assert result['status']=='rolled_back'
    assert setup.calls[2:]==[a['rollback_command'] for a in reversed(PLAN['actions'])]
    asyncio.run(dashboard.rca_remediation_rollback(run['id']))
    assert len(setup.calls)==4


def test_failed_rollback_is_not_success_or_blindly_retried(setup):
    run=pending_run()
    asyncio.run(dashboard.rca_remediation_approve(run['id']))
    setup.failures.add(PLAN['actions'][1]['rollback_command'])
    result=asyncio.run(dashboard.rca_remediation_rollback(run['id']))
    assert result['status'] != 'rolled_back'
    assert result['requires_manual_review'] is True
    asyncio.run(dashboard.rca_remediation_rollback(run['id']))
    assert len(setup.calls)==3


def test_undo_invalidates_prior_business_verdict_before_first_rollback_write(setup):
    agent = setup.agent()
    execution = agent.execute_plan(PLAN)
    execution.update(business_recovered=True, service_verification={"recovered": True})
    records = []
    assert agent.rollback(execution, checkpoint=lambda r: records.append(copy.deepcopy(r)))["status"] == "rolled_back"
    assert all(r["business_recovered"] is None and r["verification_scope"] == "rollback_unverified" for r in records)
    assert records[-1]["forward_service_verification"] == {"recovered":True}


def test_checkpoint_failure_prevents_writes(setup, monkeypatch):
    run=pending_run()
    monkeypatch.setattr(dashboard, '_save_rca_history', lambda **kwargs: False)
    with pytest.raises(dashboard.HTTPException) as exc:
        asyncio.run(dashboard.rca_remediation_approve(run['id']))
    assert exc.value.status_code==503
    assert setup.calls==[]


def test_remote_write_timeout_never_replays_locally(monkeypatch):
    bridge=AgentSkillBridge(skills_dir='skill_runtime/skills', runtime_url='http://unavailable')
    monkeypatch.setattr(bridge, '_post', lambda body: (_ for _ in ()).throw(TimeoutError('unknown remote outcome')))
    calls=[]
    monkeypatch.setattr(bridge, '_local', lambda body: calls.append(body) or {})
    with pytest.raises(RuntimeError, match='unknown'):
        bridge.run('test', dry_run=False)
    assert calls==[]


def test_read_only_runtime_failure_still_falls_back(monkeypatch):
    bridge=AgentSkillBridge(skills_dir='skill_runtime/skills', runtime_url='http://unavailable')
    monkeypatch.setattr(bridge, '_post', lambda body: (_ for _ in ()).throw(TimeoutError('timeout')))
    monkeypatch.setattr(bridge, '_local', lambda body: {'status':'completed'})
    result=bridge.run('test', dry_run=True)
    assert result['agent_skill_bridge']['mode']=='local_fallback'


def test_checkpoint_loss_after_write_blocks_further_actions_and_replay(setup, monkeypatch):
    run=pending_run()
    save=dashboard._save_rca_history
    def fail_after_write(**kwargs):
        return False if setup.calls else save(**kwargs)
    monkeypatch.setattr(dashboard, '_save_rca_history', fail_after_write)
    with pytest.raises(dashboard.HTTPException) as exc:
        asyncio.run(dashboard.rca_remediation_approve(run['id']))
    assert exc.value.status_code==503
    assert len(setup.calls)==1
    monkeypatch.setattr(dashboard, '_save_rca_history', save)
    dashboard._state['rca_runs'].clear()
    dashboard._load_rca_history()
    with pytest.raises(dashboard.HTTPException) as exc:
        asyncio.run(dashboard.rca_remediation_approve(run['id']))
    assert exc.value.status_code==409
    result=asyncio.run(dashboard.rca_remediation_rollback(run['id']))
    assert result['error']=='action_outcome_unknown'
    assert len(setup.calls)==1


def test_concurrent_operation_is_rejected_before_writes(setup):
    run=pending_run()
    assert dashboard._RCA_REMEDIATION_LOCK.acquire(blocking=False)
    try:
        with pytest.raises(dashboard.HTTPException) as exc:
            asyncio.run(dashboard.rca_remediation_approve(run['id']))
        assert exc.value.status_code==409
        assert setup.calls==[]
    finally:
        dashboard._RCA_REMEDIATION_LOCK.release()


def test_automatic_action_process_exit_retains_intent_and_blocks_replay(setup, tmp_path):
    import multiprocessing
    import os
    run = pending_run()
    setup.cfg.remediation.require_approval = False
    marker = tmp_path / "writes"
    def worker():
        agent = setup.agent()
        agent.require_approval = False
        def interrupt_after_mutation(command):
            marker.write_text(command)
            os._exit(29)
        agent._execute_command = interrupt_after_mutation
        asyncio.run(agent.remediate({}, 1, execute=lambda obj, plan:
            dashboard._execute_automatic_rca_plan(run["id"], obj, plan)))
    child = multiprocessing.get_context("fork").Process(target=worker)
    child.start()
    child.join(10)
    assert child.exitcode == 29
    assert marker.read_text() == PLAN["actions"][0]["command"]
    dashboard._state["rca_runs"].clear()
    dashboard._load_rca_history()
    record = dashboard._state["rca_runs"][run["id"]]["remediation_result"]
    assert [a["status"] for a in record["actions"]] == ["executing", "pending"]
    with pytest.raises(dashboard.HTTPException) as blocked:
        dashboard._execute_automatic_rca_plan(run["id"], setup.agent(), PLAN)
    assert blocked.value.status_code == 409
    assert asyncio.run(dashboard.rca_remediation_rollback(run["id"]))["error"] == "action_outcome_unknown"
    assert not setup.calls


def test_cluster_health_alone_leaves_business_unverified(setup):
    record = setup.agent().execute_plan(PLAN)
    assert record["action_completed"] and record["verification_scope"] == "cluster"
    assert record["business_recovered"] is None and record["status"] == "verification_pending"


def test_missing_undo_blocks_entire_plan_before_first_write(setup):
    plan=copy.deepcopy(PLAN)
    plan['actions'][1]['rollback_command']=''
    result=setup.agent().execute_plan(plan)
    assert result['status']=='failed'
    assert setup.calls==[]


def test_unknown_health_component_not_hidden_by_overall_healthy(setup):
    agent=setup.agent()
    agent._verify_health=lambda: {'overall_status':'healthy','checks':{'pods':{'status':'unknown'}}}
    result=agent.execute_plan(PLAN)
    assert result['status']=='verification_failed'
    assert result['requires_manual_review'] is True


def test_failed_forward_action_requires_reconciliation_before_undo(setup):
    agent=setup.agent()
    setup.failures.add(PLAN['actions'][1]['command'])
    result=agent.execute_plan(PLAN)
    assert result['status']=='failed'
    response=agent.rollback(result)
    assert response['error']=='action_outcome_unknown'
    assert len(setup.calls)==2


def test_reverification_refuses_unconfirmed_or_undone_actions(setup):
    run = pending_run()
    for record in ({}, {"status":"rolled_back", "action_completed":True, "actions":[{"status":"rolled_back"}]},
                   {"status":"verification_failed", "action_completed":True,
                    "actions":[{"status":"executed", "outcome_unknown":True}]}):
        run["remediation_result"] = record
        with pytest.raises(dashboard.HTTPException) as exc:
            dashboard._reverify_rca_remediation(run["id"])
        assert exc.value.status_code == 409
    assert not setup.calls


def test_reverification_preserves_original_and_requires_same_probe(setup, monkeypatch):
    import tools
    run = pending_run()
    cluster = "qa"
    run["cluster_id"] = setup.cfg.kubernetes.cluster_id = cluster
    target = {"cluster_id":cluster, "namespace":run["namespace"], "service":"catalogue", "uid":"uid"}
    probes = [{"cluster_id":cluster, "namespace":run["namespace"], "service":"catalogue", "url":"http://test/stations"}]
    setup.cfg.remediation.business_recovery_probes = probes
    receipt = dashboard.verification_contract(profiles=probes, cluster_id=cluster, namespace=run["namespace"], service="catalogue")
    receipt.update(recovered=False, verification_scope="infrastructure_and_business_http")
    run["remediation_result"] = {"status":"verification_failed", "business_recovered":False,
                                 "actions":[{"status":"executed"}], "action_completed":True,
                                 "service_verification":receipt, "verification_target":target}
    def registry(cfg, allow_write, isolated):
        assert isolated and not allow_write and not cfg.runtime.enable_self_healing
        return None
    monkeypatch.setattr(tools, "build_tool_registry", registry)
    monkeypatch.setattr(RemediationAgent, "verify_target_service", lambda self, t: {**receipt, "recovered":t == target})
    result = dashboard._reverify_rca_remediation(run["id"])
    assert result["latest_reverification"]["receipt"]["recovered"] is True
    assert result["service_verification"] == receipt and result["business_recovered"] is False
    probes[0]["url"] = "http://test/different"
    with pytest.raises(dashboard.HTTPException) as exc:
        dashboard._reverify_rca_remediation(run["id"])
    assert exc.value.status_code == 409
    assert not setup.calls



def test_standalone_automatic_call_respects_dry_run_policy(setup):
    setup.cfg.remediation.require_approval = False
    setup.cfg.remediation.dry_run = True
    result = asyncio.run(setup.agent().remediate({}, confidence=1))
    assert result["status"] == "pending_approval" and result["policy_message"]
    assert not setup.calls

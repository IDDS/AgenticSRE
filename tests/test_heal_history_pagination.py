from fastapi.testclient import TestClient
import web_app.app as dashboard


def test_recovery_filter_searches_all_history_before_paginating(monkeypatch):
    runs = [dict(id=f'dry-{i}', dry_run=True, status='dry_run') for i in range(12)]
    runs += [dict(id=f'real-{i}', dry_run=False, success=True,
                  verification={'recovered': True}) for i in range(23)]
    monkeypatch.setattr(dashboard, '_load_heal_runs', lambda: runs)
    client = TestClient(dashboard.app)
    seen = []
    offset = 0
    while offset is not None:
        result = client.get('/api/heal/runs', params={'filter': 'recovered', 'offset': offset, 'limit': 10}).json()
        assert result['total'] == 35
        assert result['filtered_total'] == 23
        assert result['summary']['verified_recovered'] == 23
        assert all(r['verification']['recovered'] for r in result['runs'])
        seen.extend(r['id'] for r in result['runs'])
        offset = result['next_offset']
    assert seen == [f'real-{i}' for i in range(23)]
    assert client.get('/api/heal/runs?filter=failed').json()['runs'] == []
    assert client.get('/api/heal/runs?offset=999').json()['runs'] == []
    assert client.get('/api/heal/runs?offset=-1').status_code == 422
    assert client.get('/api/heal/runs?filter=typo').status_code == 400


def test_historical_queries_are_not_recovery_outcomes(monkeypatch, tmp_path):
    monkeypatch.setattr(dashboard, '_HEAL_RUNS_FILE', tmp_path / 'runs.json')
    monkeypatch.setattr(dashboard, '_HEAL_ARTIFACT_DIR', tmp_path / 'artifacts')
    query = {'id':'observed', 'commands':['kubectl get endpoints api -n default -o wide'],
             'action_success':True, 'status':'failed', 'success':False, 'dry_run':False,
             'verification_target':{'service':'api'}, 'verification':{'recovered':False, 'status':'verified'}}
    dashboard._save_heal_run(query)
    client = TestClient(dashboard.app)
    result = client.get('/api/heal/runs').json()
    assert result['summary']['diagnostic_completed'] == 1 and result['summary']['failed'] == 0
    assert result['summary']['verified_unrecovered'] == result['summary']['succeeded'] == 0
    assert client.get('/api/heal/runs?filter=diagnostic').json()['filtered_total'] == 1
    assert result['runs'][0]['can_reverify'] is False
    assert client.get('/api/heal/runs?filter=unrecovered').json()['filtered_total'] == 0
    displayed = client.get('/api/heal/runs/observed').json()
    assert displayed['previous_verification'] == query['verification']
    assert displayed['status'] == 'diagnostic_completed' and displayed['verification']['recovered'] is None
    assert dashboard._load_heal_runs()[0] == query
    assert client.post('/api/heal/runs/observed/verify').status_code == 409
    assert not dashboard._diagnostic_only([*query['commands'], 'kubectl rollout restart deployment/api'])


def test_failed_readonly_command_does_not_run_recovery_probes(monkeypatch, tmp_path):
    cfg = dashboard._get_config()
    monkeypatch.setattr(cfg.remediation, 'enabled', True)
    monkeypatch.setattr(cfg.remediation, 'recommend_only', False)
    monkeypatch.setattr(dashboard, '_HEAL_RUNS_FILE', tmp_path / 'runs.json')
    monkeypatch.setattr(dashboard, '_HEAL_ARTIFACT_DIR', tmp_path / 'artifacts')
    def unexpected(**kwargs):
        raise AssertionError('diagnostic command launched recovery checks')
    monkeypatch.setattr(dashboard, '_verify_heal_recovery', unexpected)
    monkeypatch.setattr(dashboard, '_shell_sync', lambda *args: {'ok':False, 'executed':True,
                       'execution_failure_confirmed':True, 'stderr':'NotFound'})
    client = TestClient(dashboard.app)
    body = {'namespace':'default', 'service':'api', 'deployment':'api', 'approved':True, 'dry_run':False,
            'diagnosis':{'fault_type':'ServiceUnavailable','confidence':0.96,'root_cause':'no ready endpoints',
                         'root_cause_component':'api'}, 'commands':['kubectl get endpoints api -n default -o wide']}
    assert client.post('/api/heal/execute', json={**body, 'rollback_commands':['kubectl rollout restart deployment/api']}).status_code == 400
    response = client.post('/api/heal/execute', json=body)
    assert response.status_code == 200, response.text
    run = response.json()
    assert run['status'] == 'diagnostic_failed' and run['action_success'] is False
    assert run['verification']['recovered'] is None and run['recovery_history_record']['recorded'] is False
    assert client.get('/api/heal/runs?filter=unrecovered').json()['filtered_total'] == 0

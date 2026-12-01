const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('web_app/static/js/app.js', 'utf8');
function preview() {
    const panel = {};
    const label = {};
    const planner = {value: 'codex'};
    const runtime = {value: 'multi_agent'};
    const scope = {};
    const elements = {'rca-runtime-scope': scope, 'rca-codex-status': panel, 'rca-codex-status-text': label,
        'rca-planner': planner, 'rca-runtime': runtime};
    const pending = [];
    const ctx = vm.createContext({
        document: {getElementById: id => elements[id]},
        api: () => new Promise(resolve => pending.push(resolve)),
    });
    vm.runInContext(source.slice(source.indexOf('const codexPlannerErrors'), source.indexOf('function planningRunLabel')), ctx);
    vm.runInContext(source.slice(source.indexOf('let rcaPlannerStatusRequest'), source.indexOf('async function startRCA')), ctx);
    return {panel, label, scope, planner, runtime, pending, refresh: ctx.updateRCAPlannerStatus};
}

test('a stale Codex response cannot reopen the panel after switching engines', async () => {
    const p = preview();
    const first = p.refresh();
    p.planner.value = 'python';
    await p.refresh();
    p.pending.shift()({provider: 'platform'});
    await first;
    assert.equal(p.panel.hidden, true);
    assert.match(p.scope.textContent, /^Python/);
});

test('deployment default displays Codex status only when it selects Codex', async () => {
    const p = preview();
    p.planner.value = 'auto';
    for (const default_runtime of ['auto', 'codex']) {
        const request = p.refresh();
        p.pending.shift()({default_runtime, provider: 'dedicated', error: 'codex_credentials_missing'});
        await request;
        assert.equal(p.panel.hidden, default_runtime !== 'codex');
    }
    assert.match(p.label.textContent, /Codex 专用配置.*未配置 Codex 凭据/);
    p.runtime.value = 'workswarm';
    await p.refresh();
    assert.equal(p.panel.hidden, true);
    assert.equal(p.pending.length, 0);
});

test('stage preview keeps configured scope separate from observed receipts', async () => {
    const p = preview();
    p.planner.value = 'openjiuwen';
    await p.refresh();
    assert.match(p.scope.textContent, /openJiuwen 原生 Agent.*初始假设.*调查规划/);
    p.planner.value = 'auto';
    for (const engine of ['openjiuwen', 'python']) {
        const request = p.refresh();
        p.pending.shift()({default_runtime: 'auto', resolved_runtime: engine});
        await request;
        assert.match(p.scope.textContent, engine === 'python' ? /默认使用Python/ : /默认使用openJiuwen/);
    }
    const failed = p.refresh();
    p.pending.shift()(null);
    await failed;
    assert.match(p.scope.textContent, /暂未确定/);
    p.runtime.value = 'workswarm';
    await p.refresh();
    assert.match(p.scope.textContent, /WorkSwarm.*只读/);
});

test('planning receipts display the recorded reason for live and historical runs', () => {
    const context = vm.createContext({});
    vm.runInContext(source.slice(source.indexOf('const codexPlannerErrors'), source.indexOf('function renderRCAFinalResult')), context);
    const receipt = {runtime: 'codex', provider: 'platform', iteration: 1, status: 'fallback'};
    for (const [error, status] of Object.entries({
        codex_authentication_failed: '401', codex_payment_required: '402', codex_access_denied: '403',
        codex_rate_limited: '429', codex_provider_unavailable: '5xx', codex_execution_failed: 'Codex 调用失败',
    })) {
        const label = context.planningRunLabel({...receipt, error});
        assert.ok(label.includes('平台模型') && label.includes('使用备用计划') && label.includes(status));
    }
    assert.ok(context.planningRunLabel({...receipt, error: 'unknown'}).endsWith('使用备用计划'));
});

test('hypothesis receipts show observed runtime and keep legacy receipts unlabeled', () => {
    const ctx = vm.createContext({});
    vm.runInContext(source.slice(source.indexOf('function hypothesisRuntimeLabel'), source.indexOf('function renderLiveStrategy')), ctx);
    assert.equal(ctx.hypothesisRuntimeLabel({generation_method: 'llm'}), '');
    assert.match(ctx.hypothesisRuntimeLabel({runtime: 'openjiuwen', generation_method: 'llm'}), /openJiuwen 原生 Agent/);
    assert.match(ctx.hypothesisRuntimeLabel({runtime: 'rules'}), /本地规则/);
    assert.match(ctx.hypothesisRuntimeLabel({runtime: 'openjiuwen_unavailable', generation_method: 'generation_failed'}), /未能完成调用.*人工复核/);
});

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
    const elements = {'rca-codex-status': panel, 'rca-codex-status-text': label,
        'rca-planner': planner, 'rca-runtime': runtime};
    const pending = [];
    const ctx = vm.createContext({
        document: {getElementById: id => elements[id]},
        api: () => new Promise(resolve => pending.push(resolve)),
    });
    vm.runInContext(source.slice(source.indexOf('const codexPlannerErrors'), source.indexOf('function planningRunLabel')), ctx);
    vm.runInContext(source.slice(source.indexOf('let rcaPlannerStatusRequest'), source.indexOf('async function startRCA')), ctx);
    return {panel, label, planner, runtime, pending, refresh: ctx.updateRCAPlannerStatus};
}

test('a stale Codex response cannot reopen the panel after switching engines', async () => {
    const p = preview();
    const first = p.refresh();
    p.planner.value = 'python';
    await p.refresh();
    p.pending.shift()({provider: 'platform'});
    await first;
    assert.equal(p.panel.hidden, true);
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

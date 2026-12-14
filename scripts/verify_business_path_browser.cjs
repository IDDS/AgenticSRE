// Read-only replay of actual QA runs. Pass the origin followed by one or more run IDs.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

async function verify() {
    const [, , origin, ...ids] = process.argv;
    assert(origin && ids.length, 'Usage: node verify_business_path_browser.cjs URL RUN_ID ...');
    const out = process.env.SCREENSHOT_DIR;
    if (out) fs.mkdirSync(out, {recursive:true});
    const browser = await chromium.launch({args:['--no-sandbox']});
    try {
        const page = await browser.newPage();
        const errors = [];
        page.on('pageerror', e=>errors.push(e.name));
        await page.goto(new URL('/?view=rca',origin).href);
        for (const id of ids) {
            const reply = await page.request.get(new URL('/api/rca/' + encodeURIComponent(id),origin).href);
            assert.equal(reply.status(), 200);
            const run = await reply.json();
            const mode = run.diagnosis_runtime;
            const result = run.result;
            const payload = result.result?.result || result.result || result;
            const observed = payload.business_path_observation || result.business_path_observation;
            assert(observed, mode + ' has no business observation');
            assert(['unavailable','healthy','unknown'].includes(observed.status));
            const host = result.business_path_source === 'host_probe';
            if (host) {
                assert.equal(mode, 'workswarm');
                assert.equal(result.automation_gate.allowed, false);
                assert(result.missing_tools.includes('read_service'));
            }
            for (const width of [1440,390]) {
                await page.setViewportSize({width,height:900});
                await page.evaluate(([id,mode])=>openRCAHistoryRun(id,mode),[id,mode]);
                const card = page.locator('#rca-result-content .ws-business');
                await card.waitFor({timeout:6000});
                assert.equal(await card.count(),1);
                const text = await card.innerText();
                assert(text.includes(observed.service));
                assert.equal(await card.getAttribute('data-state'),observed.status);
                assert.equal(text.includes('平台独立探测'),host);
                assert(!text.includes('://'));
                if (observed.port_observation) {
                    assert(text.includes('实测转发端口 ' + observed.port_observation.target_port));
                    assert(text.includes('契约端口 ' + observed.port_observation.expected_target_port));
                }
                for (const sample of observed.primary?.observations || []) {
                    if (sample.status_code) assert(text.includes('HTTP ' + sample.status_code));
                    if (sample.assertions_passed === false) assert(text.includes('响应内容校验失败'));
                }
                await card.scrollIntoViewIfNeeded();
                assert(await card.evaluate(el=>el.scrollWidth<=el.clientWidth &&
                    el.getBoundingClientRect().right<=innerWidth && el.getBoundingClientRect().left>=0));
                if (out) await card.screenshot({path:path.join(out, id + '-' + width + '.png'),animations:'disabled'});
            }
            console.log(id,mode,observed.reason,host ? 'host' : 'runtime', 'both widths passed');
        }
        assert.deepEqual(errors,[]);
    } finally { await browser.close(); }
}
verify().catch(e=>{console.error(e);process.exitCode=1;});

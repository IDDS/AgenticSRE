// node scripts/verify_sources_browser.cjs URL [--disposable]
// The default run blocks mutations. Only use --disposable on a throwaway QA instance.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');

async function verify() {
    const target = new URL('/?view=sources', process.argv[2]);
    const disposable = process.argv.includes('--disposable');
    const out = process.env.SCREENSHOT_DIR;
    if (out) fs.mkdirSync(out, {recursive:true});
    const browser = await chromium.launch({args:['--no-sandbox']});
    try {
        for (const width of [1360, 390]) {
            const page = await browser.newPage({viewport:{width, height:width === 390 ? 810 : 1080}});
            page.setDefaultTimeout(37000);
            const errors = [];
            page.on('pageerror', e => errors.push(e.name));
            await page.route('**/api/**', route => {
                const request = route.request();
                if (request.method() === 'GET' || (disposable &&
                    ['/api/platform/config','/api/observability/cluster'].includes(new URL(request.url()).pathname))) {
                    return route.continue();
                }
                errors.push('unexpected write');
                return route.abort();
            });
            page.on('response', r => {
                if (r.url().includes('/api/observability/') && r.status() >= 400) errors.push(r.status());
            });
            const row = key => page.locator('[data-source="' + key + '"]');
            const dialog = page.locator('#source-dialog');
            const scope = page.locator('#source-scope');
            const screenshot = async name => {
                if (out) await page.screenshot({
                    path:path.join(out, name + '-' + width + '.png'),
                    fullPage:name === 'sources' && width > 600, animations:'disabled'
                });
            };
            await page.goto(target.href);
            await page.waitForSelector('#source-check-all:enabled');
            assert.equal(await page.locator('.source-row').count(),9);
            assert(await page.locator('[data-view="sources"]').evaluate(el=>el.getAttribute('aria-current') === 'page'));
            await page.waitForSelector('#source-ns option:nth-child(2)', {state:'attached'});
            const ns = await page.locator('#source-ns option').evaluateAll(list => list.map(o=>o.value).filter(Boolean));
            const choices = [...new Set([process.env.QA_NAMESPACE, ...ns].filter(n=>ns.includes(n)))];
            let found = false;
            for (const name of choices.slice(0, 5)) {
                await page.selectOption('#source-ns', name);
                await row('pods').locator('[data-check]').click();
                await page.waitForSelector('#source-check-all:enabled');
                if (await row('pods').locator('[data-state="data"]').count()) { found=true; break; }
            }
            assert(found, 'Choose a namespace with recent logs via QA_NAMESPACE');
            await page.click('#source-check-all');
            await page.waitForSelector('#source-check-all:enabled');
            for (const key of ['prometheus_url','pods','jaeger_url']) {
                assert.equal(await row(key).locator('.source-result').getAttribute('data-state'), 'data', key);
            }
            assert.equal(await page.locator('.source-result[data-state]').count(),9);
            assert(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth));
            console.log(width, await page.locator('#source-summary').innerText());
            await page.evaluate(()=>window.scrollTo({top:0,behavior:'instant'}));
            if (width > 600) {
                await page.waitForFunction(()=>{
                    const sidebar = document.querySelector('.sidebar');
                    return sidebar.clientWidth >= 200 && sidebar.scrollWidth <= sidebar.clientWidth;
                });
            }
            await screenshot('sources');
            await row('elasticsearch_url').locator('[data-edit]').click();
            assert(await dialog.evaluate(el=>el.matches(':modal') && el.getBoundingClientRect().width <= innerWidth));
            assert(await page.locator('#source-url').evaluate(el=>document.activeElement === el));
            await screenshot('editor');
            await page.keyboard.press('Escape');
            await dialog.waitFor({state:'hidden'});
            await scope.selectOption({index:1});
            assert.equal(await page.locator('.source-result[data-state]').count(), 0);
            if (disposable) {
                const save = async (key, url, method) => {
                    await row(key).locator('[data-edit]').click();
                    await page.fill('#source-url',url);
                    const received = page.waitForResponse(r=>r.request().method() === method && r.url().includes('/api/'));
                    await dialog.locator('[type=submit]').click();
                    assert.equal((await received).status(),200);
                    await dialog.waitFor({state:'hidden'});
                    await page.waitForSelector('#source-check-all:enabled');
                };
                const example = 'http://127.0.0.1:22035/unavailable-' + width;
                await save('elasticsearch_url',example,'PATCH');
                assert.equal(await row('elasticsearch_url').locator('.source-result').getAttribute('data-state'),'error');
                await page.reload();
                await page.waitForSelector('#source-check-all:enabled');
                await scope.selectOption({index:1});
                assert.equal(await row('elasticsearch_url').locator('code').innerText(), example);
                await save('elasticsearch_url','','PATCH');
                await scope.selectOption({index:0});
                const prom = await row('prometheus_url').locator('code').innerText();
                await save('prometheus_url', prom, 'PUT');
                assert.equal(await row('prometheus_url').locator('.source-result').getAttribute('data-state'),'data');
                await save('grafana_url',example,'PUT');
                await page.reload();
                await page.waitForSelector('#source-check-all:enabled');
                assert.equal(await row('grafana_url').locator('code').innerText(), example);
                await save('grafana_url','','PUT');
                console.log(width, 'global and cluster persistence, negative check and clear passed');
            }
            assert.deepEqual(errors, []);
            await page.close();
        }
    } finally { await browser.close(); }
}
verify().catch(error=>{console.error(error);process.exitCode=1;});

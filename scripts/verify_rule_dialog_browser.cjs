// node scripts/verify_rule_dialog_browser.cjs URL
// Pass --disposable only for an isolated instance. It creates and edits a candidate.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

async function verify() {
    const url = new URL('/?view=knowledge', process.argv[2]);
    const disposable = process.argv.includes('--disposable');
    const out = process.env.SCREENSHOT_DIR;
    if (out) fs.mkdirSync(out, {recursive: true});
    const browser = await chromium.launch({args: ['--no-sandbox']});
    try {
        for (const width of [1360, 390]) {
            const page = await browser.newPage({viewport: {width, height: width === 390 ? 730 : 880}});
            page.setDefaultTimeout(15000);
            const errors = [];
            const writes = [];
            let failNext = true;
            page.on('pageerror', e => errors.push(e.name));
            await page.route('**/api/**', async route => {
                const request = route.request();
                if (request.method() === 'GET') return route.continue();
                if (!disposable || !new URL(request.url()).pathname.startsWith('/api/knowledge/rules')) {
                    errors.push('unexpected write');
                    return route.abort();
                }
                writes.push(request.method());
                if (failNext) {
                    failNext = false;
                    return route.fulfill({status: 503, json: {detail: '模拟保存失败'}});
                }
                return route.continue();
            });
            await page.goto(url.href);
            const launch = page.locator('[aria-controls="rule-form"]');
            const dialog = page.locator('#rule-form');
            const name = dialog.getByLabel('规则名称');
            const save = dialog.getByRole('button', {name: '保存'});
            await launch.click();
            assert(await dialog.evaluate(d => d.matches(':modal')));
            assert(await name.evaluate(el => el === document.activeElement));
            assert.equal(await dialog.getByLabel('置信度', {exact: false}).inputValue(), '0.8');
            assert(await dialog.evaluate(d => d.scrollWidth <= d.clientWidth &&
                d.getBoundingClientRect().bottom <= innerHeight && d.getBoundingClientRect().top >= 0));
            if (out) await page.screenshot({path: path.join(out, 'rule-' + width + '.png')});
            const fields = dialog.locator('.rule-fields');
            assert(await fields.evaluate(el => {
                el.scrollTop = el.scrollHeight;
                const footer = el.parentElement.querySelector('.rule-dialog-actions');
                return el.getBoundingClientRect().bottom <= footer.getBoundingClientRect().top + 1 &&
                    el.querySelector('#rule-form-hint').getBoundingClientRect().bottom <= footer.getBoundingClientRect().top;
            }), 'Last field and hint must scroll fully above the footer');
            await fields.evaluate(el => el.scrollTop = 0);
            await name.fill('未保存的规则');
            await page.keyboard.press('Escape');
            await dialog.waitFor({state: 'hidden'});
            assert(await launch.evaluate(el => el === document.activeElement));
            await launch.click();
            assert.equal(await name.inputValue(), '');
            await dialog.getByRole('button', {name: '关闭'}).click();
            await launch.click();
            await save.click();
            assert(await dialog.isVisible());
            await dialog.getByLabel('条件').fill('   ');
            await dialog.getByLabel('结论').fill('检查关联工作负载');
            await save.click();
            await dialog.getByRole('alert').waitFor();
            await dialog.getByRole('button', {name: '取消'}).click();
            assert.deepEqual(writes, []);
            if (disposable) {
                const label = 'QA-' + width + '-' + Date.now();
                await launch.click();
                await name.fill(label);
                await dialog.getByLabel('条件').fill('Service 没有就绪端点 ' + label);
                await dialog.getByLabel('结论').fill('检查关联工作负载');
                await dialog.getByLabel('集群 ID').fill('qa');
                await dialog.getByLabel('命名空间').fill('sample');
                const confidence = dialog.getByLabel('置信度');
                await confidence.fill('1.1');
                await save.click();
                assert.deepEqual(writes, []);
                await confidence.fill('0.83');
                await save.click();
                await dialog.getByRole('alert').waitFor();
                assert.equal(await name.inputValue(), label);
                const submit = async method => {
                    const receipt = page.waitForResponse(r => r.request().method() === method &&
                        r.url().includes('/api/knowledge/rules'), {timeout: 35000});
                    await save.click();
                    const response = await receipt;
                    assert.equal(response.status(), 200);
                    assert.equal((await response.json()).rule_status, 'candidate');
                    await dialog.waitFor({state: 'hidden'});
                };
                await submit('POST');
                const row = page.locator('#kb-rules-body tr').filter({hasText: label});
                await row.getByRole('button', {name: '编辑'}).click();
                assert.equal(await name.inputValue(), label);
                assert.equal(await confidence.inputValue(), '0.83');
                await name.fill(label + '-edited');
                await submit('PUT');
                await row.filter({hasText: '-edited'}).waitFor();
                assert.deepEqual(writes, ['POST', 'POST', 'PUT']);
            }
            assert.deepEqual(errors, []);
            console.log(width, 'passed', disposable ? 'candidate create/update' : 'read-only');
            await page.close();
        }
    } finally {
        await browser.close();
    }
}

verify().catch(error => { console.error(error); process.exitCode = 1; });

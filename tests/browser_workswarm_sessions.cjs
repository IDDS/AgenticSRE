// Run with Node and Playwright against a remote acceptance Dashboard.
const assert = require('node:assert/strict');
const {chromium} = require('playwright');

async function verify(page, base) {
    const key = 'agenticsre.workswarm.sessions';
    const expired = '0'.repeat(32);
    const existing = '1'.repeat(32);
    const history = [
        {id: expired, target: 'default/expired'},
        {id: existing, target: 'default/kubernetes'}
    ];
    await page.goto(base, {waitUntil: 'domcontentloaded'});
    await page.evaluate(([key, history]) => sessionStorage.setItem(key, JSON.stringify(history)), [key, history]);
    await page.reload({waitUntil: 'domcontentloaded'});
    await page.locator('[data-view="workswarm"]').click();
    const status = page.locator('#ws-status');
    await status.filter({hasText: '已切换到新会话'}).waitFor();
    const chat = page.getByRole('region', {name: '诊断对话', exact: true});
    assert(await chat.getByText('选好服务后，发送第一条消息开始对话。').isVisible());
    assert(await chat.getByRole('textbox', {name: '消息', exact: true}).isVisible());
    const service = page.locator('#ws-services');
    await service.selectOption('default/kubernetes');
    assert.equal(await page.locator('#ws-form [name="namespace"]').inputValue(), 'default');
    await page.locator('#ws-all-services').click();
    await service.locator('optgroup[label="default"] option[value="default/kubernetes"]').waitFor({state: 'attached'});
    assert.equal(await page.locator('#ws-form [name="namespace"]').inputValue(), '');
    assert.equal(await page.locator('#ws-form [name="service"]').inputValue(), '');
    assert.equal(await page.locator('#ws-namespaces option').count(), await service.locator('optgroup').count());
    assert.deepEqual(await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)), key), history.slice(1));

    const sessionPath = '**/api/workswarm/sessions/' + existing;
    await page.route(sessionPath, route => route.fulfill({status: 503, json: {detail: '暂时不可用'}}));
    await page.locator('#ws-history').selectOption(existing);
    await status.filter({hasText: '暂时不可用'}).waitFor();
    assert(await page.locator('#ws-send').isDisabled());
    assert.deepEqual(await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)), key), history.slice(1));
    await page.unroute(sessionPath);
    await page.route(sessionPath, route => route.fulfill({json: {
        cluster_id: '', namespace: 'default', service: 'kubernetes', status: 'completed', turns: []
    }}));
    await page.locator('#ws-new').click();
    await page.locator('#ws-history').selectOption(existing);
    await status.filter({hasText: '已完成'}).waitFor();
    const question = '请核对本服务端点';
    await page.locator('#ws-question').fill(question);
    const requests = [];
    await page.route('**/api/workswarm/turn', route => {
        requests.push(route.request().postDataJSON());
        return route.fulfill({status: requests.length === 1 ? 404 : 422, json: {
            detail: requests.length === 1 ? '会话已过期' : [{loc: ['body', 'service']}]
        }});
    });
    await page.locator('#ws-send').click();
    await status.filter({hasText: '已切换到新会话'}).waitFor();
    assert.equal(await page.locator('#ws-question').inputValue(), question);
    assert.equal(await page.locator('#ws-form [name=service]').inputValue(), 'kubernetes');
    assert.equal(requests.length, 1);
    assert.equal(requests[0].session_id, existing);
    await page.locator('#ws-send').click();
    await status.filter({hasText: '请检查目标 Service'}).waitFor();
    assert(!('session_id' in requests[1]));
    assert.equal(requests[1].question, question);
    assert.equal(requests[1].namespace, 'default');
    assert.equal(requests[1].service, 'kubernetes');
}

(async () => {
    const browser = await chromium.launch({args: ['--no-sandbox']});
    try {
        await verify(await browser.newPage(), new URL(process.argv[2]).origin);
        console.log('Expired history, temporary read failure, expired follow-up and explicit retry passed.');
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });

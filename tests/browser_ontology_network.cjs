// Run with Node and Playwright against a Dashboard and an investigation with recorded relations and observations.
const assert = require('node:assert/strict');
const {chromium} = require('playwright');

async function verify(page, base, run, width) {
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(base, {waitUntil: 'domcontentloaded'});
    if (width < 769) await page.locator('#toggle-sidebar').click();
    await page.locator('#sidebar [data-view="ontology"]').click();
    const runMenu = page.locator('#og-run');
    await runMenu.locator('option').first().waitFor({state: 'attached'});
    if (await runMenu.inputValue() !== run) await runMenu.selectOption(run);
    const network = page.locator('#og-network'), canvas = page.locator('#og-network-canvas');
    const menu = page.getByLabel('选择网络节点或关系', {exact: true});
    const response = await page.evaluate(async id => {
        const path = '/api/rca/' + encodeURIComponent(id);
        const model = await (await fetch(path + '/ontology-graph')).json();
        return (await fetch(path + '/semantica-export?' + new URLSearchParams({revision: model.revision}))).json();
    }, run);
    const nodes = response.nodes, edges = response.edges;
    const pod = nodes.find(n => n.type === 'Pod'), obs = nodes.find(n => n.type === 'Observation');
    const edgeIndex = edges.findIndex(e => e.metadata?.evidence_ids?.length);
    assert(pod && obs && edgeIndex >= 0, 'The test requires a Pod, an observation and an evidenced relation');
    await menu.locator('option').filter({hasText: pod.content}).first().waitFor({state: 'attached'});
    assert.equal(await menu.locator('optgroup[label="节点"] option').count(), nodes.length);
    assert.equal(await menu.locator('optgroup[label="关系"] option').count(), edges.length);
    const getZoom = () => canvas.evaluate(el => el._cyreg.cy.zoom());
    const before = await getZoom();
    await page.getByRole('button', {name: '放大网络图'}).click();
    assert(await getZoom() > before);
    await page.getByRole('button', {name: '适应画布'}).click();
    await canvas.scrollIntoViewIfNeeded();
    // Click the actual rendered Pod; the graph uses a canvas, not DOM node elements.
    const point = await canvas.evaluate((el, id) => el._cyreg.cy.getElementById(id).renderedPosition(), pod.id);
    await canvas.click({position: point});
    assert.equal(await menu.inputValue(), pod.id);
    await page.getByRole('button', {name: '查看对象明细'}).click();
    await page.locator('#og-map h3').filter({hasText: pod.content}).waitFor();
    await menu.selectOption('link:' + edgeIndex);
    await page.getByRole('button', {name: '查看关系依据'}).click();
    await page.locator('#og-evidence .og-record').waitFor();
    const cited = await page.getByLabel('关系引用的观测').inputValue();
    assert(edges[edgeIndex].metadata.evidence_ids.includes(cited));
    await menu.selectOption(obs.id);
    await page.getByRole('button', {name: '查看原始观测'}).click();
    await page.locator('#og-evidence .og-record').waitFor();
    assert.equal(await page.getByLabel('关系引用的观测').inputValue(), obs.id);
    const toggle = page.getByLabel('显示观测', {exact: true});
    await toggle.uncheck();
    assert.equal(await menu.locator('optgroup[label="节点"] option').count(), nodes.filter(n => n.type !== 'Observation').length);
    assert.equal(await menu.locator('optgroup[label="关系"] option').count(), edges.filter(e => e.type !== 'observed_on').length);
    await toggle.check();
    await menu.selectOption(pod.id);
    await page.getByRole('button', {name: '适应画布'}).click();
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
    if (process.env.SCREENSHOT_DIR) await network.screenshot({path: process.env.SCREENSHOT_DIR + '/semantica-network-' + width + '.png'});
    await page.locator('#og-rca').click();
    await page.locator('#view-rca.active').waitFor();
    assert.deepEqual(errors, []);
    console.log(width, nodes.length, 'nodes,', edges.length, 'edges, graph selection, evidence, observation filter and RCA navigation passed');
}

(async () => {
    const [base, run] = process.argv.slice(2);
    const browser = await chromium.launch({args: ['--no-sandbox']});
    try {
        for (const width of [1440, 390]) {
            const page = await browser.newPage({viewport: {width, height: 900}});
            await verify(page, base, run, width);
            await page.close();
        }
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });

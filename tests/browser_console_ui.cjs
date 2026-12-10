// Run with Node and Playwright against a running acceptance Dashboard.
const assert = require('node:assert/strict');
const {chromium} = require('playwright');

async function checkNavigation(page, width) {
    const menu = page.locator('#toggle-sidebar');
    const sidebar = page.locator('#sidebar');
    const mobile = width <= 768;
    const views = await sidebar.locator('[data-view]').evaluateAll(items => items.map(item => item.dataset.view));
    const panels = await page.locator('.view[id^="view-"]').evaluateAll(items => items.map(item => item.id.slice(5)));
    assert.deepEqual([...views].sort(), panels.sort(), 'Each view must have one navigation entry');

    for (const view of views) {
        if (mobile) await menu.click();
        const entry = sidebar.locator('[data-view="' + view + '"]');
        const group = entry.locator('xpath=ancestor::details');
        if (await group.count() && !await group.evaluate(el => el.open)) await group.locator('summary').click();
        await entry.click();
        await page.locator('#view-' + view + '.active').waitFor();
        if (view === 'healcenter') {
            const card = page.locator('#heal-recipes .heal-recipe-card').filter({has: page.locator('strong').filter({hasText:/^TargetDown$/})});
            await card.waitFor({state:'attached'});
            assert(await page.getByText('结构校验通过', {exact:true}).isVisible());
            const group = card.locator('xpath=ancestor::details').last();
            if (!await group.evaluate(el => el.open)) await group.locator('summary').first().click();
            assert(await card.getByText('只读诊断', {exact:true}).isVisible());
            assert(await card.getByText('缺少逐条验证记录', {exact:true}).isVisible());
            const service = page.locator('#heal-recipes .heal-recipe-card').filter({has:page.locator('strong').filter({hasText:/^ServiceUnavailable$/})});
            assert(await service.getByText('4/4 个动作有 QA 实测', {exact:true}).isVisible());
            await service.locator('.heal-recipe-actions-fold > summary').click();
            for (const step of ['检查 Service Endpoints', '检查 Deployment 状态', '恢复 Deployment 至 1 个副本', '滚动重启 Deployment']) {
                const action = service.locator('.heal-recipe-action').filter({has:page.getByText(step, {exact:true})});
                const receipt = action.getByRole('link', {name:step + '的 QA 实测记录', exact:true});
                assert(await receipt.isVisible());
                const data = await (await page.request.get(new URL(await receipt.getAttribute('href'), page.url()).href)).json();
                assert.equal(data.recipe, 'ServiceUnavailable');
                assert.equal(data.action.step, step);
                assert.equal(data.outcome, 'passed');
                assert(await action.getByText(data.summary_zh, {exact:true}).isVisible());
            }
            if (width === 1440 && process.env.RECIPE_SCREENSHOT) {
                await service.evaluate(el => el.scrollIntoView({block:'start', behavior:'instant'}));
                await service.screenshot({path:process.env.RECIPE_SCREENSHOT});
            }
            const crash = page.locator('#heal-recipes .heal-recipe-card').filter({has:page.getByText('PodCrashLoop', {exact:true})});
            assert(await crash.getByText('2/2 个动作有 QA 实测', {exact:true}).isVisible());
            await crash.locator('.heal-recipe-actions-fold > summary').click();
            for (const link of await crash.getByRole('link').all()) {
                const response = await page.request.get(new URL(await link.getAttribute('href'), page.url()).href);
                assert.equal((await response.json()).recipe, 'PodCrashLoop');
            }
            assert.equal(await crash.getByRole('link').count(), 2);
            if (width === 1440 && process.env.CRASH_SCREENSHOT) await crash.screenshot({path:process.env.CRASH_SCREENSHOT});
            const image = page.locator('#heal-recipes .heal-recipe-card').filter({has:page.getByText('ImagePullError', {exact:true})});
            const images = image.locator('xpath=ancestor::details').last();
            if (!await images.evaluate(el => el.open)) await images.locator('summary').first().click();
            assert(await image.getByText('4/4 个动作有 QA 实测', {exact:true}).isVisible());
            await image.locator('.heal-recipe-actions-fold > summary').click();
            assert.equal(await image.getByRole('link').count(), 4);
            for (const link of await image.getByRole('link').all()) {
                const receipt = await (await page.request.get(new URL(await link.getAttribute('href'), page.url()).href)).json();
                assert.equal(receipt.recipe, 'ImagePullError');
                assert(await image.getByText(receipt.summary_zh, {exact:true}).isVisible());
            }
            if (width === 1440 && process.env.IMAGE_PULL_SCREENSHOT) await image.screenshot({path:process.env.IMAGE_PULL_SCREENSHOT});
            for (const fault_type of ['PodCrashLoop', 'ImagePullError']) {
                const request = {fault_type, namespace:'qa', deployment:'shop', pod:'shop-one'};
                const plan = await (await page.request.post(new URL('/api/heal/suggest', page.url()).href, {data:request})).json();
                await page.evaluate(({plan,request}) => openHealPlanModal(plan,request), {plan,request});
                const modal = page.locator('#heal-plan-modal');
                assert(await modal.isVisible());
                if (fault_type === 'ImagePullError') {
                    assert.match(await modal.locator('#heal-plan-output').innerText(), /仓库能提供该镜像后/);
                    const restart = plan.suggestions.find(s => s.command.startsWith('kubectl rollout restart '));
                    assert(restart && !restart.default_selected);
                }
                const defaults = plan.suggestions.filter(s => s.default_selected).map(s => s.command);
                assert.deepEqual(await page.evaluate(() => collectHealPlanActions().map(s => s.command)), defaults);
                assert(await page.locator('#heal-plan-select-all').evaluate(el => el.indeterminate));
                const undo = modal.locator('.heal-plan-action').filter({has:page.locator('.heal-plan-command', {hasText:'rollout undo'})});
                await undo.locator('input[type="checkbox"]').check();
                assert(await page.evaluate(() => collectHealPlanActions().some(s => s.command.includes('rollout undo'))));
                await page.evaluate(() => closeHealPlanModal());
            }
            const filter = page.locator('#heal-run-filter');
            const [filtered] = await Promise.all([
                page.waitForResponse(res => new URL(res.url()).pathname === '/api/heal/runs' &&
                    new URL(res.url()).searchParams.get('filter') === 'diagnostic'),
                filter.selectOption('diagnostic'),
            ]);
            assert.equal(filtered.status(), 200);
            assert.equal((await filtered.json()).filter, 'diagnostic');
            await page.waitForFunction(() => !document.querySelector('#heal-runs').textContent.includes('加载记录中'));
            // Exercise the actual history row renderer with a recovered run and
            // a failed run eligible for a read-only follow-up.
            const row = page.locator('#heal-runs .fault-exp-run');
            await page.evaluate(() => {
                const probe = codes => ({checks:[{type:'business_http', observations:codes.map(status_code => ({status_code}))}]});
                renderHealRuns([
                    {id:'verified', status:'succeeded', success:true, initial_verification:probe([502]), verification:probe([200,200,200])},
                    {id:'retryable', status:'failed', success:false, can_reverify:true, verification:probe([503])},
                    {id:'observed', status:'diagnostic_completed', success:true, verification:{reason:'diagnostic_only'}},
                ]);
            });
            assert(await row.first().getByText('首次 HTTP 502 · 最近复验 HTTP 200 / 200 / 200').count());
            assert.equal(await row.first().getByRole('button', {name:/重新验证/}).count(), 0);
            assert.equal(await row.nth(1).getByRole('button', {name:/重新验证/}).count(), 1);
            assert.equal(await row.nth(2).getByText('查询完成', {exact:true}).count(), 1);
            assert.equal(await row.nth(2).getByText('只读检查', {exact:true}).count(), 1);
            if (width === 1440 && process.env.KB_SCREENSHOT) await card.screenshot({path:process.env.KB_SCREENSHOT});
        }
        if (view === 'skillops') {
            await checkSkillContrast(page);
            await page.getByRole('button', {name: '运行调试', exact: true}).click();
            assert(await page.locator('#skill-domain').evaluate(el => el === document.activeElement));
        }
        if (view === 'alerts') {
            const filters = page.locator('#alert-source-filters');
            for (const name of ['集群', '级别', '时间']) {
                assert(await filters.getByRole('combobox', {name, exact: true}).isVisible());
            }
            const source = filters.locator('[data-source]:not([data-source="all"]):visible').first();
            if (await source.count()) {
                await source.click();
                assert.equal(await source.getAttribute('aria-pressed'), 'true');
                await filters.locator('[data-source="all"]').click();
                assert.equal(await source.getAttribute('aria-pressed'), 'false');
            }
        }
        assert.equal(await entry.getAttribute('aria-current'), 'page', view);
        assert.equal(new URL(page.url()).searchParams.get('view') || 'overview', view);
        assert((await page.locator('#view-title').innerText()).trim(), view);
        assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), view + ' horizontal overflow');
    }

    await menu.click();
    if (mobile) {
        await page.keyboard.press('Escape');
        assert(await menu.evaluate(el => el === document.activeElement));
    }
    assert(await sidebar.evaluate(el => el.inert));
    if (!mobile) {
        await menu.click();
        const alerts = sidebar.locator('[data-view="alerts"]');
        await alerts.focus();
        await page.keyboard.press('Enter');
        assert.equal(await alerts.getAttribute('aria-current'), 'page');
    }
    await page.locator('.console-home').click();
    await page.locator('#view-overview.active').waitFor();
    return views.length;
}

async function checkNativeLinks(page) {
    const sidebar = page.locator('#sidebar');
    const entries = await sidebar.locator('a[data-view]').evaluateAll(links =>
        links.map(link => [link.dataset.view, new URL(link.href).searchParams.get('view') || 'overview']));
    assert.equal(entries.length, 22);
    assert(entries.every(([view, destination]) => view === destination));
    const knowledge = sidebar.getByRole('link', {name: '故障知识库', exact: true});
    const documentHandle = await page.evaluateHandle(() => document);
    for (const gesture of [{modifiers: ['ControlOrMeta']}, {button: 'middle'}]) {
        const [newTab] = await Promise.all([page.context().waitForEvent('page'), knowledge.click(gesture)]);
        await newTab.locator('#view-knowledge.active').waitFor();
        assert.equal(new URL(newTab.url()).searchParams.get('view'), 'knowledge');
        assert(await page.locator('#view-overview.active').isVisible());
        await newTab.close();
    }
    await knowledge.click();
    await page.locator('#view-knowledge.active').waitFor();
    assert(await documentHandle.evaluate(original => original === document));
    await documentHandle.dispose();
    await page.locator('.console-home').click();
}

async function checkGroupedNavigation(page, width) {
    const mobile = width <= 768;
    const menu = page.locator('#toggle-sidebar');
    const sidebar = page.locator('#sidebar');
    const group = sidebar.locator('details[data-group="signals"]');
    if (mobile) await menu.click();
    if (await group.evaluate(el => el.open)) await group.locator('summary').click();
    await page.waitForFunction(() => !document.querySelector('[data-group="signals"]').open);
    await sidebar.locator('#workspace-find').click();
    const search = page.locator('#directory-query');
    await search.fill('日志与链路');
    const hits = page.locator('#directory-results button:visible');
    assert.equal(await hits.count(), 3);
    await search.press('ArrowDown');
    await page.keyboard.press('ArrowDown');
    assert(await hits.nth(1).evaluate(el => el === document.activeElement));
    await page.keyboard.press('ArrowUp');
    await page.keyboard.press('ArrowUp');
    assert(await search.evaluate(el => el === document.activeElement));
    await search.fill('Jaeger');
    await search.press('Enter');
    await page.locator('#view-traces.active').waitFor();
    assert(await group.evaluate(el => el.open));
    assert(await page.locator('#view-title').evaluate(el => el === document.activeElement));
    if (mobile) await menu.click();
    await group.locator('summary').click();
    await page.waitForFunction(() => sessionStorage.getItem('agenticsre.nav.signals') === null);
    const knowledge = sidebar.locator('[data-group="knowledge"]');
    await knowledge.locator('summary').click();
    await page.waitForFunction(() => sessionStorage.getItem('agenticsre.nav.knowledge') === 'closed');
    await page.reload({waitUntil: 'domcontentloaded'});
    await page.waitForFunction(() => !document.querySelector('[data-group="knowledge"]').open);
    if (mobile) {
        await menu.click();
        assert(await page.locator('main').evaluate(el => el.inert));
        await sidebar.getByRole('button', {name: '关闭导航'}).click();
        assert(await menu.evaluate(el => el === document.activeElement));
        assert(!await page.locator('main').evaluate(el => el.inert));
    }
    await page.locator('#view-traces.active').waitFor();
    assert.equal(new URL(page.url()).searchParams.get('view'), 'traces');
    await page.keyboard.press('Control+k');
    await search.fill('九问');
    await search.press('Enter');
    await page.locator('#view-workswarm.active').waitFor();
    const historyLength = await page.evaluate(() => window.history.length);
    await page.evaluate(() => switchView('workswarm'));
    assert.equal(await page.evaluate(() => window.history.length), historyLength);
    if (mobile) await menu.click();
    await page.goBack();
    await page.locator('#view-traces.active').waitFor();
    if (mobile) assert(await sidebar.evaluate(el => el.inert));
    await page.goForward();
    await page.locator('#view-workswarm.active').waitFor();
    await page.reload({waitUntil: 'domcontentloaded'});
    await page.locator('#view-workswarm.active').waitFor();
    assert.equal(await page.title(), 'openJiuwen WorkSwarm 诊断 · AgenticSRE');
    const link = new URL(page.url());
    link.searchParams.set('view', 'knowledge');
    link.searchParams.set('lang', 'zh');
    await page.goto(link.href);
    await page.locator('#view-knowledge.active').waitFor();
    assert.equal(await sidebar.locator('[aria-current="page"]').getAttribute('data-view'), 'knowledge');
    link.searchParams.set('view', 'unknown-page');
    await page.goto(link.href);
    await page.locator('#view-overview.active').waitFor();
    await page.waitForURL(url => url.search === '?lang=zh');

}

async function checkSkillContrast(page) {
    const selectors = ['.skillops-mode-note span', '.skillops-route-step strong', '.skill-form-grid label'];
    for (const selector of selectors) {
        const item = page.locator('#view-skillops ' + selector).first();
        const ratio = await item.evaluate(el => {
            const channels = color => color.match(/[\d.]+/g).map(Number);
            const luminance = rgb => rgb.slice(0, 3).reduce((sum, value, i) => {
                const c = value / 255;
                return sum + [0.2126, 0.7152, 0.0722][i] * (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
            }, 0);
            const foreground = luminance(channels(getComputedStyle(el).color));
            for (let parent = el; parent; parent = parent.parentElement) {
                const rgb = channels(getComputedStyle(parent).backgroundColor);
                if (rgb.length === 3 || rgb[3] === 1) {
                    const background = luminance(rgb);
                    return (Math.max(foreground, background) + 0.05) / (Math.min(foreground, background) + 0.05);
                }
            }
            throw new Error('No opaque surface for Skill text');
        });
        assert(ratio >= 4.5, selector + ' contrast ' + ratio.toFixed(2));
    }
}

async function checkRemediationHistory(page) {
    const id = 'browser-recovery-fixture';
    const run = {id, status:'completed', namespace:'shop', events:[{event:'diagnostic_strategy', iteration:1,
        decision:{metric_target:{namespace:'shop',service:'gateway',end:1796558400}}}],
        result:{status:'completed', root_cause:'恢复验证界面测试'}, remediation_result:{
            status:'verification_failed', action_completed:true, business_recovered:false, rollback_available:true,
            actions:[{description:'恢复副本', status:'executed'}],
            verification_target:{cluster_id:'qa', namespace:'shop', service:'gateway'},
            service_verification:{verification_level:'json_assertions', checks:[{ready_endpoints:2}, {type:'business_http', observations:[{status_code:503}]}]},
        }};
    await page.route('**/api/rca/' + id + '?*', route => route.fulfill({json:run}));
    await page.evaluate(id => openRCAHistoryRun(id), id);
    const panel = page.locator('#rca-remediation-section');
    const followup = page.locator('#rca-strategy-live').getByText(/指标补证 · shop\/gateway/);
    assert(await followup.isVisible());
    assert.match(await followup.textContent(), /2026.*P99/);
    for (const text of ['已执行 · 恢复副本','恢复验证未通过','qa / shop / gateway','就绪端点 · 2','探测失败（HTTP 503）']) {
        assert(await panel.getByText(text, {exact:false}).isVisible(), text);
    }
    assert(await panel.getByRole('button', {name:'回滚',exact:true}).isVisible());
    await page.route('**/api/rca/' + id + '/remediation/reverify', route => route.fulfill({json:{
        ...run.remediation_result, latest_reverification:{observed_at:1796558400,
            receipt:{verification_scope:'infrastructure_and_business_http', recovered:true}}}}));
    await panel.getByRole('button', {name:'仅复验业务'}).click();
    await panel.getByText(/最近一次只读业务复验 · 通过/).waitFor();
    assert(await panel.getByText(/执行时业务恢复 · 探测失败（HTTP 503）/).isVisible());
    if (process.env.RCA_SCREENSHOT) await panel.screenshot({path:process.env.RCA_SCREENSHOT});
    const policy = '当前策略仅允许生成建议';
    await page.route('**/api/rca/' + id + '/remediation/rollback', route =>
        route.fulfill({status:409, json:{detail:policy}}));
    await page.evaluate(() => {
        window.confirm = () => true;
        window.alert = message => { document.body.dataset.testRollbackError = message; };
    });
    await panel.getByRole('button', {name:'回滚',exact:true}).click();
    await page.waitForFunction(reason => document.body.dataset.testRollbackError?.includes(reason), policy);
    run.remediation_result = {status:'running', actions:[{description:'恢复副本',status:'executing'}]};
    await page.evaluate(id => openRCAHistoryRun(id), id);
    assert(await panel.getByText('执行结果待核对 · 恢复副本').isVisible());
    assert(await panel.getByText('业务恢复 · 未验证').isVisible());
    assert.equal(await panel.getByRole('button', {name:'回滚'}).count(), 0);
    delete run.remediation_result;
    run.events.push({event:'remediation',data:{status:'pending_approval',policy_message:policy, plan:{actions:[]}}});
    await page.evaluate(id => openRCAHistoryRun(id), id);
    assert(await panel.getByText(policy, {exact:true}).isVisible());
}

async function checkOverview(page) {
    const interval = page.getByLabel('自动刷新间隔');
    if (await interval.isVisible()) await interval.selectOption('0');
    const topology = page.waitForResponse(response => new URL(response.url()).pathname === '/api/cluster/topology' && response.ok());
    await page.locator('.topbar').getByRole('button', {name: '刷新', exact: true}).click();
    const {summary} = await (await topology).json();
    await page.waitForFunction(totals =>
        Number(document.querySelector('#stat-pods').textContent) === totals.total_pods &&
        Number(document.querySelector('#stat-deploys').textContent) === totals.total_deployments, summary);
    const namespaces = page.locator('#topo-ns-filter');
    const selection = namespaces.locator('option').nth(1);
    await selection.waitFor({state: 'attached'});
    await namespaces.selectOption(await selection.getAttribute('value'));
    const dependency = page.locator('[data-topo-view="dependency"]');
    await dependency.click();
    await page.locator('#topo-dependency-map.active').waitFor();
    await page.keyboard.press('Tab');
    assert(await namespaces.evaluate(el => el === document.activeElement && getComputedStyle(el).outlineStyle !== 'none'));
    await page.locator('[data-topo-view="nodes"]').click();
    await page.locator('#topo-node-map.active').waitFor();
    const loaded = await page.evaluate(async () => {
        await document.fonts.ready;
        return [...document.fonts].some(font => font.family.includes('Console Icons') && font.status === 'loaded');
    });
    assert(loaded, 'The bundled dashboard icon font must load');
}

(async () => {
    const root = new URL(process.argv[2]).origin;
    const browser = await chromium.launch({args: ['--no-sandbox']});
    try {
        for (const width of [1440, 1024, 768, 390, 320]) {
            const page = await browser.newPage({viewport: {width, height: 900}});
            const errors = [];
            page.on('pageerror', error => errors.push(error.message));
            await page.goto(root, {waitUntil: 'domcontentloaded'});
            if (width === 1440) await checkNativeLinks(page);
            const count = await checkNavigation(page, width);
            await checkGroupedNavigation(page, width);
            await checkOverview(page);
            if (width === 1440) await checkRemediationHistory(page);
            assert.deepEqual(errors, []);
            console.log(width, count, 'views, sidebar, focus, refresh, topology and icon font passed');
            await page.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });

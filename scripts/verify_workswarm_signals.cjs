// Run on a QA instance with a model, Kubernetes, Prometheus and Jaeger.
// Issues one real read-only WorkSwarm turn and checks both desktop and mobile layouts.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

async function verify() {
    const [, , origin, namespace, service] = process.argv;
    assert(origin && namespace && service, 'Usage: node verify_workswarm_signals.cjs URL NAMESPACE SERVICE');
    const browser = await chromium.launch({args:['--no-sandbox']});
    try {
        const page = await browser.newPage({viewport:{width:1440,height:1060}});
        const errors = [];
        page.on('pageerror', e=>errors.push(e.name));
        await page.goto(new URL('/?view=workswarm',origin).href);
        await page.waitForSelector('#ws-send:enabled');
        const value = namespace + '/' + service;
        await page.waitForFunction(value=>Array.from(document.querySelector('#ws-services').options).some(opt=>opt.value===value),value);
        await page.selectOption('#ws-services',value);
        await page.fill('#ws-question','只读检查服务、端点和后端 Pod。请调用 read_pods，说明返回的观测样本及局限，不执行变更。');
        const receipt = page.waitForResponse(r=>r.url().endsWith('/api/workswarm/turn') && r.request().method()==='POST');
        await page.click('#ws-send');
        const response = await receipt;
        assert.equal(response.status(),202);
        const id = (await response.json()).session_id;
        await page.waitForSelector('#ws-send:enabled',{timeout:230000});
        const data = await (await page.request.get(new URL('/api/workswarm/sessions/' + id,origin).href)).json();
        const turn = data.turns.at(-1);
        console.log('session', data.status, turn.evidence.map(row=>row.tool+' '+row.status),turn.error || '');
        assert(turn.answer && data.status==='completed');
        const samples = turn.evidence.find(item=>item.observation?.signals)?.observation.signals || [];
        console.log(samples.map(row=>[row.source,row.state,row.samples]));
        assert(samples.every(r=>r.namespace===namespace && r.service===service && r.is_causal_proof===false));
        for (const name of ['Kubernetes','Prometheus','Jaeger']) {
            assert(samples.some(row=>row.source===name && row.state==='data'), name);
        }
        const block=page.locator('#ws-turns .ws-signals').last();
        await block.waitFor();
        for(const width of [1440,390]) {
            await page.setViewportSize({width,height:width===390?850:1060});
            await block.evaluate(async el=>{
                const transcript=el.closest('.ws-transcript');
                await document.fonts.ready;
                await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
                await Promise.allSettled(document.getAnimations()
                    .filter(a=>a instanceof CSSTransition).map(a=>a.finished));
                transcript.scrollIntoView({block:'center',behavior:'instant'});
                transcript.scrollBy({top:el.getBoundingClientRect().top-transcript.getBoundingClientRect().top-6,behavior:'instant'});
            });
            console.log(width, await block.evaluate(el=>[el,el.closest('.ws-transcript')].map(node=>{
                const rect=node.getBoundingClientRect();
                return [rect.top,rect.bottom];
            })));
            assert(await block.evaluate(el=>{
                const box=el.getBoundingClientRect();
                const transcript=el.closest('.ws-transcript').getBoundingClientRect();
                return el.scrollWidth<=el.clientWidth && document.documentElement.scrollWidth<=innerWidth
                    && box.top>=Math.max(55,transcript.top) && box.bottom<=Math.min(innerHeight,transcript.bottom);
            }), 'The complete service evidence card must be visible at width ' + width);
            if (process.env.SCREENSHOT_DIR) {
                fs.mkdirSync(process.env.SCREENSHOT_DIR,{recursive:true});
                await page.screenshot({path:path.join(process.env.SCREENSHOT_DIR,'workswarm-'+width+'.png'),animations:'disabled'});
            }
        }
        assert.deepEqual(errors,[]);
    } finally { await browser.close(); }
}
verify().catch(e=>{console.error(e);process.exitCode=1;});

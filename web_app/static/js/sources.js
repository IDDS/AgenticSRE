// The server accepts a source key for checks, never an arbitrary test URL.
const sourceManager = (() => {
    const groups = [
        ['指标', 'ci-graph-up', [
            ['prometheus_url', 'Prometheus', '集群指标 · 支持 VictoriaMetrics 的兼容查询地址'],
            ['otel_prometheus_url', 'OTel Prometheus', '业务指标 · 请求量、延迟与错误率']
        ]],
        ['日志', 'ci-terminal', [
            ['pods', 'Kubernetes', '抽查所选命名空间中最多 3 个运行中的 Pod'],
            ['elasticsearch_url', 'Elasticsearch', '诊断日志 · filebeat-* 索引'],
            ['loki_url', 'Loki', '诊断按 namespace 和 service_name 匹配日志']
        ]],
        ['调用链', 'ci-bezier', [
            ['jaeger_url', 'Jaeger', '链路查询与诊断 · 抽查最多 3 个服务'],
            ['skywalking_url', 'SkyWalking', '链路查询 · GraphQL 服务'],
            ['tempo_url', 'Tempo', '诊断按服务名与命名空间匹配调用链']
        ]],
        ['可视化', 'ci-grid-1x2', [['grafana_url', 'Grafana', '仅检查面板服务的健康状态']]]
    ];
    const sources = groups.flatMap(([, , rows]) => rows);
    const labels = {data:'有数据', empty:'未采到数据', connected:'已连接', missing:'未配置', error:'检测失败', busy:'检测中'};
    const byId = id => document.getElementById('source-' + id);
    const scope = byId('scope'), dialog = byId('dialog'), list = byId('list');
    const request = (path, opts) => api('/api/' + path, {throwOnError:true, suppressErrorLog:true, cache:'no-store', ...opts});
    let scopes = [], current, editing, loading = false;
    const checks = new Set();

    function controls() {
        const busy = loading || checks.size > 0;
        byId('check-all').disabled = !current || busy;
        scope.disabled = !current || busy;
        byId('refresh').disabled = busy;
        list.querySelectorAll('button,select').forEach(b => b.disabled = busy);
    }

    function render() {
        current = scopes.find(s => s.id === scope.value);
        if (!current) return;
        byId('summary').textContent = current.id
            ? '此处仅检测本集群的绑定地址。未绑定的项目不会用全局数据代替检测。'
            : '检测读取当前配置，支持自动发现的服务会显示实际地址。结果仅展示统计信息。';
        list.innerHTML = groups.map(([title, icon, rows]) => {
            const entries = rows.map(([key, name, description]) => {
                const url = current.urls[key];
                const pod = key === 'pods';
                const automatic = !current.id && ['prometheus_url','otel_prometheus_url','jaeger_url','skywalking_url'].includes(key);
                const address = pod ? '使用集群连接' : url === null ? '地址已隐藏，请重新配置' :
                    url || (automatic ? '自动发现' : '未配置');
                return `<div class="source-row" data-source="${key}">
                    <div><strong>${name}</strong><small>${description}</small></div>
                    ${pod ? '<select class="select-sm" id="source-ns" aria-label="日志命名空间"><option value="">默认命名空间</option></select>' : '<code>' + escapeHtml(address) + '</code>'}
                    <div class="source-result" role="status"><b>${pod || automatic || url ? '待检测' : '未配置'}</b><small></small></div>
                    <div class="source-actions">
                        <button class="btn btn-sm" data-check aria-label="检测 ${name}">检测</button>
                        <button class="btn btn-sm" data-edit aria-label="配置 ${name}">${pod ? '集群' : '配置'}</button>
                    </div>
                </div>`;
            }).join('');
            return `<section class="source-group"><h3><span class="console-icon ${icon}" aria-hidden="true"></span>${title}</h3>${entries}</section>`;
        }).join('');
        const ns = byId('ns');
        ns.onchange = () => {
            const status = ns.closest('.source-row').querySelector('.source-result');
            delete status.dataset.state;
            status.querySelector('b').textContent = '待检测';
            status.querySelector('small').textContent = '';
            byId('summary').textContent = '日志范围已切换，请重新检测 Kubernetes。';
        };
        request('observability/namespaces?cluster_id=' + encodeURIComponent(current.id))
            .then(data => data.namespaces.forEach(name => ns.add(new Option(name, name))))
            .catch(() => ns.options[0].textContent = '仅默认范围 · 列表读取失败');
        controls();
    }

    async function load() {
        if (loading || checks.size || dialog.open) return;
        loading = true;
        controls();
        byId('summary').textContent = '正在读取数据源…';
        try {
            const data = await request('observability/sources');
            const selected = scope.value;
            scopes = data.scopes;
            scope.replaceChildren(...scopes.map(s => new Option(s.id && s.name !== s.id ? s.name + ' · ' + s.id : s.name, s.id)));
            if (scopes.some(s => s.id === selected)) scope.value = selected;
            render();
        } catch {
            current = null;
            list.replaceChildren();
            byId('summary').textContent = '无法读取配置，请刷新重试。';
        } finally {
            loading = false;
            controls();
        }
    }

    async function check(key) {
        const row = list.querySelector('[data-source="' + key + '"]');
        const status = row.querySelector('.source-result');
        const show = (state, detail) => {
            status.dataset.state = state;
            status.querySelector('b').textContent = labels[state];
            status.querySelector('small').textContent = detail;
        };
        checks.add(key);
        controls();
        show('busy', '');
        try {
            const query = new URLSearchParams({key, cluster_id:current.id});
            if (key === 'pods') query.set('namespace', byId('ns').value);
            const result = await request('observability/check?' + query);
            show(result.state, result.detail);
            const address = row.querySelector('code');
            if (address) address.textContent = result.discovered ? '自动发现 · ' + result.discovered : address.dataset.original;
        } catch (error) {
            show('error', error.status === 404 ? '集群不存在，请刷新' : '请求失败，请稍后重试');
        } finally {
            checks.delete(key);
            controls();
        }
    }

    async function run(keys) {
        byId('summary').textContent = '正在检测 ' + current.name + '…';
        await Promise.all(keys.map(key => {
            const address = list.querySelector('[data-source="' + key + '"] code');
            if (address) address.dataset.original ??= address.textContent;
            return check(key);
        }));
        const count = state => list.querySelectorAll('[data-state="' + state + '"]').length;
        byId('summary').textContent = current.name + ' · ' + new Date().toLocaleTimeString('zh-CN') +
            '　有数据 ' + count('data') + '　仅连接 ' + count('connected') + '　无样本 ' + count('empty') +
            '　失败 ' + count('error') + '　未配置 ' + count('missing');
    }

    list.addEventListener('click', event => {
        const button = event.target.closest('button');
        if (!button || button.disabled) return;
        const key = button.closest('[data-source]').dataset.source;
        if (button.hasAttribute('data-check')) return run([key]);
        if (key === 'pods') return loadFaultTargets().then(() => openFaultTargetManager());
        editing = key;
        const [, name, description] = sources.find(([id]) => id === key);
        byId('title').textContent = '配置 ' + name;
        byId('target').textContent = current.name + ' · ' + description;
        byId('help').textContent = current.id ? '留空将移除此集群的绑定。' : '留空将清除该地址。支持自动发现的服务会重新查找地址。';
        byId('url').value = current.urls[key] || '';
        byId('error').textContent = '';
        dialog.showModal();
    });
    dialog.oncancel = event => { if (dialog.hasAttribute('aria-busy')) event.preventDefault(); };
    byId('cancel').onclick = () => dialog.close();
    dialog.querySelector('form').onsubmit = async event => {
        event.preventDefault();
        if (dialog.hasAttribute('aria-busy')) return;
        const key = editing, url = byId('url').value.trim();
        const payload = current.id ? {cluster_id:current.id, revision:current.revision, key, url}
            : {base_revision:current.revision, observability:{[key]:url}};
        const inputs = dialog.querySelectorAll('input,button');
        dialog.setAttribute('aria-busy','true');
        inputs.forEach(el => el.disabled = true);
        byId('error').textContent = '';
        try {
            const data = await request(current.id ? 'observability/cluster' : 'platform/config', {
                method:current.id ? 'PATCH' : 'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)
            });
            current.revision = data.revision;
            current.urls[key] = url.replace(/\/+$/, '');
            if (!current.id && !state.configCenterDirty) state.loadedViews.configcenter = false;
        } catch (error) {
            byId('error').textContent = error.status === 409 ? '配置已变化，请取消后刷新再编辑。' :
                error.status === 400 ? error.message : '保存未确认，请刷新核对。';
            return;
        } finally {
            dialog.removeAttribute('aria-busy');
            inputs.forEach(el => el.disabled = false);
        }
        dialog.close();
        const address = list.querySelector('[data-source="' + key + '"] code');
        address.dataset.original = current.urls[key] || (!current.id && ['prometheus_url','otel_prometheus_url','jaeger_url','skywalking_url'].includes(key) ? '自动发现' : '未配置');
        address.textContent = address.dataset.original;
        showToast('已保存数据源配置');
        await run([key]);
    };
    scope.onchange = render;
    byId('refresh').onclick = load;
    byId('check-all').onclick = () => run(sources.map(([key]) => key));
    return {load};
})();

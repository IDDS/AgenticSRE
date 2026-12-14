const workSwarm = (() => {
    const byId = id => document.getElementById(id);
    const form = byId('ws-form');
    const history = byId('ws-history');
    const key = 'agenticsre.workswarm.sessions';
    const labels = {read_service: 'Service 配置', read_endpoints: 'EndpointSlice 就绪状态',
        read_pods: '后端 Pod', list_diagnostic_skills: '诊断 Skill 目录', run_diagnostic_skill: '诊断 Skill'};
    let recent = [];
    try { recent = JSON.parse(sessionStorage.getItem(key) || '[]'); } catch {}
    let selected = recent[0]?.id || '';
    let loadedSession = '';
    let ready = false;
    let busy = false;
    let timer;
    let toolNames = [], clusterTools = [];
    function businessSummary(observed, source) {
        if (!observed) return null;
        const reasons = {
            service_target_port_mismatch:'业务请求失败，对照后端正常，Service 转发端口偏离配置契约',
            service_path_failed_control_healthy:'业务请求失败，对照后端正常',
            business_probe_failed:'业务响应连续未通过',
            business_probe_passed:'业务响应连续通过',
            business_probe_unstable:'采样结果不一致',
            service_changed_during_sampling:'采样期间 Service 发生变更，结果待核验',
            service_identity_unavailable:'Service 身份无法核实，未发起业务请求',
            business_probe_unavailable:'探测连接不可用',
            invalid_profile:'请检查业务探测配置',
        };
        const describe = row => {
            if (!row.status_code) return '未取得响应';
            const verdict = row.assertions_passed === false ? '响应内容校验失败' :
                row.passed === true ? '通过' : row.passed === false ? '失败' : '待核验';
            return 'HTTP ' + row.status_code + ' · ' + verdict;
        };
        const block = node('section', '');
        block.className = 'rca-remediation ws-business';
        block.dataset.state = observed.status || 'unknown';
        block.setAttribute('aria-label', '业务路径核验');
        block.append(node('h4', '业务路径核验'), node('strong', reasons[observed.reason] || '业务探测缺少有效观测'));
        if (observed.service) block.append(node('small', ' · Service/' + observed.service));
        if (source === 'host_probe') block.append(node('p', '平台独立探测 · WorkSwarm 未读取此证据，需人工复核。'));
        for (const [label,probe] of [['业务入口',observed.primary],['对照后端',observed.control]]) {
            if (probe) block.append(node('p', label + ' · ' + (probe.observations || []).map(describe).join(' / ')));
        }
        const port = observed.port_observation;
        if (port) block.append(node('p', `Service 端口 ${port.service_port} · 实测转发端口 ${port.target_port} · 契约端口 ${port.expected_target_port}`));
        return block;
    }

    function signalSummary(rows) {
        if (!Array.isArray(rows) || !rows.length) return null;
        const block = node('section', '');
        block.className = 'ws-signals';
        block.setAttribute('aria-label', '服务观测样本');
        block.append(node('strong', '服务观测样本'));
        const states = {data:'有样本', empty:'无样本', unverified:'范围未确认', error:'采集失败'};
        for (const signal of rows) {
            const line = node('div', '');
            const minutes = signal.window_s ? ' · ' + signal.window_s / 60 + ' 分钟' : '';
            line.dataset.state = signal.state;
            line.append(node('b', signal.source), node('span', (states[signal.state] || '待确认') + minutes));
            line.append(node('small', (signal.pod ? signal.pod + ' · ' : '') + signal.summary));
            block.append(line);
        }
        block.append(node('small', '仅展示抽样统计。缺少样本时，服务健康状态仍需核实。'));
        return block;
    }

    function showTools() {
        const tools = form.elements.cluster_id.value.trim() ? clusterTools : toolNames;
        byId('ws-tools').textContent = tools.map(name => labels[name] || name).join('、');
    }
    function setCluster(select, id) {
        const value = id || '';
        if (value && !Array.from(select.options).some(option => option.value === value)) {
            const option = new Option(value + '（原诊断集群）', value);
            option.disabled = true;
            select.add(option);
        }
        select.value = value;
    }
    const catalogRequests = new WeakMap();
    async function loadClusters(select, status) {
        const revision = (catalogRequests.get(select) || 0) + 1;
        catalogRequests.set(select, revision);
        try {
            const response = await fetch('/api/clusters', {cache: 'no-store'});
            if (!response.ok) throw new Error();
            const {clusters} = await response.json();
            const options = clusters.filter(c => c.id).map(c => {
                const configured = Boolean(c.context?.trim() || c.kubeconfig_configured);
                const name = c.name || c.id;
                const label = !configured ? name + '（缺少 context 或 kubeconfig）' : name;
                const option = new Option(label, c.id);
                option.disabled = !configured;
                return option;
            });
            if (catalogRequests.get(select) !== revision) return;
            const current = select.value;
            select.replaceChildren(new Option('默认集群', ''), ...options);
            setCluster(select, current);
            status.textContent = '';
        } catch {
            if (catalogRequests.get(select) !== revision) return;
            const current = select.value;
            select.replaceChildren(new Option('默认集群', ''));
            setCluster(select, current);
            status.textContent = '集群目录读取失败，可使用默认集群或重新打开页面。';
        }
    }
    function servicePicker(picker, cluster, namespace, service, active, suggestions, clearScope) {
        const status = byId(picker.id + '-status');
        let revision = 0;
        let debounce;
        let catalogCluster;
        function updateScope() {
            if (clearScope) clearScope.hidden = !active() || !namespace.value.trim();
            if (suggestions && catalogCluster !== cluster.value) {
                suggestions.replaceChildren();
                catalogCluster = cluster.value;
            }
        }
        function reset() {
            ++revision;
            clearTimeout(debounce);
            updateScope();
            picker.replaceChildren(new Option('选择服务…', ''));
            picker.disabled = true;
            status.textContent = '';
        }
        async function refresh() {
            reset();
            if (!active()) return;
            const current = revision;
            const params = new URLSearchParams({cluster_id: cluster.value.trim(), namespace: namespace.value.trim()});
            status.textContent = '正在读取可选服务…';
            try {
                const data = await request('services?' + params);
                if (current !== revision || !active()) return;
                const groups = new Map();
                for (const row of data.services) {
                    if (!groups.has(row.namespace)) {
                        const group = document.createElement('optgroup');
                        group.label = row.namespace;
                        groups.set(row.namespace, group);
                    }
                    groups.get(row.namespace).append(new Option(row.name, row.namespace + '/' + row.name));
                }
                picker.append(...groups.values());
                if (suggestions && !params.get('namespace')) {
                    suggestions.replaceChildren(...Array.from(groups.keys(), name => new Option(name, name)));
                }
                picker.value = Array.from(picker.options).some(option => option.value === namespace.value + '/' + service.value)
                    ? namespace.value + '/' + service.value : '';
                picker.disabled = !data.services.length;
                const scope = params.get('namespace') || groups.size + ' 个命名空间';
                status.textContent = data.services.length ? scope + ' · ' + data.services.length + ' 个可选服务'
                    : '当前范围内没有 Service，可更换命名空间或集群。';
            } catch (error) {
                if (current !== revision || !active()) return;
                picker.add(new Option('重新读取服务列表', 'retry'));
                picker.disabled = false;
                status.textContent = error.message + '。可指定命名空间缩小范围，也可手动填写目标。';
            }
        }
        function scopeChanged() {
            if (!active()) return;
            reset();
            service.value = '';
            debounce = setTimeout(refresh, 300);
        }
        cluster.addEventListener('change', () => {
            if (!active()) return;
            namespace.value = '';
            scopeChanged();
        });
        namespace.addEventListener('input', scopeChanged);
        if (clearScope) clearScope.onclick = () => {
            namespace.value = service.value = '';
            refresh();
            namespace.focus();
        };
        service.addEventListener('input', () => { picker.value = ''; });
        picker.onchange = () => {
            if (picker.value === 'retry') { refresh(); return; }
            if (!picker.value) return;
            [namespace.value, service.value] = picker.value.split('/');
            updateScope();
        };
        reset();
        return {refresh, reset};
    }
    const picker = servicePicker(byId('ws-services'), form.elements.cluster_id, form.elements.namespace,
        form.elements.service, () => !selected && !busy, byId('ws-namespaces'), byId('ws-all-services'));
    const rcaPicker = servicePicker(byId('rca-ws-services'), byId('rca-ws-cluster'), byId('rca-ns'),
        byId('rca-ws-service'), () => byId('rca-runtime').value === 'workswarm');
    form.elements.cluster_id.addEventListener('change', showTools);
    function setStatus(text, state = '') {
        const badge = byId('ws-status');
        badge.textContent = text;
        badge.dataset.state = state;
    }
    function controls() {
        showTools();
        byId('ws-send').disabled = busy || !ready || Boolean(selected && loadedSession !== selected);
        const viewingSession = Boolean(selected && loadedSession === selected);
        const summary = byId('ws-active-target');
        summary.hidden = !viewingSession;
        byId('ws-target-fields').hidden = viewingSession;
        if (viewingSession) {
            const cluster = form.elements.cluster_id;
            const name = cluster.selectedOptions[0]?.textContent || cluster.value;
            summary.textContent = '诊断目标　' + name + ' / ' + form.elements.namespace.value + ' / ' + form.elements.service.value;
        }
        const locked = Boolean(selected) || busy;
        form.elements.cluster_id.disabled = locked;
        form.elements.namespace.readOnly = form.elements.service.readOnly = locked;
        if (busy || selected) picker.reset();
        byId('ws-new').disabled = history.disabled = busy;
    }
    function options() {
        history.replaceChildren(new Option('新会话', ''));
        for (const item of recent) history.add(new Option(item.target, item.id));
        history.value = selected;
    }
    function saveRecent() {
        try { sessionStorage.setItem(key, JSON.stringify(recent)); } catch {}
        options();
    }
    function expiredSession() {
        clearTimeout(timer);
        recent = recent.filter(item => item.id !== selected);
        selected = loadedSession = '';
        busy = false;
        saveRecent();
        byId('ws-turns').replaceChildren();
        setStatus('上次会话已过期，已切换到新会话', 'partial');
        controls();
        picker.refresh();
    }
    function node(tag, value) {
        const el = document.createElement(tag);
        el.textContent = value;
        return el;
    }
    async function request(path, init) {
        const response = await fetch('/api/workswarm/' + path, init);
        if (!response.ok) {
            const body = await response.json().catch(() => ({}));
            let message = typeof body.detail === 'string' ? body.detail : '请求失败（' + response.status + '）';
            if (response.status === 422 && Array.isArray(body.detail)) {
                const names = {namespace: '命名空间', service: '目标 Service', question: '诊断问题',
                    cluster_id: '诊断集群', session_id: '诊断会话'};
                const fields = body.detail.map(item => names[item.loc?.at(-1)]).filter(Boolean);
                if (fields.length) message = '请检查' + [...new Set(fields)].join('、') + '后重新发送';
            }
            const error = new Error(message);
            error.status = response.status;
            throw error;
        }
        return response.json();
    }
    function render(session) {
        setCluster(form.elements.cluster_id, session.cluster_id);
        form.elements.namespace.value = session.namespace;
        form.elements.service.value = session.service;
        const turns = byId('ws-turns');
        const transcript = turns.parentElement;
        const previousTop = transcript.scrollTop;
        const atEnd = transcript.scrollHeight - transcript.clientHeight - previousTop < 32;
        const expanded = new Set([...turns.querySelectorAll('details[open]')].map(el => el.dataset.call));
        turns.replaceChildren();
        for (const turn of session.turns) {
            const section = node('section', '');
            const user = node('div', '');
            user.className = 'ws-user-message';
            user.append(node('strong', '你'), node('p', turn.question));
            const reply = node('div', '');
            reply.className = 'ws-agent-message';
            reply.append(node('strong', 'WorkSwarm'));
            section.append(user, reply);
            if (!turn.answer && !turn.error && session.status === 'running' && turn === session.turns.at(-1)) {
                reply.append(node('p', '正在核对服务证据…'));
            }
            if (turn.answer) {
                const answer = node('div', '');
                answer.className = 'ws-answer';
                answer.innerHTML = renderSimpleMarkdown(turn.answer);
                reply.append(answer);
            }
            const evidence = node('div', '');
            evidence.className = 'ws-evidence';
            const path = businessSummary(turn.business_path_observation, turn.business_path_source);
            if (path) evidence.append(path);
            for (const item of turn.evidence) {
                const row = node('details', '');
                row.dataset.call = item.call_id;
                row.dataset.status = item.status;
                row.open = expanded.has(item.call_id);
                const status = {reading: '读取中', ok: '已读取', error: '读取失败'};
                row.append(node('summary', (labels[item.tool] || item.tool) + ' · ' + status[item.status]));
                row.append(node('small', item.tool + (item.skill_id ? ' · ' + item.skill_id : '')));
                const obs = item.observation;
                if (!path && obs?.business_path) evidence.append(businessSummary(obs.business_path));
                const signals = signalSummary(obs?.signals);
                if (signals) evidence.append(signals);
                if (item.tool === 'read_endpoints' && obs?.readiness) {
                    const counts = obs.readiness;
                    evidence.append(node('p', `端点记录 ${obs.endpoint_count} 条 · ready=true ${counts.true} · ready=false ${counts.false} · 未声明 ${counts.unspecified}`));
                    if (obs.truncated) evidence.append(node('p', `明细展示 ${obs.slices.length}/${obs.count} 个 EndpointSlice、${obs.shown_endpoint_count}/${obs.endpoint_count} 条端点记录。计数包含全部记录。`));
                }
                if (item.tool === 'read_pods' && obs?.truncated) {
                    evidence.append(node('p', `Pod 明细展示 ${obs.pods.length}/${obs.count} 个匹配对象。`));
                }
                if (item.status === 'error' && obs?.error) evidence.append(node('p', obs.error));
                if (item.observation) row.append(node('pre', JSON.stringify(item.observation, null, 2)));
                evidence.append(row);
            }
            if (evidence.childElementCount) reply.append(evidence);
            if (turn.missing_tools?.length) {
                reply.append(node('p', '本轮缺少证据 · ' + turn.missing_tools.map(name => labels[name] || name).join('、')));
            }
            if (turn.error) reply.append(node('p', turn.error));
            turns.append(section);
        }
        transcript.scrollTop = atEnd ? transcript.scrollHeight : previousTop;
        setStatus({running: '诊断中', completed: '已完成', partial: '证据不全', error: '诊断失败'}[session.status], session.status);
    }
    async function load(id) {
        clearTimeout(timer);
        if (!id) return;
        try {
            const data = await request('sessions/' + encodeURIComponent(id));
            if (selected !== id) return;
            if (loadedSession !== id && data.turns.length && form.elements.question.value === form.elements.question.defaultValue) {
                form.elements.question.value = '';
            }
            render(data);
            loadedSession = id;
            busy = data.status === 'running';
            if (busy) timer = setTimeout(() => load(id), 1500);
        } catch (error) {
            if (selected !== id) return;
            if (error.status === 404) {
                expiredSession();
                return;
            }
            setStatus(error.message, 'error');
            busy = false;
        }
        controls();
    }
    function select(id) {
        selected = id;
        loadedSession = '';
        clearTimeout(timer);
        byId('ws-turns').replaceChildren();
        form.reset();
        history.value = id;
        setStatus(id ? '加载中' : '待开始', id ? 'running' : '');
        busy = Boolean(id);
        controls();
        if (id) load(id);
        else picker.refresh();
    }
    byId('ws-new').onclick = () => select('');
    history.onchange = () => select(history.value);
    form.onsubmit = async event => {
        event.preventDefault();
        if (byId('ws-send').disabled) return;
        const body = Object.fromEntries(new FormData(form));
        body.cluster_id = form.elements.cluster_id.value;
        if (selected) body.session_id = selected;
        busy = true;
        controls();
        setStatus('正在提交', 'running');
        try {
            const data = await request('turn', {method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify(body)});
            selected = data.session_id;
            recent = [{id: selected, target: [body.cluster_id, body.namespace, body.service].filter(Boolean).join('/')},
                ...recent.filter(item => item.id !== selected)].slice(0, 20);
            saveRecent();
            if (form.elements.question.value === body.question) form.elements.question.value = '';
            await load(selected);
        } catch (error) {
            if (body.session_id && error.status === 404) {
                expiredSession();
                return;
            }
            busy = false;
            setStatus(error.message, 'error');
            controls();
            if (!selected) picker.refresh();
        }
    };
    return {
        businessSummary, signalSummary,
        setRCACluster(id) { setCluster(byId('rca-ws-cluster'), id); },
        refreshRCAServices() {
            loadClusters(byId('rca-ws-cluster'), byId('rca-ws-clusters-status'));
            return rcaPicker.refresh();
        },
        async open() {
            loadClusters(form.elements.cluster_id, byId('ws-clusters-status'));
            options();
            if (!selected) picker.refresh();
            try {
                const data = await request('capabilities');
                ready = data.available;
                byId('ws-runtime').textContent = ready ? '运行时已连接' : data.error;
                byId('ws-model').textContent = '模型 · ' + (data.model || '未配置');
                toolNames = data.tools || [];
                clusterTools = data.cluster_tools || [];
            } catch (error) {
                ready = false;
                byId('ws-runtime').textContent = error.message;
            }
            byId('ws-runtime').dataset.ready = String(ready);
            controls();
            if (selected) await load(selected);
        }
    };
})();

// Draw the same revision-pinned ContextGraph used by the Semantica export.
const ontologyNetwork = (() => {
    const field = name => document.getElementById('og-network-' + name);
    const colors = new Map(Object.entries({
        Pod: '#277f94', Service: '#396ac1', EndpointSlice: '#94712e', Node: '#496479',
        ReplicaSet: '#8061ac', Deployment: '#965581', Observation: '#b36539'
    }));
    const color = kind => colors.get(kind) || '#51856d';
    let library, activeKey, source, cy, objects, actions, partial, bound = false;

    function loadLibrary() {
        if (!library) library = new Promise((resolve, reject) => {
            const script = document.createElement('script');
            script.src = '/static/vendor/cytoscape-3.33.1/cytoscape.min.js';
            script.onload = () => resolve(window.cytoscape);
            script.onerror = () => {
                library = null;
                script.remove();
                reject(new Error('网络图组件加载失败，请重试。'));
            };
            document.head.append(script);
        });
        return library;
    }

    function neighborhood(m) {
        const nodes = new Map();
        for (const o of [m.focus, ...m.edges.map(e => e.neighbor)].filter(Boolean)) {
            nodes.set(o.id, {id: o.id, type: o.kind, content: o.name, properties: o});
        }
        return {nodes: [...nodes.values()], edges: m.edges.map(e => ({
            source: e.source_id, target: e.target_id, type: e.type,
            metadata: {assertions: e.assertions, evidence_ids: e.evidence_ids}
        }))};
    }

    function short(value, max) {
        return value.length > max ? value.slice(0, max - 6) + '…' + value.slice(-5) : value;
    }
    function nodeName(node) {
        return node.type === 'Observation' ? '观测 · ' + (node.properties.source || node.id) : node.type + ' / ' + node.content;
    }
    function describe(edge) {
        const predicate = edge.type === 'observed_on' ? '观测对象' : actions.relationLabel(edge.type);
        return nodeName(objects.get(edge.source)) + ' → ' + predicate + ' → ' + nodeName(objects.get(edge.target));
    }

    function inspect(item) {
        const panel = field('inspect');
        panel.replaceChildren();
        field('selection').value = item?.id() || '';
        if (!item) return;
        const raw = item.data('record');
        const title = document.createElement('strong');
        const link = document.createElement('button');
        link.className = 'btn btn-sm';
        link.type = 'button';
        if (item.isNode() && raw.type !== 'Observation') {
            title.textContent = nodeName(raw);
            link.textContent = '查看对象明细';
            link.onclick = () => actions.pick(raw.id);
        } else if (item.isNode() || raw.type === 'observed_on') {
            const observation = item.isNode() ? raw : objects.get(raw.source);
            title.textContent = observation.content || observation.id;
            link.textContent = '查看原始观测';
            link.onclick = () => actions.inspectObservation(observation.id);
        } else {
            title.textContent = describe(raw);
            link.textContent = '查看关系依据';
            link.onclick = () => actions.inspectRelation(raw, title.textContent);
        }
        panel.append(title, link);
    }

    function fit() {
        if (cy && cy.elements().length) cy.fit(cy.elements(), 24);
    }
    function zoom(factor) {
        if (cy) cy.zoom({level: cy.zoom() * factor, renderedPosition: {x: cy.width() / 2, y: cy.height() / 2}});
    }

    function bind() {
        if (bound) return;
        bound = true;
        field('in').onclick = () => zoom(1.3);
        field('out').onclick = () => zoom(1 / 1.3);
        field('fit').onclick = fit;
        field('observations').onchange = () => { if (source) draw(); };
        field('selection').onchange = event => {
            if (!cy) return;
            cy.elements(':selected').unselect();
            const selected = cy.getElementById(event.target.value);
            if (selected.length) {
                selected.select();
                cy.center(selected);
            } else inspect(null);
        };
    }

    const style = [
        {selector: 'node', style: {
            'background-color': 'data(color)', width: 34, height: 34, label: 'data(label)',
            'font-family': 'sans-serif', 'font-size': 13, 'font-weight': 600,
            'text-valign': 'bottom', 'text-margin-y': 4, color: '#19344a',
            'text-outline-width': 2, 'text-outline-color': '#f7fafc',
            'border-width': 2, 'border-color': '#fff'
        }},
        {selector: 'node.observation', style: {width: 22, height: 22, shape: 'diamond', 'font-size': 11}},
        {selector: 'edge', style: {
            'curve-style': 'bezier', width: 2, 'line-color': '#859bab', 'target-arrow-color': '#667f91',
            'target-arrow-shape': 'triangle', 'arrow-scale': 1.15, label: 'data(label)',
            'font-family': 'sans-serif', 'font-size': 11, color: '#344e64', 'text-rotation': 'autorotate',
            'text-background-color': '#f7fafc', 'text-background-opacity': 1, 'text-background-padding': 2
        }},
        {selector: 'edge.observed', style: {'line-style': 'dashed', 'line-color': '#bf947a', 'target-arrow-color': '#ac8067'}},
        {selector: 'node:selected', style: {'border-width': 4, 'border-color': '#163c56', 'underlay-color': '#6ca6b3', 'underlay-opacity': .22, 'underlay-padding': 5}},
        {selector: 'edge:selected', style: {width: 4, 'line-color': '#145577', 'target-arrow-color': '#145577', 'font-weight': 700}}
    ];

    // Place small, disconnected resource groups in separate cells. A radial spanning
    // tree only determines coordinates; Cytoscape still draws every original edge.
    function arrangeSmallGraph() {
        const components = cy.elements().components();
        if (!components.length) return;
        const width = cy.width(), height = cy.height();
        const columns = width < 500 ? 1 : Math.min(components.length, Math.max(1, Math.round(Math.sqrt(components.length * width / height))));
        const rows = Math.ceil(components.length / columns);
        components.forEach((component, index) => {
            const nodes = component.nodes().sort((a, b) => b.degree() - a.degree() || a.id().localeCompare(b.id()));
            const root = nodes.first(), children = new Map([[root.id(), []]]), queue = [root];
            for (const parent of queue) {
                for (const child of parent.neighborhood('node')) {
                    if (children.has(child.id())) continue;
                    children.set(child.id(), []);
                    children.get(parent.id()).push(child);
                    queue.push(child);
                }
            }
            const points = [];
            function place(node, level, start, end) {
                const angle = (start + end) / 2;
                points.push({node, x: level * Math.cos(angle), y: level * Math.sin(angle)});
                const next = children.get(node.id());
                if (!next.length) return;
                const step = (end - start) / next.length;
                next.forEach((child, i) => place(child, level + 1, start + step * i, start + step * (i + 1)));
            }
            place(root, 0, -.8, 2 * Math.PI - .8);
            const xs = points.map(p => p.x), ys = points.map(p => p.y);
            const minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys);
            const cellW = width / columns, cellH = height / rows;
            const centerX = cellW * (index % columns + .5), centerY = cellH * (Math.floor(index / columns) + .5);
            for (const point of points) {
                point.node.position({
                    x: centerX + (point.x - (minX + maxX) / 2) * Math.max(65, cellW - 128) / Math.max(1.4, maxX - minX),
                    y: centerY + (point.y - (minY + maxY) / 2) * Math.max(65, cellH - 86) / Math.max(1.4, maxY - minY)
                });
            }
        });
        fit();
    }

    function draw() {
        const wasSelected = cy?.elements(':selected').first().id();
        if (cy) cy.destroy();
        const includeObservations = field('observations').checked && !partial;
        const nodes = source.nodes.filter(n => includeObservations || n.type !== 'Observation');
        objects = new Map(nodes.map(n => [n.id, n]));
        const elements = [], menu = field('selection'), kinds = new Set();
        menu.replaceChildren(new Option('选择节点或关系…', ''));
        const groups = ['节点', '关系'].map(label => {
            const group = document.createElement('optgroup');
            group.label = label;
            menu.append(group);
            return group;
        });
        for (const node of nodes) {
            const observation = node.type === 'Observation';
            const label = observation ? short((node.properties.source || '观测').split(' · ')[0], 18) : short(node.content, 20);
            elements.push({data: {id: node.id, color: color(node.type), label, record: node}, classes: observation ? 'observation' : ''});
            groups[0].append(new Option(nodeName(node) + (observation ? ' · ' + node.id.slice(-8) : ''), node.id));
            kinds.add(node.type);
        }
        source.edges.forEach((edge, index) => {
            if (!objects.has(edge.source) || !objects.has(edge.target)) return;
            const observed = edge.type === 'observed_on', id = 'link:' + index;
            elements.push({data: {id, source: edge.source, target: edge.target,
                label: observed ? '观测对象' : actions.relationLabel(edge.type), record: edge}, classes: observed ? 'observed' : ''});
            groups[1].append(new Option(describe(edge), id));
        });
        field('legend').replaceChildren(...[...kinds].map(kind => {
            const label = document.createElement('span'), swatch = document.createElement('i');
            swatch.style.setProperty('--kind-color', color(kind));
            label.append(swatch, kind === 'Observation' ? '观测' : kind);
            return label;
        }));
        field('status').textContent = partial ? '调查规模较大，当前显示所选对象与本页直接关系。可在对象目录中切换。'
            : !nodes.length ? (source.nodes.length ? '当前仅包含观测，可勾选“显示观测”。' : '本次调查暂无可绘制的节点。') : '';
        field('observations').disabled = partial || !source.nodes.some(n => n.type === 'Observation');
        for (const name of ['in', 'out', 'fit', 'selection']) field(name).disabled = !nodes.length;
        cy = window.cytoscape({container: field('canvas'), elements, style, minZoom: .06, maxZoom: 4,
            layout: {name: nodes.length <= 18 ? 'preset' : 'cose', animate: false, padding: 24,
                nodeRepulsion: () => 12000, idealEdgeLength: () => 105, componentSpacing: 70,
                nodeDimensionsIncludeLabels: true, numIter: 440}, boxSelectionEnabled: false});
        if (nodes.length <= 18) arrangeSmallGraph();
        cy.on('select', 'node, edge', event => inspect(event.target));
        cy.on('tap', event => { if (event.target === cy) inspect(null); });
        const selection = wasSelected && cy.getElementById(wasSelected);
        if (selection?.length) selection.select();
        else inspect(null);
    }

    async function open(model, callbacks, focusSelection) {
        bind();
        actions = callbacks;
        const {counts} = model;
        const limited = counts.objects + counts.observations > 150 || counts.edges + counts.observations > 300;
        const key = JSON.stringify([model.run_id, model.revision, limited && model.focus?.id, limited && model.edge_offset]);
        if (key === activeKey && cy) {
            cy.resize();
            if (focusSelection && model.focus) {
                cy.elements(':selected').unselect();
                cy.getElementById(model.focus.id).select();
            }
            return;
        }
        if (cy) cy.destroy();
        cy = source = activeKey = null;
        for (const name of ['legend', 'selection', 'inspect']) field(name).replaceChildren();
        for (const name of ['in', 'out', 'fit', 'selection', 'observations']) field(name).disabled = true;
        field('status').textContent = '正在读取 Semantica 关系网络…';
        const url = '/api/rca/' + encodeURIComponent(model.run_id) + '/semantica-export?' + new URLSearchParams({revision: model.revision});
        const [, graph] = await Promise.all([loadLibrary(), limited ? neighborhood(model) : callbacks.read(url)]);
        if (!callbacks.current()) return;
        if (!limited && (graph.investigation?.revision !== model.revision || graph.investigation?.run_id !== model.run_id)) {
            throw Object.assign(new Error('网络图与当前调查版本不一致，请刷新图谱。'), {status: 409});
        }
        partial = limited;
        source = graph;
        draw();
        activeKey = key;
        if (model.focus) cy.getElementById(model.focus.id).select();
    }
    return {open};
})();

// 只按持久化标识建立关联。旧日志缺少标识时，保留独立记录，避免同名工具被误配。
const calls = new Set(["tool_call", "tool_start", "tool_result", "tool_error", "model_start", "model_call"]);
const problems = new Set(["error", "failed", "interrupted", "denied", "fallback", "blocked", "cancelled"]);

export function isProblem(event) {
    return problems.has(event.status) || (event.kind === "status" && problems.has(event.name));
}

export function groupEvents(events, tree) {
    const operations = new Map();
    const rows = [];
    for (const event of events) {
        const id = tree && event.span_id && !event.span_id.startsWith("job:") && calls.has(event.kind)
            ? event.kind.split("_")[0] + ":" + event.span_id : null;
        let row = id && operations.get(id);
        if (!row) {
            row = { first: event, events: [], children: [], depth: 0 };
            rows.push(row);
            if (id) operations.set(id, row);
        }
        row.events.push(event);
    }
    return rows;
}

function orderTree(rows, index) {
    const roots = [];
    for (const row of rows) {
        const { job_id, parent_span_id, span_id } = row.first;
        const job = job_id && index.get("job:" + job_id);
        const owner = index.get(span_id);
        // 同一执行项的状态事件归到执行开始处。辅助关系只作链接，不复制操作。
        const parent = owner && owner !== row ? owner : index.get(parent_span_id) || job;
        if (parent && parent !== row) parent.children.push(row);
        else roots.push(row);
    }
    const ordered = [];
    const visited = new Set();
    function visit(row, depth) {
        if (visited.has(row)) return;
        visited.add(row);
        row.depth = depth;
        ordered.push(row);
        for (const child of row.children) visit(child, depth + 1);
    }
    for (const root of roots) visit(root, 0);
    // 即使旧数据存在环或父操作未采集，也保留全部可见记录。
    for (const row of rows) visit(row, 0);
    return ordered;
}

export function traceRows(events, { tree, debug, actor }) {
    const rows = groupEvents(events, tree);
    const index = new Map();
    for (const row of rows) {
        const event = row.first;
        if (event.span_id && !index.has(event.span_id)) {
            index.set(event.span_id, row);
        }
    }
    const visible = rows.filter(({ first, events }) => {
        if (actor && first.actor !== actor && !(first.kind.startsWith("assistance_") && first.name === actor)) {
            return false;
        }
        if (debug || events.some(isProblem)) return true;
        return !["model_start", "model_call", "tool_start"].includes(first.kind);
    });
    const included = new Set(visible);
    const parents = new Map([...index].filter(([, row]) => included.has(row)));
    for (const row of visible) {
        const references = new Set(row.events.flatMap(event =>
            [event.parent_span_id, ...(event.links || [])].filter(Boolean)));
        row.references = [...references].map(id => {
            const source = index.get(id)?.first;
            return source ? `#${source.seq} · ${source.actor}` : id;
        });
    }
    return tree ? orderTree(visible, parents) : visible;
}

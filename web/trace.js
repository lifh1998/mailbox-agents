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
            ? JSON.stringify([event.trace_id, event.job_id, event.kind.split("_")[0], event.span_id]) : null;
        let row = id && operations.get(id);
        if (!row) {
            row = { first: event, events: [], depth: 0 };
            rows.push(row);
            if (id) operations.set(id, row);
        }
        row.events.push(event);
    }
    return tree ? combineRetries(rows) : rows;
}

// 老版本的无状态判断会在同轮输出被拒后，记录紧接着的下一次结构化尝试。
// 普通 ReAct 的多轮模型调用、同名工具以及跨断点的调用不能按名字合并。
function followsRetry(previous, next) {
    if (!previous || previous.kind !== "model_call" || previous.status !== "failed"
        || previous.seq >= next.seq || !previous.span_id || previous.span_id === next.span_id
        || previous.trace_id !== next.trace_id || previous.actor !== next.actor
        || previous.job_id !== next.job_id || previous.name !== next.name
        || previous.turn_id !== next.turn_id || previous.attempt !== next.attempt) return false;
    const attrs = next.attributes;
    if (attrs?.retry_of) return previous.span_id === attrs.retry_of;
    const prior = previous.attributes;
    return next.name === "分工决策" && next.job_id && next.turn_id && next.attempt != null
        && prior?.error_type === "ValidationError" && prior.model && prior.model === attrs?.model
        && Number.isInteger(prior.round) && attrs.round === prior.round + 1;
}

function combineRetries(rows) {
    const combined = [];
    const owners = new Map();
    const latest = new Map();
    for (const row of rows) {
        const e = row.first;
        if (e.kind === "model_start" && e.span_id) {
            const prior = e.attributes?.retry_of ? owners.get(e.attributes.retry_of) : latest.get(e.job_id);
            if (followsRetry(prior?.events.at(-1), e)) {
                prior.attempts ??= [prior.events.slice()];
                prior.attempts.push(row.events);
                prior.events.push(...row.events);
                owners.set(e.span_id, prior);
                continue;
            }
            owners.set(e.span_id, row);
        }
        latest.set(e.job_id, row);
        combined.push(row);
    }
    return combined;
}

export function retryLabel(row) {
    if (!row.attempts) return "";
    const last = row.events.at(-1);
    if (last.kind === "model_start") return "正在重试";
    return last.status === "succeeded" ? "重试后成功" : "重试未通过";
}

const actions = new Map([
    ["delegate", "委派专家"], ["direct", "直接处理"], ["clarify", "向用户澄清"],
    ["compress_context", "压缩上下文"],
]);

export function stageName(event) {
    return event.name === "分工决策" ? "首步决策" : event.name;
}

export function modelLabel(row) {
    const name = stageName(row.first);
    const last = row.events.at(-1);
    const action = actions.get(last.attributes?.action);
    if (name === "首步决策") return action ? name + " · " + action : name;
    return name || "模型调用";
}

export function localRound(row) {
    const end = row.events.at(-1);
    return end.kind === "model_call" && end.status === "succeeded" && end.name === "执行回复"
        && end.attributes?.usage_reported === false;
}

// 以首次领取时的上下游关系构造分支。恢复复用原工作项，收信与复用的多上游只作为关联。
export function branchRows(events, rows) {
    const groups = new Map();
    const leader = events.find(e => e.kind === "start" && e.name === "message")?.actor;
    for (const event of events) {
        if (!event.job_id) continue;
        if (event.kind === "start" && !groups.has(event.job_id)) {
            groups.set(event.job_id, { id: event.job_id, start: event, seq: event.seq, items: [] });
        }
        const group = groups.get(event.job_id);
        if (group && ["start", "status", "pause", "resume"].includes(event.kind)) group.last = event;
    }
    const roots = [];
    for (const row of rows) {
        const group = groups.get(row.first.job_id);
        (group?.items || roots).push({ seq: row.first.seq, row });
    }
    for (const group of groups.values()) {
        const e = group.start;
        const returning = e.name === "inbox" && e.actor === leader;
        group.role = e.name === "assistance" ? "helper" : e.name === "inbox" && !returning ? "expert" : "leader";
        group.title = returning ? "接收回信" : ({
            message: "处理请求", inbox: "执行分工", assistance: "只读协助", summary: "汇总答复",
            answer: "继续处理", decision: "处理审批",
        })[e.name] || "执行任务";
        const parent = e.parent_span_id?.startsWith("job:") && groups.get(e.parent_span_id.slice(4));
        // Leader 可能一次接收多封信，不把汇总归到其中某一位专家名下。
        // 父执行必须先于子执行开始，损坏的引用无法形成环。
        if (parent && parent.seq < group.seq && !returning) group.parent = parent;
        (group.parent?.items || roots).push(group);
    }
    const ordered = [];
    function visit(items, branch, depth) {
        for (const item of items.sort((a, b) => a.seq - b.seq)) {
            if (!item.row) {
                visit(item.items, item, depth + 1);
                continue;
            }
            const row = item.row;
            row.branch = branch;
            row.depth = branch && row.first !== branch.start ? depth + 1 : depth;
            ordered.push(row);
        }
    }
    visit(roots, null, 0);
    for (const group of groups.values()) delete group.items;
    return ordered;
}

export function traceRows(events, { tree, debug, actor }) {
    const rows = groupEvents(events, tree);
    const index = new Map();
    for (const row of rows) {
        for (const event of row.events) {
            if (event.span_id && (!index.has(event.span_id) || event.kind === "start")) {
                index.set(event.span_id, row);
            }
        }
    }
    const visible = rows.filter(({ first, events }) => {
        if (actor && first.actor !== actor && !(first.kind.startsWith("assistance_") && first.name === actor)) {
            return false;
        }
        if (debug || events.some(isProblem)) return true;
        if (first.kind === "model_call" && (stageName(first) === "首步决策" || first.attributes?.retry_of)) return true;
        if (tree && first.kind === "model_start" && stageName(first) === "首步决策") return true;
        return !["model_start", "model_call", "tool_start"].includes(first.kind);
    });
    for (const row of visible) {
        const references = new Set(row.events.flatMap(event =>
            [event.parent_span_id, ...(event.links || [])].filter(Boolean)));
        row.references = [...references].map(id => {
            const source = index.get(id)?.first;
            return source ? `#${source.seq} · ${source.actor}` : id;
        });
    }
    return tree ? branchRows(events, visible) : visible;
}

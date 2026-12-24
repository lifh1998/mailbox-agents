import { branchRows, groupEvents, isProblem, localRound, modelLabel, retryLabel } from "./rows.js";
import { attemptDetails, eventDetails, eventNames } from "./entry.js";
import { branchView } from "./branches.js";
import { modeName, phases, planView } from "../jobs/modes.js";
import { asksRequester } from "../jobs/assistance.js";

// 已经有投递记录时，只展示这次交接的实际内容。失败的工具仍保留独立详情。
const handoffs = new Map([
    ["ask_expert", ["assignment"]], ["ask_requester", ["report"]],
    // 旧版正式回信通过工具发出，回放时依然隐藏已完成交付的包装记录。
    ["report_to_leader", ["report"]], ["ask_leader", ["report"]],
    ["request_assistance", ["assistance_request", "assistance_reuse"]],
]);
const housekeeping = new Set(["request", "start", "status", "finish"]);
const inFlight = new Set(["model_start", "tool_start", "tool_call"]);

function steps(events, { leader, finalText, liveText }) {
    const latest = new Map(events.map(e => [e.job_id + ":" + e.kind, e.seq]));
    const lastRead = events.findLast(e => e.kind === "mail_received" && e.actor === leader)?.seq ?? 0;
    // 最终答复可能跨多个文本块。只排除末尾已在对话中呈现的正文，保留专家或较早轮次的同文输出。
    const answer = (finalText || liveText || "").trim();
    const shown = new Set();
    let remaining = answer;
    for (let i = events.length - 1; remaining && i >= 0; i--) {
        const e = events[i];
        if (e.kind !== "text" || e.actor !== leader) continue;
        const text = e.content.trim();
        if (!text || !remaining.endsWith(text)) break;
        shown.add(e.seq);
        remaining = remaining.slice(0, -text.length).trimEnd();
    }
    if (remaining) shown.clear();
    const rows = groupEvents(events, true).filter(row => {
        const { first, events: parts } = row;
        if (parts.some(isProblem)) return first.kind !== "finish";
        if (housekeeping.has(first.kind) || shown.has(first.seq)) return false;
        // SDK 的外层轮次可能只承载路由。无用量的通用轮次保留在调试日志，避免重复计时。
        if (localRound(row)) return false;
        if (first.kind.startsWith("tool_") && handoffs.get(first.name)?.some(
            kind => latest.has(first.job_id + ":" + kind),
        )) return false;
        return true;
    });
    for (const row of rows) {
        const e = row.first;
        row.waiting = (e.kind === "mail_wait" && e.seq > lastRead)
            || (e.kind === "pause" && e.seq > (latest.get(e.job_id + ":resume") ?? 0));
    }
    return branchRows(events, rows);
}

function title(e) {
    switch (e.kind) {
        case "assignment": return "分派给 " + e.name;
        case "report": return "向 " + e.name + (asksRequester(e) ? " 追问" : " 回信");
        case "assistance_request": return "请 " + e.name + " 协助";
        case "assistance_reuse": return "复用 " + e.name + " 的协助";
        case "assistance_result": return asksRequester(e)
            ? `${e.name} 向 ${e.actor} 追问` : "收到 " + e.name + " 的协助结果";
        case "mode": return "选择 " + (modeName({ mode: e.content }) || e.content) + " 模式";
        case "plan": return "更新计划 · " + (phases[e.name] || e.name);
        case "model_start":
        case "model_call": return e.name || "模型调用";
        case "tool_call":
        case "tool_start":
        case "tool_result":
        case "tool_error":
            if (e.name === "ask_requester") return "向请求方追问";
            return e.name === "ask_user" ? "向用户提问" : "调用 " + (e.name || "工具");
        case "pause": return e.content;
        case "decision": return e.content + "操作";
        case "text": return "阶段输出";
        case "status": return "执行异常";
        default: return eventNames[e.kind] || e.kind;
    }
}

function tag(name, style, text = "") {
    const node = document.createElement(name);
    node.className = style;
    node.textContent = text;
    return node;
}

function detailNodes(event) {
    if (event.kind === "plan") {
        try { return [planView(JSON.parse(event.content))]; }
        catch { /* 旧版计划保留可见原文。 */ }
    }
    let { text } = eventDetails(event, {});
    if (event.kind === "tool_result" && event.status && text.startsWith(event.status + "\n")) {
        text = text.slice(event.status.length + 1);
    }
    const nodes = [];
    if (event.kind === "tool_call" || event.kind === "tool_result") {
        nodes.push(tag("span", "step-detail-label", event.kind === "tool_call" ? "调用参数" : "返回结果"));
        try { text = JSON.stringify(JSON.parse(text), null, 2); }
        catch { /* 非 JSON 结果按原文展示。 */ }
    }
    nodes.push(tag("pre", "step-content", text));
    return nodes;
}

function makeStep(event) {
    const node = tag("details", "run-step");
    node.dataset.kind = event.kind;
    node.dataset.seq = String(event.seq);
    const header = tag("summary", "step-head");
    const label = tag("span", "step-label");
    const hint = tag("span", "step-hint");
    const meta = tag("span", "step-meta");
    const detail = tag("div", "step-detail");
    const actor = tag("span", "step-actor", [event.actor, event.step_id].filter(Boolean).join(" · "));
    const name = tag("span", "step-title", title(event));
    label.append(actor, name, hint);
    header.append(tag("span", "step-dot"), label, meta);
    node.append(header, detail);
    return { node, actor, name, hint, meta, detail };
}

function updateStep(item, row, finished) {
    const last = row.events.at(-1);
    item.actor.hidden = row.branch?.start.actor === row.first.actor;
    if (item.last === last && item.finished === finished && item.waiting === row.waiting) return;
    item.last = last;
    item.finished = finished;
    item.waiting = row.waiting;
    const failed = row.attempts ? isProblem(last) : row.events.some(isProblem);
    const pending = inFlight.has(last.kind) && Boolean(last.span_id);
    let state = "done";
    if (failed) state = "error";
    else if (row.attempts && last.status === "succeeded") state = "recovered";
    else if (row.waiting && !finished) state = "waiting";
    else if (pending) state = finished ? "unknown" : "running";
    item.node.dataset.state = state;
    const ms = last.duration_ms;
    const timing = Number.isFinite(ms) ? (ms >= 1000 ? (ms / 1000).toFixed(1) + " 秒" : Math.round(ms) + " ms") : "";
    if (row.first.kind.startsWith("model_")) item.name.textContent = modelLabel(row);
    item.meta.textContent = retryLabel(row) ||
        { error: "异常", running: "进行中", waiting: "等待中", unknown: "未记录结果", done: timing }[state];
    if (row.attempts) {
        item.detail.replaceChildren(attemptDetails(row));
        return;
    }
    item.hint.textContent = ["assignment", "report", "text", "answer", "mail_received", "assistance_request"].includes(last.kind)
        ? last.content.slice(0, 90).replace(/\s+/g, " ") : "";
    const parts = row.events.filter(e => e.kind !== "tool_start" && e.kind !== "model_start");
    if (!parts.length) parts.push(last);
    item.detail.replaceChildren(...parts.flatMap(detailNodes));
}

// 只替换变化步骤的内容，保持 details、summary 和用户当前键盘焦点。
export function stepList(container) {
    const items = new Map();
    const layout = branchView(container);
    return {
        render(events, options) {
            const rows = steps(events, options);
            const visible = new Set(rows.map(row => row.first.seq));
            for (const seq of items.keys()) if (!visible.has(seq)) items.delete(seq);
            layout(rows, row => {
                const seq = row.first.seq;
                const item = items.get(seq) || makeStep(row.first);
                items.set(seq, item);
                updateStep(item, row, options.finished);
                return item.node;
            }, options);
            return rows.length;
        },
    };
}

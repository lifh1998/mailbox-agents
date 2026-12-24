import { modeName, phases, planView } from "../jobs/modes.js";
import { asksRequester, assistanceEvent } from "../jobs/assistance.js";
import { isProblem, modelLabel, retryLabel, stageName } from "./rows.js";

const names = {
    request: "提出问题", mode: "选择模式", plan: "计划更新", start: "开始执行", status: "执行状态",
    assignment: "派发分工", report: "专家回信", resolve: "核验结论", text: "输出",
    mail_wait: "等候回信", mail_received: "读取信件", pause: "暂停", resume: "恢复执行",
    context: "上下文", context_summary: "压缩上下文", approval_summary: "生成审批说明",
    model_start: "请求模型", model_call: "模型调用", tool_start: "开始执行工具",
    tool_call: "调用工具", tool_result: "工具返回", tool_error: "工具异常中断",
    answer: "补充信息", decision: "审批决定", cancel: "停止任务", recovery: "恢复检查", finish: "任务结束",
    assistance_request: "请求协助", assistance_reuse: "复用协助", assistance_result: "协助结果",
};
const labels = {
    started: "开始", completed: "完成", success: "成功", error: "错误", fallback: "回退",
    denied: "拒绝", blocked: "受阻", waiting: "等待中", ok: "成功",
};
const clock = new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
    fractionalSecondDigits: 3, hourCycle: "h23",
});
const time = seconds => clock.format(new Date(seconds * 1000));

function tag(name, text, style) {
    const node = document.createElement(name);
    if (text) node.textContent = text;
    if (style) node.className = style;
    return node;
}

function snapshot(content) {
    const split = content.indexOf("\n");
    if (split < 0) return;
    try {
        const value = JSON.parse(content.slice(split + 1));
        if (value?.snapshot !== true || !/^res_[0-9a-f]{32}$/.test(value.result_id)) return;
        const { result_id, size_bytes, created_at, ...preview } = value;
        const count = Number.isInteger(value.total_rows) ? ` · ${value.total_rows} 条` : "";
        return [
            content.slice(0, split), "快照预览" + count, result_id,
            `${size_bytes} 字节 · ${created_at}`,
            "仅展示预览，可在同一会话中让有权限的角色查询快照。",
            JSON.stringify(preview, null, 2),
        ].join("\n");
    } catch { /* 普通文本和旧版回执保留原文。 */ }
}

function details(event, statuses) {
    if (event.kind.startsWith("assistance_")) return assistanceEvent(event);
    const { kind, content, name } = event;
    let label = name && (statuses[name] || name);
    let text = statuses[content] || content;
    if (kind === "assignment" || kind === "report") label = "→ " + name;
    if (kind === "resolve") label = "工具回执 " + name;
    if (kind === "plan") label = phases[name] || name;
    if (kind === "request") label = modeName({ mode: name });
    if (kind === "start") label = content;
    if (kind.startsWith("tool_") && name === "ask_requester") label = "向请求方追问 · ask_requester";
    if (kind === "model_start" || kind === "model_call") label = stageName(event);
    if (kind === "tool_result") {
        const preview = snapshot(content);
        if (preview) {
            label = name + " · 快照预览";
            text = preview;
        }
    }
    return { label, text };
}

export { names as eventNames, details as eventDetails };

function metrics(event, statuses) {
    const { duration_ms, status, attributes = {} } = event;
    const parts = [];
    if (status && status !== "running" && !asksRequester(event)) parts.push(labels[status] || statuses[status] || status);
    if (Number.isFinite(duration_ms)) {
        parts.push(duration_ms >= 1000 ? (duration_ms / 1000).toFixed(2) + " 秒" : +duration_ms.toFixed(2) + " ms");
    }
    if (event.kind === "model_call") {
        if (attributes?.model) parts.push(attributes.model);
        if (attributes?.usage_reported === false) parts.push("用量未上报");
        else if (Number.isFinite(attributes?.input_tokens) && Number.isFinite(attributes?.output_tokens)) {
            parts.push(`输入 ${attributes.input_tokens} / 输出 ${attributes.output_tokens} tokens`);
        }
    }
    return parts.join(" · ");
}

function appendDetails(node, event, statuses, debug, grouped) {
    let { text } = details(event, statuses);
    if (grouped || debug) {
        const stamp = [`#${event.seq}`, time(event.timestamp), names[event.kind] || event.kind];
        if (debug && event.recorded_at != null) stamp.push("入库 " + time(event.recorded_at));
        node.append(tag("div", stamp.join(" · "), "trace-stamp"));
    }
    if (event.kind === "plan") {
        try {
            const plan = JSON.parse(event.content);
            node.append(planView(plan));
            text = JSON.stringify(plan, null, 2);
        } catch { /* 旧版记录按原文展示。 */ }
    }
    if (text) node.append(tag("pre", text));
    if (debug && event.attributes && Object.keys(event.attributes).length) {
        node.append(tag("pre", JSON.stringify(event.attributes, null, 2), "trace-attributes"));
    }
}

// 保留每次尝试的实际状态、错误类型和用量，外层展示最终处理结果。
export function attemptDetails(row, { debug = false, statuses = {} } = {}) {
    const list = tag("div", "", "attempt-list");
    row.attempts.forEach((part, index) => {
        const last = part.at(-1);
        const failed = isProblem(last);
        const state = failed ? "error" : last.kind === "model_start" ? "running" : "success";
        const note = failed ? (last.attributes?.error_type === "ValidationError" ? "输出未通过校验" : "未成功")
            : state === "running" ? "重试中" : "成功";
        const item = tag("div", "", "attempt-item");
        item.dataset.state = state;
        const duration = Number.isFinite(last.duration_ms) ? (last.duration_ms / 1000).toFixed(2) + " 秒" : "";
        const header = tag("div", "", "attempt-heading");
        header.append(tag("b", "第 " + (index + 1) + " 次"), tag("span", note), tag("small", duration));
        item.append(header);
        if (debug) {
            item.append(tag("div", "Span " + last.span_id, "trace-meta"));
            for (const event of part) appendDetails(item, event, statuses, true, true);
        } else if (last.kind === "model_call") {
            const { model, input_tokens, output_tokens, error_type } = last.attributes || {};
            const usage = Number.isFinite(input_tokens) && Number.isFinite(output_tokens)
                ? "输入 " + input_tokens + " / 输出 " + output_tokens + " tokens" : "";
            const info = [error_type, model, usage].filter(Boolean).join(" · ");
            item.append(tag("div", info || last.content, "attempt-info"));
        }
        list.append(item);
    });
    return list;
}

export function traceEntry(row, statuses, debug) {
    const { first, events, references } = row;
    const last = events.at(-1);
    const grouped = events.length > 1;
    const problem = row.attempts ? isProblem(last) : events.some(isProblem);
    const entry = tag("details", "", "trace-line");
    entry.dataset.kind = first.kind;
    entry.dataset.seq = String(first.seq);
    entry.dataset.actor = first.actor;
    if (problem) entry.dataset.problem = "true";
    if (first.kind.startsWith("assistance_")) entry.dataset.helper = first.name;
    if (row.branch) entry.dataset.nested = "true";
    if (row.attempts && last.status === "succeeded") entry.dataset.recovered = "true";
    const heading = tag("summary");
    const sameActor = row.branch?.start.actor === first.actor;
    const pairedModel = (grouped && first.kind === "model_start") || first.kind === "model_call";
    const question = first.kind === "report" ? "专家追问" : "协助追问";
    const kind = pairedModel ? modelLabel(row) : asksRequester(first) ? question : names[first.kind] || first.kind;
    const title = [!sameActor && !entry.dataset.helper && first.actor,
        !sameActor && first.step_id, kind].filter(Boolean).join(" · ");
    const { label } = details(first, statuses);
    const stamp = tag("time", time(first.timestamp));
    const stats = retryLabel(row) || metrics(last, statuses);
    heading.append(stamp, tag("strong", title));
    if (stats && stats !== label) heading.append(tag("small", stats, "trace-metrics"));
    if (!pairedModel && label) heading.append(tag("span", label));
    else if (!pairedModel && first.content) heading.append(tag("span", first.content.slice(0, 70), "event-preview"));
    entry.append(heading);
    if (debug) {
        const meta = [first.trace_id && "Trace " + first.trace_id, first.span_id && "Span " + first.span_id,
            first.parent_span_id && "父操作 " + first.parent_span_id, first.job_id && "执行项 " + first.job_id,
            first.turn_id && "轮次 " + first.turn_id, first.attempt && `第 ${first.attempt} 次尝试`];
        if (references.length) meta.push("关联 " + references.join("、"));
        const links = [...new Set(events.flatMap(event => event.links || []))];
        if (links.length) meta.push("关联标识 " + links.join("、"));
        if (meta.some(Boolean)) entry.append(tag("div", meta.filter(Boolean).join("\n"), "trace-meta"));
    }
    if (row.attempts) entry.append(attemptDetails(row, { debug, statuses }));
    else for (const event of events) appendDetails(entry, event, statuses, debug, grouped);
    entry.open = !debug && (problem || (!row.branch
        && ["report", "resolve", "text", "answer", "decision"].includes(first.kind)));
    return entry;
}

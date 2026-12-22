// node tests/session_switch.mjs  (Node 22.7+)
// 只替代 DOM 和网络。加载实际前端模块，检查请求目标和交互控件。
import assert from "node:assert/strict";
import test from "node:test";
import { setImmediate } from "node:timers/promises";

class Element {
    listeners = {};
    dataset = {};
    elements = [];
    children = [];
    classList = { toggle() {}, add() {}, remove() {} };
    style = { setProperty: (name, value) => { this.style[name] = String(value); } };
    inputs = new Map();
    addEventListener(type, handler) { this.listeners[type] = handler; }
    showModal() { this.open = true; }
    close() { this.open = false; this.listeners.close(); }
    setAttribute() {}
    scrollIntoView() { this.scrolled = true; }
    submit() { this.listeners.submit({ preventDefault() {} }); }
    querySelectorAll() { return []; }
    querySelector(key) {
        if (!this.inputs.has(key)) this.inputs.set(key, new Element());
        return this.inputs.get(key);
    }
    append(...items) { this.children.push(...items); }
    insertBefore(node, before) {
        if (node === before) return;
        if (this.children.includes(node)) this.removeChild(node);
        const index = before == null ? this.children.length : this.children.indexOf(before);
        assert.ok(index >= 0);
        this.children.splice(index, 0, node);
    }
    removeChild(node) {
        const index = this.children.indexOf(node);
        assert.ok(index >= 0);
        this.children.splice(index, 1);
        return node;
    }
    get options() { return this.children; }
    get childElementCount() { return this.children.length; }
    add(item) { this.children.push(item); this.value ??= item.value; }
    replaceChildren(...items) { this.children = items; }
}

test("会话切换失败时恢复旧会话，完成前不允许向旧会话提交", async () => {
    globalThis.document = new Element();
    document.createElement = () => new Element();
    globalThis.localStorage = { getItem: key => key === "agent-team-session" ? "A" : null, setItem() {} };
    globalThis.ResizeObserver = class { observe() {} };
    let stream;
    globalThis.EventSource = class extends Element {
        constructor() { super(); stream = this; }
        close() {}
        snapshot(data) { this.listeners.snapshot({ lastEventId: "redis:7-0", data: JSON.stringify(data) }); }
    };
    const calls = [];
    const pending = [];
    const ok = (data) => ({ ok: true, json: async () => data });
    const view = { busy: false, active: false, messages: [], jobs: [] };
    const blocked = {
        ...view, busy: true, jobs: [{ job_id: "j1", status: "waiting_approval" }],
        pending: { reply_id: "r1", tool_call_id: "c1", plans: ["first"] },
    };
    globalThis.fetch = async (url, options) => {
        calls.push([options.method || "GET", url]);
        if (url === "/api/team") return ok({ leader: "Leader", members: [], modes: ["react"] });
        if (url === "/api/sessions/B?user_id=local-user") return new Promise(resolve => pending.push(resolve));
        if (url === "/api/sessions/C?user_id=local-user") return ok(blocked);
        return ok(view);
    };
    await import("../web/app.js");
    const get = name => document.querySelector("#" + name);
    const openB = () => {
        get("session-id").value = "B";
        get("session-form").submit();
    };
    assert.equal(get("send").disabled, false, get("status").textContent);
    openB();
    assert.equal(get("send").disabled, true);
    assert.equal(get("new-session").disabled, true);
    assert.equal(get("open-history").disabled, true);
    get("question").value = "question";
    get("message-form").submit(); // 也覆盖脚本触发的提交
    assert.equal(calls.at(-1)[1], "/api/sessions/B?user_id=local-user");
    pending.shift()({ ok: false, json: async () => ({ detail: "failed" }) });
    await setImmediate();
    assert.equal(get("session-id").value, "A");
    assert.equal(get("send").disabled, false);
    assert.equal(get("question").value, "question");
    openB();
    pending.shift()(ok(view));
    await setImmediate();
    assert.equal(get("session-id").value, "B");
    assert.equal(get("send").disabled, false);
    assert.equal(get("open-history").disabled, false);
    stream.snapshot(view);
    get("question").value = "next";
    get("message-form").submit();
    await setImmediate();
    stream.snapshot(view); // 同游标对账快照先到，任务已经结束
    pending.shift()(ok({ ...view, busy: true })); // 之前查询的快照后到
    await setImmediate();
    assert.equal(get("send").disabled, false);
    get("session-id").value = "C";
    get("session-form").submit();
    await setImmediate();
    assert.equal(get("approve").disabled, false);
    openB();
    assert.equal(get("approve").disabled, true);
    assert.equal(get("reject").disabled, true);
    get("approve").listeners.click();
    get("reject").listeners.click();
    pending.shift()({ ok: false, json: async () => ({ detail: "failed" }) });
    await setImmediate();
    assert.equal(get("approve").disabled, false);
    assert.equal(get("session-id").value, "C");
    assert.deepEqual(calls.filter(([method]) => method === "POST"), [["POST", "/api/sessions/B/messages?user_id=local-user"]]);
});

test("相同会话切换用户后，订阅、工作空间分页、下载和日志均绑定新身份", async () => {
    globalThis.document = new Element();
    document.createElement = () => new Element();
    globalThis.Option = class {};
    const storage = new Map();
    globalThis.localStorage = { getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v) };
    globalThis.ResizeObserver = class { observe() {} };
    const streams = [];
    globalThis.EventSource = class extends Element {
        constructor(url) { super(); this.url = url; streams.push(this); }
        close() { this.closed = true; }
    };
    const calls = [];
    let stale;
    const ok = data => ({ ok: true, json: async () => data });
    const view = { busy: false, active: false, messages: [], jobs: [] };
    const page = (name, next) => ({
        usage: { used_bytes: 5120, max_bytes: 10240, protected_bytes: 1024 },
        files: [{ scope: "user", kind: "deliverable", result_id: name, name, created_at: 1, size_bytes: 128 }],
        next_offset: next,
    });
    globalThis.fetch = async (url, options) => {
        calls.push([options.method || "GET", url]);
        if (url === "/api/team") return ok({ leader: "Leader", members: [], modes: ["react"] });
        if (url.includes("/workspace?")) {
            if (url.endsWith("user_id=local-user")) return new Promise(resolve => { stale = resolve; });
            return ok(url.includes("offset=0") ? page("report", 1) : page("result", null));
        }
        if (url.includes("/jobs?")) return ok([]);
        return ok(view);
    };
    await import("../web/app.js?user-scope");
    const get = name => document.querySelector("#" + name);
    get("open-workspace").listeners.click();
    await setImmediate();
    get("workspace-dialog").close();
    get("user-id").value = "bob";
    get("session-form").listeners.input();
    assert.equal(get("send").disabled, true);
    get("session-form").submit();
    await setImmediate();
    assert.equal(streams[0].closed, true);
    assert.equal(streams[1].url, "/api/sessions/team-001/stream?user_id=bob");
    streams[0].listeners.snapshot({ lastEventId: "late", data: JSON.stringify({ ...view, busy: true }) });
    assert.equal(get("send").disabled, false);
    get("open-workspace").listeners.click();
    await setImmediate();
    stale(ok(page("alice", null)));
    await setImmediate();
    assert.equal(get("workspace-owner").textContent, "bob · team-001");
    assert.equal(get("workspace-meter").value, 5120);
    const files = get("workspace-files");
    assert.equal(files.children.length, 1);
    assert.equal(files.children[0].children[2].href, "/api/sessions/team-001/workspace/report?user_id=bob");
    await get("workspace-more").listeners.click();
    assert.equal(files.children.length, 2);
    assert.equal(get("workspace-more").hidden, true);
    await get("refresh-workspace").listeners.click();
    assert.equal(files.children.length, 1);
    get("workspace-dialog").close();
    assert.equal(files.children.length, 0);
    get("open-history").listeners.click();
    await setImmediate();
    assert.equal(calls.at(-1)[1], "/api/sessions/team-001/jobs?user_id=bob");
    get("history").close();
    get("question").value = "Check";
    get("message-form").submit();
    await setImmediate();
    assert.deepEqual(calls.filter(([method]) => method === "POST"), [["POST", "/api/sessions/team-001/messages?user_id=bob"]]);
});

test("协助等待不开放审批，重连后显示协助状态，日志区分请求、复用和返回", async () => {
    globalThis.document = new Element();
    document.createElement = () => new Element();
    globalThis.localStorage = { getItem: () => null, setItem() {} };
    globalThis.Option = class { constructor(label, value) { this.label = label; this.value = value; } };
    globalThis.ResizeObserver = class { observe() {} };
    let stream;
    globalThis.EventSource = class extends Element {
        constructor() { super(); stream = this; }
    };
    const ok = data => ({ ok: true, json: async () => data });
    const progress = { requester: "调度员", helper: "物料员", step_id: "s1", status: "running" };
    const job = {
        job_id: "root", status: "running", mode: "plan", assistance: [progress],
        plan: { phase: "executing", version: 1,
            steps: [{ id: "s1", agent: "调度员", title: "核实", depends_on: [], status: "waiting_assistance" }] },
    };
    const snapshot = { busy: true, active: false, messages: [], jobs: [job] };
    const done = { ...job, status: "succeeded", assistance: [{ ...progress, reused: true, status: "completed" }] };
    const row = { actor: "调度员", name: "物料员", step_id: "s1", timestamp: 1, content: "只读查询" };
    globalThis.fetch = async url => {
        if (url === "/api/team") return ok({ leader: "Leader", members: [], modes: ["plan"] });
        if (url.includes("/jobs?")) return ok([done]);
        if (url.includes("/jobs/root/events")) return ok([
            { ...row, seq: 1, kind: "assistance_request" },
            { ...row, seq: 2, kind: "assistance_reuse" },
            { ...row, seq: 3, kind: "assistance_result", content: "completed\n核验完成" },
        ]);
        if (url.includes("/jobs/root?")) return ok(done);
        return ok(snapshot);
    };
    await import("../web/app.js?assistance");
    const get = name => document.querySelector("#" + name);
    const text = element => [element.textContent || "", ...element.children.map(text)].join(" ");
    assert.equal(get("send").disabled, true);
    assert.equal(get("approval").hidden, true);
    assert.equal(get("clarification").hidden, true);
    assert.match(get("status").textContent, /调度员.*物料员/);
    assert.match(text(get("jobs")), /等待协助.*s1 · 调度员 → 物料员.*查询中/);
    stream.listeners.snapshot({ lastEventId: "event:2", data: JSON.stringify({ ...snapshot, busy: false, jobs: [done] }) });
    assert.match(text(get("jobs")), /复用 · 已返回/);
    assert.equal(get("send").disabled, false);
    get("open-history").listeners.click();
    await setImmediate();
    const history = name => get("history").querySelector("#" + name);
    assert.match(text(history("history-assistance")), /s1 · 调度员 → 物料员.*复用 · 已返回/);
    assert.match(text(history("timeline")), /请求协助.*复用协助.*协助结果.*物料员 → 调度员.*已返回.*核验完成/);
    assert.ok(history("history-actors").options.some(option => option.value === "物料员"));
    history("history-actors").value = "物料员";
    history("history-actors").listeners.change();
    assert.ok(history("timeline").children.every(item => !item.hidden));
    get("history").close();
    assert.equal(history("history-assistance").hidden, true);
    assert.equal(history("history-assistance").children.length, 0);
});

const contentOf = element => [element.textContent || "", ...element.children.map(contentOf)].join(" ");

test("计划只展示显式的只读授权，协助方追问申请人不会进入用户等待", async () => {
    setupHistory();
    const { planView } = await import("../web/modes.js");
    const { assistanceView, waitingOn } = await import("../web/assistance.js");
    const step = { id: "s1", title: "核实", agent: "调度员", depends_on: [], status: "dispatched" };
    const plan = planView({ phase: "executing", version: 1, steps: [
        step,
        { ...step, id: "s2", assistance: { enabled: false, allowed_agents: [] } },
        { ...step, id: "s3", assistance: { enabled: true, allowed_agents: ["reader", "reviewer"] } },
    ] });
    assert.doesNotMatch(contentOf(plan.children[1]), /计划授权/);
    assert.doesNotMatch(contentOf(plan.children[2]), /计划授权/);
    assert.match(contentOf(plan.children[3]), /计划授权 · 可向 reader、reviewer 请求只读协助/);
    assert.doesNotMatch(contentOf(plan), /已返回|等待协助|正在查询/);

    const row = { step_id: "s3", requester: "调度员", helper: "分析员", status: "need_information" };
    const view = { jobs: [{ assistance: [row] }] };
    assert.equal(waitingOn(view), undefined);
    const progress = contentOf(assistanceView([row]));
    assert.match(progress, /分析员 → 调度员.*已向申请方追问/);
    assert.doesNotMatch(progress, /等待用户|需用户|进行中|need_information/);
});

test("正式专家向 Leader 追问，临时专家向申请方追问，步骤与历史日志保留各自方向", async () => {
    setupHistory();
    const { stepList } = await import("../web/steps.js");
    const { traceEntry } = await import("../web/trace-entry.js");
    const { traceRows } = await import("../web/trace.js");
    const status = "need_information";
    const events = [
        { kind: "tool_call", job_id: "helper", actor: "分析员", name: "ask_requester", content: "{}" },
        { kind: "assistance_result", job_id: "reader", actor: "调度员", name: "分析员", status,
            content: status + "\n需要查询哪一天？" },
        { kind: "tool_call", job_id: "reader", actor: "调度员", name: "ask_requester", content: "{}" },
        { kind: "report", job_id: "reader", actor: "调度员", name: "Leader", status, content: "请确认日期。" },
        { kind: "tool_call", job_id: "old", actor: "分析员", name: "report_to_leader", content: "{}" },
        { kind: "report", job_id: "old", actor: "分析员", name: "Leader", content: "旧回信" },
    ].map((event, i) => ({ ...event, seq: i + 1, timestamp: 20 + i }));
    const container = new Element();
    assert.equal(stepList(container).render(events, { leader: "Leader", finished: true }), 4);
    const steps = contentOf(container);
    assert.match(steps, /向请求方追问.*分析员 向 调度员 追问.*需要查询哪一天.*向 Leader 追问.*旧回信/s);
    assert.doesNotMatch(steps, /向用户提问|report_to_leader|等待用户/);
    const log = traceRows(events, { tree: true, debug: false }).map(row => contentOf(traceEntry(row, {}, false))).join(" ");
    assert.match(log, /协助追问.*分析员 → 调度员.*已向申请方追问.*专家追问.*→ Leader/s);
    assert.doesNotMatch(log, /need_information|等待用户/);
});

function setupHistory() {
    globalThis.document = new Element();
    document.createElement = () => new Element();
    globalThis.Option = class { constructor(label, value) { this.label = label; this.value = value; } };
    const panel = document.querySelector("#history");
    return id => panel.querySelector("#" + id);
}

test("层级按调用标识关联，区分同名重试、重复使用、缺失记录和旧日志", async () => {
    const { traceRows } = await import("../web/trace.js");
    const { traceEntry } = await import("../web/trace-entry.js");
    setupHistory();
    const base = { actor: "专家", name: "lookup", job_id: "work", trace_id: "root", parent_span_id: "job:work",
        timestamp: 12, recorded_at: 16, attempt: 2, content: "data" };
    const rows = [
        { kind: "request", span_id: "job:root", actor: "用户", job_id: "root", parent_span_id: null },
        { kind: "start", span_id: "job:work", parent_span_id: "job:root", links: ["job:root", "job:external"] },
        { kind: "tool_call", span_id: "a", content: "first" },
        { kind: "tool_start", span_id: "a" },
        { kind: "tool_call", span_id: "b", content: "second" },
        { kind: "tool_result", span_id: "b", content: "success", status: "completed", duration_ms: 320 },
        { kind: "tool_result", span_id: "a", content: "oops", status: "error", duration_ms: 412 },
        { kind: "model_start", span_id: "model" },
        { kind: "model_call", span_id: "model", duration_ms: 2113, attributes: { model: "local", input_tokens: 5, output_tokens: 8 } },
        { kind: "tool_call", content: "legacy" },
        { kind: "tool_result", content: "legacy result" },
        { kind: "model_start", span_id: "unfinished" },
    ].map((row, index) => ({ ...base, ...row, seq: index + 1 }));
    const tree = traceRows(rows, { tree: true, debug: true });
    const render = row => contentOf(traceEntry(row, {}, true));
    assert.equal(tree.length, 8);
    assert.deepEqual(tree.map(row => row.depth), [0, 1, 2, 2, 2, 2, 2, 2]);
    assert.match(render(tree[1]), /关联 #1 · 用户、job:external/);
    assert.match(render(tree[2]), /错误 · 412 ms.*第 2 次尝试.*first.*oops/s);
    assert.doesNotMatch(render(tree[2]), /second|success/);
    assert.match(render(tree[3]), /320 ms.*second.*success/s);
    assert.match(render(tree[4]), /2.11 秒 · local · 输入 5 \/ 输出 8 tokens/);
    assert.doesNotMatch(render(tree.at(-1)), /耗时| ms| 秒/);
    assert.deepEqual(traceRows(rows, { debug: true, tree: false }).map(row => row.first.seq), rows.map(r => r.seq));
    assert.equal(traceRows(rows, { debug: false, tree: true, actor: "用户" }).length, 1);
});

test("执行日志用已读序号补拉，忽略重复和过期事件，断线后追到终态", async () => {
    const history = setupHistory();
    const log = history("timeline");
    globalThis.localStorage = { getItem: () => null, setItem() {} };
    globalThis.ResizeObserver = class { observe() {} };
    let stream;
    globalThis.EventSource = class extends Element {
        constructor() { super(); stream = this; }
        emit(kind, id, data) { this.listeners[kind]({ lastEventId: id, data: JSON.stringify(data) }); }
    };
    const job = { job_id: "current", mode: "react", status: "running" };
    const snapshot = { busy: true, active: false, jobs: [job], messages: [] };
    const row = { actor: "Leader", kind: "text", content: "result", timestamp: 3 };
    const calls = [];
    let completePage;
    const ok = data => ({ ok: true, json: async () => data });
    globalThis.fetch = async url => {
        if (url === "/api/team") return ok({ leader: "Leader", members: [], modes: ["react"] });
        if (url.includes("/jobs?")) return ok([job]);
        if (url.includes("/jobs/current?")) return ok(job);
        if (url.includes("/events?")) {
            const after = Number(new URL(url, "http://local").searchParams.get("after"));
            calls.push(after);
            if (after === 0) return ok(Array.from({ length: 100 }, (_, i) => ({ ...row, seq: i + 1 })));
            if (after === 100) return ok([{ ...row, seq: 105, kind: "model_call", name: "校验" }]);
            if (after === 105) return new Promise(resolve => { completePage = resolve; });
            return ok([{ ...row, seq: 120, kind: "finish", content: "done" }]);
        }
        return ok(snapshot);
    };
    await import("../web/app.js?trace-stream");
    document.querySelector("#open-history").listeners.click();
    await setImmediate();
    assert.deepEqual(calls, [0, 100]);
    assert.equal(log.children.length, 100);
    history("history-debug").listeners.click();
    assert.equal(log.children.length, 101);
    stream.emit("trace_changed", "redis:1-0", { root_job_id: "other" });
    stream.emit("trace_changed", "redis:2-0", { root_job_id: "current" });
    stream.emit("trace_changed", "redis:2-0", { root_job_id: "current" });
    await setImmediate();
    assert.deepEqual(calls, [0, 100, 105]);
    stream.emit("snapshot", "redis:2-0", snapshot);
    await setImmediate();
    assert.deepEqual(calls, [0, 100, 105]);
    job.status = "succeeded";
    completePage(ok([{ ...row, seq: 105 }, { ...row, seq: 108, kind: "mail_wait" }]));
    await setImmediate();
    await new Promise(resolve => setTimeout(resolve, 12));
    assert.deepEqual(calls, [0, 100, 105, 108]);
    assert.equal(log.children.length, 103);
    assert.match(contentOf(log), /等候回信.*任务结束.*done/s);
    assert.match(history("history-status").textContent, /已完成/);
    document.querySelector("#history").close();
    assert.equal(log.children.length, 0);
});

test("切换历史任务后旧页迟到不会混入新记录", async () => {
    const history = setupHistory();
    const { historyDrawer } = await import("../web/history.js");
    const { SessionScope } = await import("../web/session.js");
    let stale;
    const job = { job_id: "new", status: "succeeded", mode: "plan" };
    const ev = { seq: 8, actor: "专家", kind: "text", content: "有效", timestamp: 2 };
    const drawer = historyDrawer(async url => {
        if (url.includes("/jobs?")) return [{ ...job, job_id: "old" }, job];
        if (url.includes("/old/events")) return new Promise(resolve => { stale = resolve; });
        if (url.includes("/new/events")) return [ev];
        return job;
    }, {});
    const loading = drawer.open(new SessionScope("local", "case"));
    await setImmediate();
    const selection = history("history-tasks");
    selection.value = "new";
    await selection.listeners.change();
    stale([{ ...ev, content: "过期" }]);
    await loading;
    const timeline = history("timeline");
    assert.match(contentOf(timeline), /有效/);
    assert.doesNotMatch(contentOf(timeline), /过期/);
    drawer.close();
});

function findClass(node, name) {
    if (node.className?.split(" ").includes(name)) return node;
    for (const child of node.children) {
        const found = findClass(child, name);
        if (found) return found;
    }
}

test("流式的每一步留在根任务内，专家结束不折叠，终态只展示交付稿", async () => {
    setupHistory();
    globalThis.localStorage = { getItem: () => null, setItem() {} };
    globalThis.ResizeObserver = class { observe() {} };
    let stream, seq = 0;
    globalThis.EventSource = class extends Element {
        constructor() { super(); stream = this; }
        emit(type, data) {
            this.listeners[type]({ lastEventId: String(++seq), data: JSON.stringify(data) });
        }
    };
    const root = "task";
    const stamp = { agent: "Leader", event_turn_id: "t", root_job_id: root };
    const job = { job_id: root, status: "running", mode: "react", question: "查进度" };
    const view = { active: true, busy: true, turn_id: "t", jobs: [job], messages: [] };
    const rows = [{ seq: 1, job_id: "t", span_id: "tool:a", actor: "专家", kind: "tool_call",
        name: "lookup", content: '{"project":"p1"}' }];
    const ok = json => ({ ok: true, json: async () => json });
    globalThis.fetch = async url => {
        if (url === "/api/team") return ok({ leader: "Leader", members: [], modes: ["react"] });
        if (url.includes("/jobs/task/events?")) return ok(rows.slice());
        return ok(view);
    };
    await import("../web/app.js?inline-process");
    await setImmediate();
    const get = name => document.querySelector("#" + name);
    const chat = get("messages");
    const process = findClass(chat, "turn-process");
    assert.equal(process.open, true);
    assert.equal(chat.children.length, 1);
    const step = findClass(process, "run-step");
    step.open = true;
    stream.emit("answer_delta", { ...stamp, delta: "先核查" });
    stream.emit("activity", { ...stamp, kind: "tool", tool: "lookup" });
    assert.equal(findClass(chat, "turn-draft").hidden, true);
    stream.emit("answer_segment", { ...stamp, text: "先核查" });
    stream.emit("answer_delta", { ...stamp, delta: "拟稿" });
    stream.emit("answer_segment", { ...stamp, text: "拟稿" });
    stream.emit("answer_delta", { ...stamp, event_turn_id: "old", delta: "过期" });
    assert.equal(findClass(chat, "turn-draft").textContent, "拟稿");
    rows.push({ ...rows[0], seq: 3, kind: "tool_result", content: "查询结果", status: "success" });
    stream.emit("trace_changed", stamp);
    await setImmediate();
    assert.equal(findClass(process, "run-step"), step);
    assert.equal(step.open, true);
    assert.match(contentOf(step), /p1.*查询结果/s);
    view.messages = [
        { role: "user", text: job.question, root_job_id: root },
        { role: "assistant", text: "分工已发出", answer_text: "分工已发出", root_job_id: root },
        { role: "member", text: "专家结果", actor: "专家", root_job_id: root },
    ];
    stream.emit("done", { ...stamp, ...view, agent: "专家", event_turn_id: "other" });
    assert.equal(process.open, true);
    assert.equal(findClass(chat, "turn-answer").hidden, true);
    process.open = false;
    process.listeners.toggle();
    stream.emit("snapshot", view);
    assert.equal(process.open, false);
    process.open = true;
    process.listeners.toggle();
    view.messages.push({ role: "assistant", text: "查完了\n最终正文", answer_text: "最终正文", root_job_id: root });
    job.status = "succeeded";
    stream.emit("done", { ...view, ...stamp, active: false, busy: false, turn_id: null });
    await setImmediate();
    assert.equal(process.open, false);
    assert.equal(findClass(chat, "turn-answer").textContent, "最终正文");
    assert.equal(findClass(chat, "turn-draft").textContent, "");
    assert.doesNotMatch(contentOf(chat), /分工已发出|专家结果|查完了|拟稿/);
    assert.equal(get("send").disabled, false);
});

test("同题分轮、旧任务懒加载、澄清不另开一轮，归档接口失败不丢原文", async () => {
    setupHistory();
    const { conversation } = await import("../web/conversation.js");
    const { SessionScope } = await import("../web/session.js");
    const scope = new SessionScope("local", "thread");
    const host = new Element();
    const calls = [];
    const jobs = ["new", "old"].map(job_id => ({ job_id, question: "查进度", status: "succeeded" }));
    const view = { jobs: jobs.slice(0, 1), messages: ["old", "new"].flatMap(root_job_id => [
        { root_job_id, role: "user", text: "查进度" },
        { root_job_id, role: "assistant", text: "哪一项？", answer_text: null },
        { root_job_id, role: "user", text: "第一项" },
        { root_job_id, role: "assistant", text: "准备查询\n结果 " + root_job_id, answer_text: "结果 " + root_job_id },
    ]) };
    const chat = conversation(host, async url => {
        calls.push(url);
        if (calls.length === 1) throw new Error("offline");
        if (url.includes("/jobs?")) return jobs;
        return [{ seq: 1, actor: "专家", kind: "report", content: "原始回信", name: "Leader" }];
    }, { refresh() {} }, {});
    chat.render(scope, view, "Leader");
    await setImmediate();
    assert.match(contentOf(host), /结果 old/);
    chat.render(scope, view, "Leader");
    await setImmediate();
    assert.equal(host.children.length, 2);
    assert.deepEqual(host.children.map(n => findClass(n, "turn-answer").textContent), ["结果 old", "结果 new"]);
    assert.equal(calls.filter(path => path.includes("/events")).length, 0);
    const panel = findClass(host.children[0], "turn-process");
    assert.equal(panel.open, false);
    panel.open = true;
    panel.listeners.toggle();
    await setImmediate();
    assert.match(calls.at(-1), /\/jobs\/old\/events\?.*user_id=local/);
    assert.match(contentOf(panel), /原始回信/);
    assert.doesNotMatch(contentOf(host.children[1]), /原始回信/);
    chat.reset();
});

test("首个检查点前失败仍保留问题，切换会话忽略迟到的步骤", async () => {
    setupHistory();
    const { conversation } = await import("../web/conversation.js");
    const { SessionScope } = await import("../web/session.js");
    const host = new Element();
    let resolve;
    const chat = conversation(host, () => new Promise(done => { resolve = done; }),
        { refresh() {} }, { failed: "失败" });
    const scope = new SessionScope("a", "case");
    const job = { job_id: "first", status: "running", question: "原问题" };
    chat.render(scope, { busy: true, jobs: [job], messages: [] }, "Leader");
    chat.render(scope, { busy: false, jobs: [{ ...job, status: "failed", last_error: "暂不可用" }], messages: [] }, "Leader");
    assert.match(contentOf(host), /原问题.*暂不可用/s);
    chat.render(new SessionScope("b", "case"), { jobs: [], messages: [{ role: "user", text: "新问题" }] }, "Leader");
    resolve([{ seq: 1, kind: "text", content: "迟到的原文", actor: "Leader" }]);
    await setImmediate();
    assert.match(contentOf(host), /新问题/);
    assert.doesNotMatch(contentOf(host), /原问题|暂不可用|迟到/);
});

function decisionEvents(legacy = false) {
    const base = { trace_id: "root", job_id: "leader", turn_id: "initial", attempt: 1, actor: "Leader",
        name: legacy ? "分工决策" : "首步决策", parent_span_id: "job:leader" };
    const attributes = { model: "test-model", round: 1 };
    const retry = { model: "test-model", round: 2, ...(legacy ? {} : { retry_of: "model:first" }) };
    return [
        { ...base, seq: 10, kind: "model_start", span_id: "model:first", attributes, status: "running" },
        { ...base, seq: 11, kind: "model_call", span_id: "model:first", status: "failed",
            attributes: { ...attributes, error_type: "ValidationError" } },
        { ...base, seq: 14, kind: "model_start", span_id: "model:second", attributes: retry, status: "running" },
        { ...base, seq: 15, kind: "model_call", span_id: "model:second", attributes: retry, status: "succeeded" },
    ];
}

test("结构化决策的纠正保留每次尝试，只在收到最终成功事件后标为已恢复", async () => {
    const { groupEvents, retryLabel, traceRows } = await import("../web/trace.js");
    for (const legacy of [false, true]) {
        const events = decisionEvents(legacy);
        assert.equal(retryLabel(groupEvents(events.slice(0, 2), true)[0]), "");
        assert.equal(retryLabel(groupEvents(events.slice(0, 3), true)[0]), "正在重试");
        const rows = traceRows(events, { tree: true, debug: true });
        assert.equal(rows.length, 1);
        assert.equal(retryLabel(rows[0]), "重试后成功");
        assert.deepEqual(rows[0].attempts.map(group => group.map(e => e.seq)), [[10, 11], [14, 15]]);
        assert.equal(rows[0].events[1].attributes.error_type, "ValidationError");
        assert.deepEqual(traceRows(events, { tree: false, debug: true }).map(r => r.first.seq), [10, 11, 14, 15]);
        const failed = [...events.slice(0, 3), { ...events[3], status: "failed" }];
        assert.equal(retryLabel(groupEvents(failed, true)[0]), "重试未通过");
    }
});

test("另一次执行、无依据的同名调用及不完整旧记录不可冒充成功重试", async () => {
    const { groupEvents, retryLabel } = await import("../web/trace.js");
    function separate(events) {
        const rows = groupEvents(events, true);
        assert.ok(rows.length >= 2);
        assert.ok(rows.every(row => retryLabel(row) === ""));
    }
    for (const legacy of [false, true]) {
        const events = decisionEvents(legacy);
        for (const change of [{ turn_id: "resumed" }, { attempt: 2 }, { job_id: "different" }]) {
            separate(events.map((e, i) => i < 2 ? e : { ...e, ...change }));
        }
    }
    const old = decisionEvents(true);
    separate(old.map(e => ({ ...e, span_id: null })));
    separate(old.map(e => ({ ...e, turn_id: null })));
    separate(old.map(e => ({ ...e, name: "执行回复" })));
    separate(old.map(e => ({ ...e, attributes: { ...e.attributes, error_type: "TimeoutError" } })));
    separate(old.map((e, i) => i < 2 ? e : { ...e, attributes: { ...e.attributes, round: 3 } }));
    separate(old.map((e, i) => i < 2 ? e : { ...e, attributes: { ...e.attributes, retry_of: "model:other" } }));
    separate([...old.slice(0, 2), { ...old[0], seq: 12, kind: "text", span_id: "job:leader" }, ...old.slice(2)]);
});

test("执行项按首次领取建立层级，恢复沿用原分支，汇总和复用只关联上游", async () => {
    const { traceRows } = await import("../web/trace.js");
    const start = (job_id, actor, name, parent) => ({
        job_id, actor, name, kind: "start", span_id: "job:" + job_id, parent_span_id: "job:" + parent,
    });
    const expert = start("prod", "生产", "inbox", "leader");
    const events = [
        { job_id: "root", actor: "用户", kind: "request", span_id: "job:root" },
        start("leader", "Leader", "message", "root"),
        expert,
        { ...expert, kind: "assistance_request", name: "物料", links: ["job:stock"] },
        start("stock", "物料", "assistance", "prod"),
        { ...expert, turn_id: "resume-1" },
        { ...expert, kind: "assistance_reuse", name: "物料", links: ["job:stock"] },
        { ...expert, turn_id: "resume-2" },
        start("second", "另一位专家", "inbox", "leader"),
        start("receive", "Leader", "inbox", "prod"),
        { job_id: "receive", actor: "Leader", kind: "mail_received", links: ["job:prod", "job:second"] },
        start("summary", "Leader", "summary", "root"),
    ].map((event, i) => ({ trace_id: "root", seq: i + 1, turn_id: "initial", ...event }));
    const project = actor => traceRows(events, { tree: true, debug: true, actor });
    const rows = project();
    assert.deepEqual(rows.map(r => r.first.seq).sort((a, b) => a - b), events.map(e => e.seq));
    const branch = id => rows.find(r => r.first.job_id === id).branch;
    assert.equal(branch("root"), null);
    assert.equal(branch("leader").parent, undefined);
    assert.equal(branch("prod").parent, branch("leader"));
    assert.equal(branch("stock").parent, branch("prod"));
    assert.equal(branch("stock").role, "helper");
    assert.equal(branch("prod").role, "expert");
    assert.equal(branch("prod").start.seq, 3);
    assert.ok(rows.filter(r => r.first.job_id === "prod").every(r => r.branch === branch("prod")));
    assert.equal(branch("receive").parent, undefined);
    assert.equal(branch("summary").parent, undefined);
    assert.equal(rows.find(r => r.first.kind === "mail_received").references.length, 2);
    const filtered = project("物料");
    assert.deepEqual(filtered.map(r => r.first.seq), [4, 5, 7]);
    assert.equal(filtered.find(r => r.first.seq === 5).branch.parent.id, "prod");
});

test("损坏的父引用互相成环时每条可见记录只出现一次", async () => {
    const { traceRows } = await import("../web/trace.js");
    const events = ["a", "b"].map((id, index) => ({
        seq: index + 1, kind: "start", name: "inbox", actor: id, job_id: id,
        span_id: "job:" + id, parent_span_id: index ? "job:a" : "job:b",
    }));
    const rows = traceRows(events, { tree: true, debug: true });
    assert.deepEqual(rows.map(r => r.first.seq), [1, 2]);
    assert.ok(!rows[0].branch.parent);
    assert.equal(rows[1].branch.parent, rows[0].branch);
});

test("分支树在增量更新中保留折叠和聚焦节点，结构概览可定位协助分支", async () => {
    setupHistory();
    const { stepList } = await import("../web/steps.js");
    const container = new Element();
    const list = stepList(container);
    const start = (seq, job_id, actor, name, parent) => ({
        seq, kind: "start", job_id, actor, name, span_id: "job:" + job_id,
        parent_span_id: "job:" + parent, status: "running", content: "",
    });
    const root = start(1, "leader", "Leader", "message", "root");
    const worker = start(20, "worker", "调度", "inbox", "leader");
    const helper = start(22, "helper", "物料", "assistance", "worker");
    const decisions = decisionEvents().map(e => ({ ...e, content: "调用" }));
    decisions[3].attributes.action = "delegate";
    const events = [root, ...decisions, worker, { ...worker, seq: 21, kind: "text", content: "补查" },
        helper, { ...helper, seq: 23, kind: "text", content: "资料" }];
    const options = { leader: "Leader", finished: false };
    assert.equal(list.render(events, options), 3);
    const step = findClass(container, "run-step");
    assert.equal(step.dataset.state, "recovered");
    assert.match(contentOf(step), /首步决策 · 委派专家.*重试后成功.*第 1 次.*第 2 次/s);
    const branch = (node, id) => node.children.find(child => child.dataset.job === id);
    const lead = branch(container, "leader");
    const expert = branch(findClass(lead, "branch-children"), "worker");
    const sub = branch(findClass(expert, "branch-children"), "helper");
    expert.open = false;
    step.open = true;
    list.render([...events, { ...worker, seq: 24, kind: "resume" }], options);
    assert.equal(expert.open, false);
    assert.equal(findClass(container, "run-step"), step);
    assert.equal(step.open, true);
    const toggle = findClass(container, "branch-toggle");
    toggle.listeners.click();
    assert.equal(container.dataset.structure, "true");
    assert.equal(expert.open, true);
    toggle.listeners.click();
    assert.equal(expert.open, false);
    toggle.listeners.click();
    const heading = findClass(sub, "branch-heading");
    heading.listeners.click({ preventDefault() {} });
    assert.equal(container.dataset.structure, "false");
    assert.ok(lead.open && expert.open && sub.open && heading.scrolled);
});

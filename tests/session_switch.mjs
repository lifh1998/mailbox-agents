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
    inputs = new Map();
    addEventListener(type, handler) { this.listeners[type] = handler; }
    showModal() { this.open = true; }
    close() { this.open = false; this.listeners.close(); }
    setAttribute() {}
    submit() { this.listeners.submit({ preventDefault() {} }); }
    querySelectorAll() { return []; }
    querySelector(key) {
        if (!this.inputs.has(key)) this.inputs.set(key, new Element());
        return this.inputs.get(key);
    }
    append(...items) { this.children.push(...items); }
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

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
    setAttribute() {}
    submit() { this.listeners.submit({ preventDefault() {} }); }
    querySelectorAll() { return []; }
    querySelector(key) {
        if (!this.inputs.has(key)) this.inputs.set(key, new Element());
        return this.inputs.get(key);
    }
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
}

test("会话切换失败时恢复旧会话，完成前不允许向旧会话提交", async () => {
    globalThis.document = new Element();
    document.createElement = () => new Element();
    globalThis.localStorage = { getItem: () => "A", setItem() {} };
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
        if (url === "/api/sessions/B") return new Promise(resolve => pending.push(resolve));
        if (url === "/api/sessions/C") return ok(blocked);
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
    assert.equal(calls.at(-1)[1], "/api/sessions/B");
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
    assert.deepEqual(calls.filter(([method]) => method === "POST"), [["POST", "/api/sessions/B/messages"]]);
});

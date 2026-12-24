// node tests/session_switch.mjs  (Node 22.7+)
// 只替代 DOM 和网络。加载实际前端模块，检查请求目标和交互控件。
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { posix } from "node:path";
import test from "node:test";
import { setImmediate } from "node:timers/promises";

const web = new URL("../web/", import.meta.url);
const html = readFileSync(new URL("index.html", web), "utf8");
const entry = html.match(/<script\b[^>]*\bsrc=["']\/static\/([^"']+)["']/)?.[1];

test("从首页可加载全部静态资源，模块按功能单向依赖", () => {
    const allowed = {
        app: ["session", "jobs", "chat", "trace", "workspace"],
        chat: ["jobs", "trace"],
        trace: ["jobs"],
        session: [], jobs: [], workspace: [],
    };
    // 比较实际文件名，Windows 上也能发现 Linux 容器内会失效的大小写错误。
    const files = new Set(readdirSync(web, { recursive: true })
        .filter(path => /\.(js|css|svg)$/.test(path)).map(path => path.replaceAll("\\", "/")));
    const visited = new Set();
    function visit(file, parents = []) {
        assert.ok(files.has(file), `缺少静态资源 ${file}`);
        assert.ok(!parents.includes(file), `循环依赖 ${[...parents, file].join(" → ")}`);
        if (visited.has(file)) return;
        visited.add(file);
        if (!file.endsWith(".js")) return;

        const owner = file.split("/")[0];
        const code = readFileSync(new URL(file, web), "utf8");
        assert.ok(Object.hasOwn(allowed, owner), `未归类模块 ${file}`);
        if (owner === "session") assert.doesNotMatch(code, /\bdocument\b/, file);
        else assert.doesNotMatch(code, /\b(?:fetch|EventSource)\s*\(/, file);
        for (const [, ref] of code.matchAll(/\b(?:from\s+|import\s*\(?\s*)["']([^"']+)["']/g)) {
            assert.match(ref, /^\.{1,2}\//, file);
            const target = posix.join(posix.dirname(file), ref);
            const dependency = target.split("/")[0];
            assert.ok(owner === dependency || allowed[owner].includes(dependency), `${file} → ${target}`);
            visit(target, [...parents, file]);
        }
    }
    assert.equal(entry, "app/main.js");
    for (const [, path] of html.matchAll(/<(?:link|script|img)\b[^>]*\b(?:href|src)=["']([^"']+)["']/g)) {
        assert.match(path, /^\/static\//);
        visit(path.slice("/static/".length));
    }
    assert.deepEqual(visited, files, "存在首页没有加载的资源或旧入口");
});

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

const ok = value => ({ ok: true, json: async () => value });
const empty = { busy: false, active: false, jobs: [], messages: [] };
const text = node => [node.textContent || "", ...node.children.map(text)].join(" ");
const get = name => document.querySelector("#" + name);
const history = name => get("history").querySelector("#" + name);

function find(node, name) {
    if (node.className?.split(" ").includes(name)) return node;
    for (const child of node.children) {
        const match = find(child, name);
        if (match) return match;
    }
}

function setupDOM() {
    globalThis.document = new Element();
    document.createElement = () => new Element();
    globalThis.Option = class { constructor(label, value) { this.label = label; this.value = value; } };
    globalThis.ResizeObserver = class { observe() {} };
    const storage = new Map();
    globalThis.localStorage = { getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v) };
}

// 每个用例重新加载应用入口，避免复用上一轮会话、SSE 游标及事件处理器。
async function openApp(name, respond) {
    setupDOM();
    const streams = [], requests = [];
    let seq = 0;
    globalThis.EventSource = class extends Element {
        constructor(url) { super(); this.url = url; streams.push(this); }
        close() { this.closed = true; }
        emit(kind, data, id = String(++seq)) {
            this.listeners[kind]({ lastEventId: id, data: JSON.stringify(data) });
        }
    };
    globalThis.fetch = async (url, options) => {
        requests.push([options.method || "GET", url]);
        if (url === "/api/team") return ok({ leader: "Leader", members: [], modes: ["react", "plan"] });
        return respond(url, options);
    };
    await import(new URL(`${entry}?${name}`, web));
    await setImmediate();
    return { streams, requests, stream: streams[0] };
}

test("切换用户隔离请求、工作空间和迟到的旧订阅", async () => {
    const stale = Promise.withResolvers();
    const page = name => ({
        usage: { used_bytes: 5120, max_bytes: 10240, protected_bytes: 0 },
        files: [{ scope: "user", kind: "deliverable", result_id: name, name, created_at: 1, size_bytes: 128 }],
        next_offset: null,
    });
    const { stream, streams, requests } = await openApp("switch", url => {
        if (url.includes("/workspace?")) return url.endsWith("user_id=bob") ? ok(page("report")) : stale.promise;
        return ok(empty);
    });
    get("open-workspace").listeners.click();
    await setImmediate();
    get("user-id").value = "bob";
    get("session-form").listeners.input();
    assert.equal(get("send").disabled, true);
    get("session-form").submit();
    await setImmediate();
    assert.equal(stream.closed, true);
    assert.equal(streams[1].url, "/api/sessions/team-001/stream?user_id=bob");
    stream.emit("snapshot", { ...empty, busy: true });
    assert.equal(get("send").disabled, false);
    get("open-workspace").listeners.click();
    stale.resolve(ok(page("private")));
    await setImmediate();
    assert.equal(get("workspace-owner").textContent, "bob · team-001");
    const files = get("workspace-files").children;
    assert.equal(files.length, 1);
    assert.equal(files[0].children[2].href, "/api/sessions/team-001/workspace/report?user_id=bob");
    get("workspace-dialog").close();
    get("question").value = "Check";
    get("message-form").submit();
    await setImmediate();
    assert.deepEqual(requests.filter(([method]) => method === "POST"),
        [["POST", "/api/sessions/team-001/messages?user_id=bob"]]);
});

test("切换未完成时阻止审批，失败后恢复原会话", async () => {
    const pending = Promise.withResolvers();
    const view = {
        ...empty, busy: true, jobs: [{ job_id: "j", status: "waiting_approval" }],
        pending: { reply_id: "r", tool_call_id: "c", plans: ["first"] },
    };
    const { requests } = await openApp("approval", url => url.includes("/other?") ? pending.promise : ok(view));
    assert.equal(get("approve").disabled, false);
    get("session-id").value = "other";
    get("session-form").submit();
    for (const button of ["approve", "reject"]) {
        assert.equal(get(button).disabled, true);
        get(button).listeners.click();
    }
    pending.resolve({ ok: false, json: async () => ({ detail: "offline" }) });
    await setImmediate();
    assert.equal(get("session-id").value, "team-001");
    assert.equal(get("approve").disabled, false);
    assert.ok(requests.every(([method]) => method === "GET"));
});

test("审批等快照确认后才可提交，澄清选项和手填回答保留原调用标识", async () => {
    const pending = { reply_id: "r1", tool_call_id: "c1", title: "核对", plans: ["计划"] };
    const question = { reply_id: "r2", tool_call_id: "c2", question: "日期？", options: [{ id: "today", label: "今天" }] };
    const posts = [];
    const { stream } = await openApp("cards", (url, options) => {
        if (options.method === "POST") {
            const { request_id, ...body } = JSON.parse(options.body);
            posts.push({ url, request_id, body });
        }
        return ok(empty);
    });
    stream.emit("approval", pending);
    assert.equal(get("approve").disabled, true);
    get("approve").listeners.click();
    assert.equal(posts.length, 0);
    stream.emit("done", { ...empty, busy: true, pending });
    assert.equal(get("approve").disabled, false);
    get("approve").listeners.click();
    await setImmediate();
    stream.emit("snapshot", { ...empty, busy: true, clarification: question });
    get("choices").children[0].listeners.click();
    await setImmediate();
    const next = { ...question, tool_call_id: "c3", options: [] };
    stream.emit("snapshot", { ...empty, busy: true, clarification: next });
    get("clarification-text").value = " 明天 ";
    stream.emit("jobs_changed", { ...empty, busy: true, clarification: next });
    get("clarification").submit();
    await setImmediate();
    assert.deepEqual(posts.map(p => p.url), ["decision", "answer", "answer"]
        .map(action => `/api/sessions/team-001/${action}?user_id=local-user`));
    assert.deepEqual(posts.map(p => p.body), [
        { reply_id: "r1", tool_call_id: "c1", approved: true },
        { reply_id: "r2", tool_call_id: "c2", kind: "choice", value: "today" },
        { reply_id: "r2", tool_call_id: "c3", kind: "text", value: "明天" },
    ]);
    assert.equal(new Set(posts.map(p => p.request_id).filter(Boolean)).size, 3);
});

test("事件流区分连接中断和服务端错误，重连后恢复当前会话状态", async () => {
    const { stream } = await openApp("connection", () => ok(empty));
    stream.listeners.error({});
    assert.match(get("status").textContent, /连接中断/);
    stream.listeners.open();
    assert.equal(get("status").textContent, "");
    stream.emit("error", { detail: "任务已暂停" });
    assert.equal(get("status").textContent, "任务已暂停");
});

test("受保护身份锁定用户，切换会话始终使用已认证用户", async () => {
    const { streams } = await openApp("identity", url => url === "/api/identity"
        ? ok({ user_id: "alice", authenticated: true }) : ok(empty));
    assert.equal(get("user-id").disabled, true);
    assert.equal(get("user-id").value, "alice");
    assert.equal(get("identity-label").textContent, "已验证");
    assert.match(streams[0].url, /user_id=alice$/);
    get("user-id").value = "bob";
    get("session-id").value = "next";
    get("session-form").submit();
    await setImmediate();
    assert.match(streams[1].url, /next\/stream\?user_id=alice$/);
    assert.equal(get("user-id").disabled, true);
});

test("分页保留早期记录，精简帧不清空正文，切换后忽略迟到的旧页", async () => {
    const late = Promise.withResolvers();
    const msg = seq => ({ seq, role: "user", text: "text-" + seq });
    const head = { ...empty, messages: [msg(4), msg(5)], next_before: 4, message_jobs: [] };
    const { stream, requests } = await openApp("pages", url => {
        if (url.includes("/other?") || url === "/api/identity") return ok(empty);
        if (url.includes("/messages?before=4")) return ok({ messages: [msg(2), msg(3)], next_before: 2 });
        if (url.includes("/messages?before=2")) return late.promise;
        return ok(head);
    });
    const button = get("earlier-messages");
    assert.equal(button.hidden, false);
    button.listeners.click();
    await setImmediate();
    stream.emit("jobs_changed", { active: false, busy: true, jobs: [] });
    assert.match(text(get("messages")), /text-2.*text-3.*text-4.*text-5/);
    stream.emit("snapshot", { ...head, messages: [msg(5), msg(6)], next_before: 5 });
    assert.equal(get("messages").children.length, 5);
    assert.ok(!requests.some(([, url]) => url.includes("/jobs?")));
    button.listeners.click();
    get("session-id").value = "other";
    get("session-form").submit();
    await setImmediate();
    late.resolve(ok({ messages: [msg(1)], next_before: null }));
    await setImmediate();
    assert.equal(button.hidden, true);
    assert.equal(get("messages").children.length, 0);
});

test("只读协助按步骤授权，专家逐级追问不触发用户澄清", async () => {
    const step = { id: "s1", title: "核实", agent: "调度员", depends_on: [], status: "dispatched" };
    const job = {
        job_id: "job", status: "running", mode: "plan",
        plan: { phase: "executing", version: 1, steps: [
            step, { ...step, id: "s2", assistance: { enabled: true, allowed_agents: ["reader"] } },
        ] },
        assistance: [{ step_id: "s2", requester: "调度员", helper: "分析员", status: "need_information" }],
    };
    await openApp("ask", () => ok({ ...empty, jobs: [job], busy: true }));
    const jobs = text(get("jobs"));
    assert.equal(jobs.match(/计划授权/g)?.length, 1);
    assert.match(jobs, /s2.*可向 reader 请求只读协助.*分析员 → 调度员.*已向申请方追问/);
    assert.equal(get("clarification").hidden, true);
    assert.equal(get("approval").hidden, true);
    assert.equal(get("send").disabled, true);

    const { stepList } = await import("../web/trace/steps.js");
    const events = [
        { kind: "assistance_result", actor: "调度员", name: "分析员", content: "need_information\n哪一天？" },
        { kind: "report", actor: "调度员", name: "Leader", content: "请确认日期。" },
    ].map((event, seq) => ({ ...event, seq, status: "need_information" }));
    const host = new Element();
    stepList(host).render(events, { leader: "Leader", finished: true });
    assert.match(text(host), /分析员 向 调度员 追问.*哪一天.*向 Leader 追问/s);
    assert.doesNotMatch(text(host), /等待用户|向用户提问/);
});

test("工具调用与结果配对，专家回信不折叠，根任务结束只展示最终答复", async t => {
    const stamp = { agent: "Leader", event_turn_id: "t", root_job_id: "task" };
    const job = { job_id: "task", status: "running", mode: "react", question: "查进度" };
    const view = { ...empty, active: true, busy: true, turn_id: "t", jobs: [job] };
    const rows = [{ seq: 1, job_id: "t", span_id: "tool:a", actor: "专家", kind: "tool_call",
        name: "lookup", content: '{"project":"p1"}' }];
    const { stream } = await openApp("stream", url => ok(url.includes("/events?") ? rows.slice() : view));
    const chat = get("messages");
    const panel = find(chat, "turn-process");
    t.after(() => { panel.open = false; panel.listeners.toggle(); });
    assert.equal(panel.open, true);
    const step = find(panel, "run-step");
    step.open = true;
    stream.emit("answer_delta", { ...stamp, delta: "先核查" });
    stream.emit("activity", { ...stamp, kind: "tool", tool: "lookup" });
    assert.equal(find(chat, "turn-draft").hidden, true);
    stream.emit("answer_segment", { ...stamp, text: "先核查" });
    stream.emit("answer_delta", { ...stamp, delta: "拟稿" });
    stream.emit("answer_segment", { ...stamp, text: "拟稿" });
    stream.emit("answer_delta", { ...stamp, event_turn_id: "old", delta: "过期" });
    assert.equal(find(chat, "turn-draft").textContent, "拟稿");
    stream.emit("snapshot", view);
    stream.emit("answer_delta", { ...stamp, delta: "重连" });
    assert.equal(find(chat, "turn-draft").textContent, "重连");
    await setImmediate();
    rows.push({ ...rows[0], seq: 3, kind: "tool_result", content: "查询结果", status: "success" });
    stream.emit("trace_changed", stamp);
    await setImmediate();
    assert.equal(find(panel, "run-step"), step);
    assert.equal(step.open, true);
    assert.match(text(step), /p1.*查询结果/s);
    const messages = [
        { role: "user", text: job.question, root_job_id: "task" },
        { role: "assistant", text: "已分工", answer_text: "已分工", root_job_id: "task" },
        { role: "member", text: "专家结果", actor: "专家", root_job_id: "task" },
    ];
    stream.emit("done", { ...view, messages, agent: "专家", event_turn_id: "other" });
    await setImmediate();
    assert.equal(panel.open, true);
    assert.equal(find(chat, "turn-answer").hidden, true);
    messages.push({ role: "assistant", text: "查完了\n最终正文", answer_text: "最终正文", root_job_id: "task" });
    rows.push({ seq: 4, kind: "finish", actor: "Leader", content: "succeeded", status: "succeeded" });
    stream.emit("done", { ...empty, messages, jobs: [{ ...job, status: "succeeded" }] });
    await setImmediate();
    assert.equal(panel.open, false);
    assert.equal(find(chat, "turn-answer").textContent, "最终正文");
    assert.doesNotMatch(text(chat), /已分工|专家结果|查完了|拟稿/);
    assert.equal(get("send").disabled, false);
});

test("断线重连从历史序号补拉，过滤重复和其他任务的事件", { timeout: 3000 }, async t => {
    const job = { job_id: "current", mode: "react", status: "running" };
    const snapshot = { ...empty, busy: true, jobs: [job] };
    const row = { actor: "Leader", kind: "text", content: "result", timestamp: 3 };
    const calls = [];
    const pending = Promise.withResolvers();
    const tail = Promise.withResolvers();
    const { stream } = await openApp("replay", url => {
        if (url.includes("/jobs?")) return ok([job]);
        if (url.includes("/jobs/current?")) return ok(job);
        if (!url.includes("/jobs/current/events?")) return ok(snapshot);
        const after = Number(new URL(url, "http://local").searchParams.get("after"));
        calls.push(after);
        if (after === 0) return ok(Array.from({ length: 100 }, (_, i) => ({ ...row, seq: i + 1 })));
        if (after === 100) return ok([{ ...row, seq: 105, kind: "model_call", name: "校验" }]);
        if (after === 105) return pending.promise;
        tail.resolve();
        return ok([{ ...row, seq: 120, kind: "finish", content: "done" }]);
    });
    const log = history("timeline");
    get("open-history").listeners.click();
    t.after(() => get("history").close());
    await setImmediate();
    assert.deepEqual(calls, [0, 100]);
    assert.equal(log.children.length, 100);
    history("history-debug").listeners.click();
    assert.equal(log.children.length, 101);
    stream.emit("trace_changed", { root_job_id: "other" }, "redis:1-0");
    stream.emit("trace_changed", { root_job_id: "current" }, "redis:2-0");
    stream.emit("trace_changed", { root_job_id: "current" }, "redis:2-0");
    await setImmediate();
    assert.deepEqual(calls, [0, 100, 105]);
    stream.emit("snapshot", snapshot, "redis:2-0");
    job.status = "succeeded";
    pending.resolve(ok([{ ...row, seq: 105 }, { ...row, seq: 108, kind: "mail_wait" }]));
    await tail.promise;
    await setImmediate();
    assert.deepEqual(calls, [0, 100, 105, 108]);
    assert.equal(log.children.length, 103);
    assert.match(text(log), /等候回信.*任务结束.*done/s);
    assert.match(history("history-status").textContent, /已完成/);
});

test("嵌套协作与结构化重试按调用标识归组，保留失败证据和展开状态", async () => {
    setupDOM();
    const { stepList } = await import("../web/trace/steps.js");
    const { traceRows, groupEvents, retryLabel } = await import("../web/trace/rows.js");
    const start = (seq, job_id, actor, name, parent) => ({
        seq, kind: "start", job_id, actor, name, span_id: "job:" + job_id,
        parent_span_id: "job:" + parent, status: "running", content: "",
    });
    const lead = start(1, "leader", "Leader", "message", "root");
    const worker = start(20, "worker", "调度", "inbox", "leader");
    const helper = start(22, "helper", "物料", "assistance", "worker");
    const first = { ...lead, kind: "model_start", span_id: "model:first", turn_id: "turn", name: "首步决策" };
    const retry = { ...first, span_id: "model:second", attributes: { retry_of: first.span_id } };
    const decisions = [
        { ...first, seq: 10 },
        { ...first, seq: 11, kind: "model_call", status: "failed", attributes: { error_type: "ValidationError" } },
        { ...retry, seq: 14 },
        { ...retry, seq: 15, kind: "model_call", status: "succeeded", attributes: { ...retry.attributes, action: "delegate" } },
    ];
    assert.equal(retryLabel(groupEvents(decisions.slice(0, 3), true)[0]), "正在重试");
    assert.equal(groupEvents(decisions.map(e => e.seq >= 14 ? { ...e, turn_id: "other" } : e), true).length, 2);
    const events = [lead, ...decisions, worker, { ...worker, seq: 21, kind: "text", content: "补查" },
        helper, { ...helper, seq: 23, kind: "text", content: "资料" }];
    const raw = traceRows(events, { tree: false, debug: true });
    assert.deepEqual(raw.map(r => r.first.seq), events.map(e => e.seq));
    const rows = traceRows(events, { tree: true, debug: true });
    assert.equal(rows.find(r => r.first.seq === 23).branch.parent.id, "worker");
    const container = new Element();
    const list = stepList(container);
    const options = { leader: "Leader", finished: false };
    assert.equal(list.render(events, options), 3);
    const step = find(container, "run-step");
    assert.equal(step.dataset.state, "recovered");
    assert.match(text(step), /首步决策 · 委派专家.*重试后成功.*第 1 次.*第 2 次/s);
    const expert = find(container, "work-branch").children[1].children.find(n => n.dataset.job === "worker");
    expert.open = false;
    step.open = true;
    list.render([...events, { ...worker, seq: 24, kind: "resume" }], options);
    assert.equal(expert.open, false);
    assert.equal(find(container, "run-step"), step);
    assert.equal(step.open, true);
    find(container, "branch-toggle").listeners.click();
    assert.equal(container.dataset.structure, "true");
    assert.equal(expert.open, true);
    find(container, "branch-toggle").listeners.click();
    assert.equal(expert.open, false);
});

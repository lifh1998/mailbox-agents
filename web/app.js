// GET 加载会话快照，POST 受理操作，SSE 推送跨轮次的进度与最终视图。

import { modePicker } from "./modes.js";
import { jobLabels, renderJobs } from "./jobs.js";
import { sessionStream } from "./session-stream.js";
import { waitingOn } from "./assistance.js";
import { conversation } from "./conversation.js";
import { historyDrawer } from "./history.js";
import { SessionScope } from "./session.js";
import { chatViewport, sessionDetails } from "./viewport.js";
import { workspaceDrawer } from "./workspace.js";

const modes = modePicker(document.querySelector("#mode-picker"));
let submitting = false;
let switching = true;
let sessionChange = 0;
let leaderName = "Leader";

const ui = {
    sessionForm: document.querySelector("#session-form"),
    userId: document.querySelector("#user-id"),
    sessionId: document.querySelector("#session-id"),
    newSession: document.querySelector("#new-session"),
    welcome: document.querySelector("#welcome"),
    suggestions: document.querySelector("#suggestions"),
    messages: document.querySelector("#messages"),
    clarification: document.querySelector("#clarification"),
    prompt: document.querySelector("#clarification-title"),
    choices: document.querySelector("#choices"),
    answerLabel: document.querySelector("#answer-label"),
    answerText: document.querySelector("#clarification-text"),
    approval: document.querySelector("#approval"),
    approvalTitle: document.querySelector("#approval-title"),
    approvalSummary: document.querySelector("#approval-summary"),
    plans: document.querySelector("#approval-plans"),
    approve: document.querySelector("#approve"),
    reject: document.querySelector("#reject"),
    jobsPanel: document.querySelector("#jobs-panel"),
    jobs: document.querySelector("#jobs"),
    messageForm: document.querySelector("#message-form"),
    question: document.querySelector("#question"),
    send: document.querySelector("#send"),
    status: document.querySelector("#status"),
    team: document.querySelector("#team"),
    history: document.querySelector("#open-history"),
    workspace: document.querySelector("#open-workspace"),
};

const viewport = chatViewport(document.querySelector("#chat-history"));
const sidePanel = sessionDetails(ui.jobs);
let current = SessionScope.restore();
let snapshot = null;
let leaderActive = false;
let working = [];
let authenticatedUser = null;
let lastRequest = null;
const stoppingJobs = new Set();

function changingScope() {
    return switching || !current.matches(ui.userId.value, ui.sessionId.value);
}

async function request(url, body) {
    const options = body ? {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
    } : {};
    const response = await fetch(url, options);
    if (!response.ok) {
        const problem = await response.json().catch(() => null);
        const detail = typeof problem?.detail === "string" ? problem.detail : "请求失败，请稍后重试。";
        throw Object.assign(new Error(detail), { status: response.status });
    }
    return response.json();
}

async function submit(url, body) {
    const key = JSON.stringify([url, body]);
    if (lastRequest?.key !== key) lastRequest = { key, id: crypto.randomUUID() };
    const submission = lastRequest;
    submitting = true;
    updateControls();
    try {
        const result = await request(url, { ...body, request_id: submission.id });
        if (lastRequest === submission) lastRequest = null;
        viewport.latest();
        return result;
    } finally {
        // 即使 202 早于 SSE 或另一个窗口已提交，也重新对账一次。
        const cursor = subscription.cursor;
        const previousView = snapshot;
        const latest = await request(current.url()).catch(() => null);
        // 丢失终态时对账快照会沿用旧游标，迟到的 GET 同样不能覆盖这个新视图。
        if (latest && cursor === subscription.cursor && previousView === snapshot) {
            renderState(latest);
            viewport.refresh();
            showStatus(latest);
        }
        submitting = false;
        updateControls();
    }
}

function setStatus(text = "", isError = false) {
    ui.status.textContent = text;
    ui.status.classList.toggle("error", isError);
}

function showStatus(view) {
    const waiting = waitingOn(view);
    if (view?.clarification) setStatus("请回答上方问题，协调员将继续处理。");
    else if (view?.pending) setStatus("请核对操作内容并选择同意或拒绝。");
    else if (view?.busy && waiting && waiting.status !== "cancelling") {
        setStatus(`${waiting.requester} 正在等待 ${waiting.helper} 的只读协助。`);
    }
    else if (!view?.busy && view?.jobs?.[0]?.status === "failed" && !view.jobs[0].question) {
        const reason = view.jobs[0].last_error || "重试前请先核对执行日志。";
        setStatus(`上次任务未完成。${reason}`, true);
    }
    else setStatus(view?.busy ? "团队正在处理…" : "");
}

function updateControls() {
    const opening = submitting || switching;
    const locked = opening || changingScope();
    const canAsk = Boolean(snapshot) && !locked && !leaderActive && !snapshot.busy;
    modes.update(!canAsk, snapshot?.busy ? snapshot.jobs?.[0] : null);
    for (const element of ui.clarification.elements) {
        element.disabled = locked || !snapshot?.clarification;
    }
    ui.send.disabled = !canAsk;
    ui.question.disabled = !canAsk;
    for (const button of ui.jobs.querySelectorAll("[data-refill]")) button.disabled = !canAsk;
    for (const button of ui.suggestions.children) button.disabled = !canAsk;
    const canDecide = Boolean(snapshot?.pending) && approvalKey(snapshot.pending) === ui.approval.dataset.key && !locked;
    ui.approve.disabled = !canDecide;
    ui.reject.disabled = !canDecide;
    ui.userId.disabled = opening || Boolean(authenticatedUser);
    ui.sessionId.disabled = opening;
    ui.sessionForm.querySelector("button").disabled = opening;
    ui.newSession.disabled = opening;
    ui.history.disabled = ui.workspace.disabled = changingScope() || !snapshot;
}

function renderTeam(profile) {
    leaderName = profile.leader;
    modes.enable(profile.modes);
    ui.history.hidden = !profile.modes;
    const examples = profile.examples || [];
    ui.suggestions.hidden = examples.length === 0;
    ui.suggestions.replaceChildren(...examples.map(({ label, text }) => {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = label;
        button.disabled = true;
        button.addEventListener("click", () => {
            ui.question.value = text;
            ui.question.focus();
        });
        return button;
    }));
    const roles = [{ name: leaderName, description: "对话与协调" }, ...profile.members];
    ui.team.replaceChildren(...roles.map(({ name, description }) => {
        const row = document.createElement("li");
        row.dataset.member = name;
        const mark = document.createElement("span");
        mark.className = `role-mark ${name === leaderName ? "leader" : "explain"}`;
        mark.setAttribute("aria-hidden", "true");
        mark.textContent = [...name][0] || "A";
        const label = document.createElement("div");
        label.textContent = name;
        if (name !== leaderName) {
            const role = document.createElement("span");
            role.className = "expert-label";
            role.textContent = "专家 Agent";
            label.append(role);
        }
        if (description) {
            const detail = document.createElement("small");
            detail.textContent = description;
            label.append(detail);
        }
        const badge = document.createElement("span");
        badge.className = "working-badge";
        badge.textContent = "处理中";
        badge.hidden = true;
        row.append(mark, label, badge);
        return row;
    }));
}

function updateBadges() {
    ui.team.querySelectorAll("[data-member]").forEach((li) => {
        const name = li.dataset.member;
        const on = name === leaderName ? leaderActive : working.includes(name);
        li.querySelector(".working-badge").hidden = !on;
    });
}

function renderClarification(item) {
    ui.clarification.hidden = !item;
    const key = item ? JSON.stringify([current, item.reply_id, item.tool_call_id]) : "";
    if (ui.clarification.dataset.key === key) return;
    ui.clarification.dataset.key = key;
    ui.answerText.value = "";
    ui.choices.replaceChildren();
    if (!item) {
        ui.prompt.textContent = "";
        return;
    }
    ui.prompt.textContent = item.question;
    ui.answerLabel.textContent = item.options.length ? "或输入自己的回答" : "你的回答";
    for (const option of item.options) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = option.label;
        button.addEventListener("click", () => answer("choice", option.id));
        ui.choices.append(button);
    }
    viewport.refresh();
}

function approvalKey(item) {
    return item ? JSON.stringify([current, item.reply_id, item.tool_call_id]) : "";
}

function renderApproval(pending) {
    ui.approval.dataset.key = approvalKey(pending);
    ui.approval.hidden = !pending;
    if (!pending) {
        ui.approvalTitle.textContent = "";
        ui.approvalSummary.textContent = "";
        ui.plans.replaceChildren();
        return;
    }
    ui.approvalTitle.textContent = pending.title;
    ui.approvalSummary.textContent = pending.summary;
    ui.plans.replaceChildren(...pending.plans.map((plan) => {
        const content = document.createElement("p");
        content.textContent = plan;
        return content;
    }));
}

function updateJobs(jobs) {
    renderJobs(ui, sidePanel, { stoppingJobs, cancelJob, locked: changingScope() }, jobs);
}

async function cancelJob(jobId) {
    if (changingScope()) return;
    const session = current;
    stoppingJobs.add(jobId);
    updateJobs(snapshot?.jobs);
    try {
        await request(session.url(`/jobs/${encodeURIComponent(jobId)}/cancel`), {});
    } catch (error) {
        if (session === current) setStatus(error.message, true);
    } finally {
        stoppingJobs.delete(jobId);
        if (session === current) updateJobs(snapshot?.jobs);
    }
}

const chat = conversation(ui.messages, request, viewport, jobLabels);

function renderState(view) {
    snapshot = view;
    ui.welcome.hidden = Boolean(chat.render(current, view, leaderName) || view.pending || view.clarification);
    leaderActive = view.active;
    working = view.working || [];
    updateJobs(view.jobs);
    renderClarification(view.clarification);
    renderApproval(view.pending);
    updateControls();
    updateBadges();
}

async function send(text) {
    if (!text || submitting || changingScope() || leaderActive || !snapshot || snapshot.busy) return;
    setStatus("提交中…");
    try {
        await submit(current.url("/messages"), { text, mode: modes.value });
        ui.question.value = "";
    } catch (error) {
        setStatus(error.message, true);
    }
}

async function answer(kind, value) {
    const item = snapshot?.clarification;
    if (!item || submitting || changingScope()) return;
    if (!value) return setStatus("请输入回答。", true);
    setStatus("正在提交回答…");
    try {
        await submit(current.url("/answer"), {
            reply_id: item.reply_id, tool_call_id: item.tool_call_id, kind, value,
        });
    } catch (error) {
        if (snapshot?.clarification?.tool_call_id !== item.tool_call_id) return;
        setStatus(error.message, true);
    }
}

async function decide(approved) {
    const item = snapshot?.pending;
    if (!item || submitting || changingScope() || approvalKey(item) !== ui.approval.dataset.key) return;
    setStatus("正在提交审批…");
    try {
        await submit(current.url("/decision"), {
            reply_id: item.reply_id, tool_call_id: item.tool_call_id,
            approved,
        });
    } catch (error) {
        if (approvalKey(snapshot?.pending) !== approvalKey(item)) return;
        setStatus(error.message, true);
    }
}

async function openSession(next) {
    if (submitting) return;
    const change = ++sessionChange;
    // 切换成功前仍保留旧会话和订阅，禁止对旧快照发起任何新操作。
    switching = true;
    updateControls();
    updateJobs(snapshot?.jobs);
    setStatus("正在读取会话…");
    try {
        next.validate();
        const view = await request(next.url());
        if (change !== sessionChange) return;
        next.remember();
        workspace.close();
        executionHistory.close();
        subscription.detach();
        current = next;
        lastRequest = null;
        ui.question.value = "";
        modes.restore(view.jobs?.[0]);
        renderState(view);
        showStatus(view);
        viewport.latest();
        subscription.attach(current, leaderName);
    } catch (error) {
        if (change === sessionChange) setStatus(error.message, true);
    } finally {
        if (change === sessionChange) {
            ui.userId.value = current.user;
            ui.sessionId.value = current.session;
            switching = false;
            updateJobs(snapshot?.jobs);
            updateControls();
        }
    }
}

const executionHistory = historyDrawer(request, jobLabels);
const workspace = workspaceDrawer(request);
const subscription = sessionStream({
    chat, viewport, executionHistory, onOpen: () => showStatus(snapshot), renderState, showStatus, setStatus,
    renderClarification, renderApproval, updateControls,
});
ui.history.addEventListener("click", () => { if (!changingScope()) executionHistory.open(current); });
ui.workspace.addEventListener("click", () => { if (!changingScope()) workspace.open(current); });
ui.userId.value = current.user;
ui.sessionId.value = current.session;
ui.sessionForm.addEventListener("input", () => {
    updateControls();
    updateJobs(snapshot?.jobs);
    if (changingScope()) setStatus("点击「打开」后切换用户或会话。");
    else showStatus(snapshot);
});
ui.clarification.addEventListener("submit", (event) => {
    event.preventDefault();
    answer("text", ui.answerText.value.trim());
});
ui.sessionForm.addEventListener("submit", (event) => {
    event.preventDefault();
    openSession(new SessionScope(authenticatedUser || ui.userId.value, ui.sessionId.value));
});
ui.newSession.addEventListener("click", () => openSession(new SessionScope(authenticatedUser || ui.userId.value, `team-${crypto.randomUUID()}`)));
ui.messageForm.addEventListener("submit", (event) => {
    event.preventDefault();
    send(ui.question.value.trim());
});
ui.question.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        ui.messageForm.requestSubmit();
    }
});
ui.approve.addEventListener("click", () => decide(true));
ui.reject.addEventListener("click", () => decide(false));
// 身份与团队资料加载完成前不接受会话操作。
updateControls();
try {
    const identity = await request("/api/identity").catch(error => {
        if (error.status !== 404) throw error;
        return null;
    });
    if (identity?.authenticated) {
        authenticatedUser = identity.user_id;
        current = SessionScope.restore(authenticatedUser);
        ui.userId.value = current.user;
        ui.userId.disabled = true;
        ui.userId.title = "当前用户已通过身份验证";
        document.querySelector("#identity-label").textContent = "已验证";
        ui.sessionId.value = current.session;
    }
    renderTeam(await request("/api/team"));
    await openSession(current);
} catch (error) {
    setStatus(error.message, true);
}

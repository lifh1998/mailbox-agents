// GET 加载会话快照，POST 受理操作，SSE 推送跨轮次的进度与最终视图。
import { request } from "../session/http.js";
import { SessionScope } from "../session/scope.js";
import { sessionStream } from "../session/stream.js";
import { messageComposer } from "../chat/composer.js";
import { conversation } from "../chat/conversation.js";
import { interactionCards, interactionKey } from "../chat/interactions.js";
import { chatViewport } from "../chat/viewport.js";
import { waitingOn } from "../jobs/assistance.js";
import { renderJobs } from "../jobs/list.js";
import { sessionDetails } from "../jobs/sidebar.js";
import { renderTeam, updateBadges } from "../jobs/team.js";
import { historyDrawer } from "../trace/history.js";
import { workspaceDrawer } from "../workspace/drawer.js";
import { sessionEvents } from "./events.js";

const ui = {
    sessionForm: document.querySelector("#session-form"),
    userId: document.querySelector("#user-id"),
    sessionId: document.querySelector("#session-id"),
    newSession: document.querySelector("#new-session"),
    welcome: document.querySelector("#welcome"),
    messages: document.querySelector("#messages"),
    jobsPanel: document.querySelector("#jobs-panel"),
    jobs: document.querySelector("#jobs"),
    status: document.querySelector("#status"),
    team: document.querySelector("#team"),
    history: document.querySelector("#open-history"),
    workspace: document.querySelector("#open-workspace"),
};

const viewport = chatViewport(document.querySelector("#chat-history"));
const sidePanel = sessionDetails(ui.jobs);
const composer = messageComposer(send);
const cards = interactionCards({ answer, decide, viewport });
const chat = conversation(ui.messages, request, viewport);
const executionHistory = historyDrawer(request);
const workspace = workspaceDrawer(request);
const subscription = sessionStream();

let submitting = false;
let switching = true;
let sessionChange = 0;
let leaderName = "Leader";
let current = SessionScope.restore();
let snapshot = null;
let authenticatedUser = null;
let lastRequest = null;
const stoppingJobs = new Set();

function changingScope() {
    return switching || !current.matches(ui.userId.value, ui.sessionId.value);
}

function canAsk() {
    return Boolean(snapshot) && !submitting && !changingScope() && !snapshot.active && !snapshot.busy;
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
    const enabled = canAsk();
    composer.update(enabled, snapshot?.busy ? snapshot.jobs?.[0] : null);
    cards.update(current, snapshot, locked);
    for (const button of ui.jobs.querySelectorAll("[data-refill]")) button.disabled = !enabled;
    ui.userId.disabled = opening || Boolean(authenticatedUser);
    ui.sessionId.disabled = opening;
    ui.sessionForm.querySelector("button").disabled = opening;
    ui.newSession.disabled = opening;
    ui.history.disabled = ui.workspace.disabled = changingScope() || !snapshot;
}

function updateJobs(jobs = []) {
    ui.jobsPanel.hidden = jobs.length === 0;
    renderJobs(ui.jobs, jobs, {
        stoppingJobs, cancelJob, locked: changingScope(), canAsk: canAsk(),
        onRefill(text) {
            sidePanel.close();
            composer.refill(text);
        },
    });
    sidePanel.fitPreview();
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

function renderState(view) {
    snapshot = view;
    ui.welcome.hidden = Boolean(chat.render(current, view, leaderName) || view.pending || view.clarification);
    updateJobs(view.jobs);
    cards.renderClarification(current, view.clarification);
    cards.renderApproval(current, view.pending);
    updateControls();
    updateBadges(ui.team, leaderName, view);
}

async function send(text, mode) {
    if (!text || !canAsk()) return;
    setStatus("提交中…");
    try {
        await submit(current.url("/messages"), { text, mode });
        composer.clear();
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
    if (submitting || changingScope() || !cards.matchesApproval(current, item)) return;
    setStatus("正在提交审批…");
    try {
        await submit(current.url("/decision"), {
            reply_id: item.reply_id, tool_call_id: item.tool_call_id,
            approved,
        });
    } catch (error) {
        if (interactionKey(current, snapshot?.pending) !== interactionKey(current, item)) return;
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
        chat.reset();
        current = next;
        lastRequest = null;
        composer.reset(view.jobs?.[0]);
        renderState(view);
        showStatus(view);
        viewport.latest();
        subscription.attach(current, sessionEvents({
            current, leaderName, chat, viewport, executionHistory, cards,
            onOpen: () => showStatus(snapshot), renderState, showStatus, setStatus, updateControls,
        }));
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
ui.sessionForm.addEventListener("submit", (event) => {
    event.preventDefault();
    openSession(new SessionScope(authenticatedUser || ui.userId.value, ui.sessionId.value));
});
ui.newSession.addEventListener("click", () => openSession(new SessionScope(authenticatedUser || ui.userId.value, `team-${crypto.randomUUID()}`)));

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
    const profile = await request("/api/team");
    leaderName = profile.leader;
    ui.history.hidden = !profile.modes;
    composer.configure(profile);
    renderTeam(ui.team, profile);
    await openSession(current);
} catch (error) {
    setStatus(error.message, true);
}

import { readEventPages } from "./event-pages.js";
import { stepList } from "./steps.js";

const terminal = new Set(["succeeded", "failed", "interrupted", "cancelled"]);
const fallbackInterval = 1800;

function element(tag, className, text = "") {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
}

export function messageNode(message, leader) {
    const { role, text, actor } = message;
    const node = element(role === "member" ? "details" : "article", "message " + role);
    const name = role === "user" ? "你" : leader;
    node.append(role === "member" ? element("summary", "", actor + " 的回信") : element("strong", "", name),
        element("p", "", text));
    return node;
}

// 每个根任务独享展开状态、游标和正在生成的文字。专家结算不会关闭整个过程。
export function chatTurn({ owner, id, request, leader, labels, viewport }) {
    const node = element("section", "chat-turn");
    node.dataset.root = id;
    const question = messageNode({ role: "user", text: "" }, leader);
    const reply = element("div", "turn-reply");
    const process = element("details", "turn-process");
    const heading = element("summary", "turn-heading");
    const title = element("span", "turn-title");
    const info = element("span", "turn-info");
    const rows = element("div", "turn-steps");
    const steps = stepList(rows);
    const notice = element("div", "turn-note");
    const current = element("div", "turn-current");
    const draft = element("div", "turn-draft");
    const answer = element("div", "turn-answer");
    const issue = element("div", "turn-issue");
    const author = element("strong", "turn-author", leader);
    heading.append(title, info);
    process.append(heading, rows, notice, current, draft);
    reply.append(author, process, answer, issue);
    node.append(question, reply);

    const events = [];
    let status, finalText = "", turnId, activity = "", confirmed = "", delta = "";
    let stopped = false, loading = false, dirty = false, complete = false;
    let timer, count = 0, draftOffset = 0, finishing = false;

    function liveText() {
        return (confirmed + delta).slice(draftOffset);
    }

    function streamText() {
        const text = liveText();
        draft.hidden = !text;
        draft.textContent = text;
        current.hidden = terminal.has(status) || Boolean(text);
        current.textContent = activity || labels[status] || "正在处理";
    }

    function describe() {
        const elapsed = events.at(-1)?.kind === "finish" ? events.at(-1).duration_ms : null;
        const duration = Number.isFinite(elapsed) ? (elapsed / 1000).toFixed(1) + " 秒" : "";
        title.textContent = terminal.has(status) ? "执行过程" : "正在执行";
        if (status === "waiting_approval" || status === "waiting_user_input") title.textContent = labels[status];
        info.textContent = [count && count + " 步", duration].filter(Boolean).join(" · ");
    }

    function renderSteps() {
        count = steps.render(events, { finalText, leader, liveText: liveText(), finished: terminal.has(status) });
        describe();
    }

    async function refresh() {
        clearTimeout(timer);
        if (stopped || (!process.open && !finishing) || complete) return;
        if (loading) {
            dirty = true;
            return;
        }
        loading = true;
        dirty = false;
        const previous = events.length;
        const ended = terminal.has(status);
        let retry = false;
        try {
            await readEventPages(request, owner, id, events.at(-1)?.seq || 0,
                () => !stopped, event => events.push(event));
            if (stopped) return;
            complete = ended || events.at(-1)?.kind === "finish";
            notice.textContent = "";
        } catch {
            retry = true;
            notice.textContent = "步骤暂时无法加载，正在重试…";
        } finally {
            loading = false;
            if (!stopped && (process.open || finishing)) {
                if (previous !== events.length || complete) renderSteps();
                if (!retry && complete && !count) notice.textContent = "本轮没有更多可回放的步骤。";
                if (!terminal.has(status)) viewport.refresh();
                if (ended) finishing = false;
                if (!complete && (process.open || finishing)) {
                    timer = setTimeout(refresh, dirty ? 0 : retry ? 4000 : fallbackInterval);
                }
            }
        }
    }

    process.addEventListener("toggle", () => {
        if (stopped) return;
        if (!process.open) {
            if (!finishing) clearTimeout(timer);
            return;
        }
        renderSteps();
        if (!events.length && terminal.has(status)) {
            notice.textContent = complete ? "本轮没有更多可回放的步骤。" : "正在读取步骤…";
        }
        refresh();
    });

    function update(job, input, final, activeTurn) {
        const next = job.status;
        const ended = terminal.has(next);
        const changed = next !== status;
        const starting = status === undefined;
        status = next;
        node.dataset.status = status;
        question.hidden = !input;
        question.children[1].textContent = input || "";
        if (starting) process.open = !ended;
        if (!starting && changed && status === "succeeded") {
            finishing = process.open && !complete;
            process.open = false;
        }
        if (ended || turnId !== activeTurn) {
            confirmed = delta = "";
            draftOffset = 0;
        }
        if (changed || turnId !== activeTurn) activity = "";
        turnId = activeTurn;
        finalText = status === "succeeded" ? final : "";
        answer.hidden = !finalText;
        answer.textContent = finalText;
        issue.hidden = !ended || status === "succeeded";
        issue.textContent = issue.hidden ? "" : [labels[status], job.last_error].filter(Boolean).join(" · ");
        streamText();
        describe();
        if (ended && changed) {
            clearTimeout(timer);
            if (events.length) renderSteps();
        }
        if (finishing || (process.open && (changed || !events.length))) refresh();
    }

    return {
        node, update, refresh,
        resetDraft() {
            confirmed = delta = activity = "";
            draftOffset = 0;
            streamText();
        },
        progress(text, data) {
            if (terminal.has(status)) return;
            if (data.agent === leader) {
                if (data.event_turn_id && data.event_turn_id !== turnId) return;
                // 同一轮可多次调用模型。工具执行后，新正文从下一段开始。
                // 保留原始段缓冲，因为内存总线还会合并回放已收到的增量。
                if (data.kind === "tool") draftOffset = confirmed.length + delta.length;
            }
            activity = text;
            streamText();
        },
        append(event, segment) {
            if (terminal.has(status) || !turnId || (event.event_turn_id || event.turn_id) !== turnId) return;
            if (segment) {
                // 回放段包含刚收到的增量，用整段替换临时缓冲。
                confirmed += event.text;
                delta = "";
            } else delta += event.delta;
            streamText();
        },
        stop() {
            stopped = true;
            clearTimeout(timer);
        },
    };
}

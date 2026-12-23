import { chatTurn, messageNode } from "./turn.js";
import { messagePages } from "./message-pages.js";

// 同一次提问可能经历多次 Leader 回复、审批和澄清。消息只按根任务 ID 归组。
export function conversation(host, request, viewport, labels) {
    const turns = new Map();
    const jobs = new Map();
    let owner, latest, leader, active, archive;
    const earlier = document.querySelector("#earlier-messages");
    const pages = messagePages(earlier, request, viewport, (summaries) => {
        for (const job of summaries) if (!jobs.has(job.job_id)) jobs.set(job.job_id, job);
        render(owner, latest, leader);
    });
    earlier.addEventListener("click", () => pages.load(owner));

    function reset() {
        for (const turn of turns.values()) turn.stop();
        turns.clear();
        jobs.clear();
        pages.reset();
        owner = latest = active = archive = null;
        host.replaceChildren();
    }

    async function loadArchive(scope) {
        // 仅为尚未支持分页的旧服务补齐历史任务。
        try {
            const list = await request(scope.url("/jobs"));
            if (owner !== scope) return;
            for (const job of list) {
                if (!jobs.has(job.job_id)) jobs.set(job.job_id, job);
            }
            render(scope, latest, leader);
        } catch {
            if (owner === scope) archive = null;
        }
    }

    function render(scope, view, name) {
        if (scope !== owner) reset();
        owner = scope;
        latest = view;
        leader = name;
        for (const job of view.message_jobs || []) jobs.set(job.job_id, job);
        for (const job of view.jobs || []) jobs.set(job.job_id, job);
        const byRoot = new Map();
        const order = [];
        for (const message of pages.merge(view)) {
            const id = message.root_job_id;
            if (!id) {
                order.push(message);
                continue;
            }
            if (!byRoot.has(id)) {
                byRoot.set(id, []);
                order.push(id);
            }
            byRoot.get(id).push(message);
        }
        const running = view.busy && view.jobs?.[0];
        // 接受请求到首次保存消息之间也可能取消或失败。快照的任务按新到旧排列。
        let before = order.length;
        for (const job of view.jobs || []) {
            if (byRoot.has(job.job_id)) {
                before = order.indexOf(job.job_id);
            } else if (job.question && job.status !== "succeeded") {
                order.splice(before, 0, job.job_id);
                byRoot.set(job.job_id, []);
            }
        }
        const nodes = [];
        let missing = false;
        active = null;
        for (const entry of order) {
            if (typeof entry !== "string") {
                nodes.push(messageNode(entry, leader));
                continue;
            }
            const messages = byRoot.get(entry);
            const job = jobs.get(entry);
            if (!job) {
                missing = true;
                // 网络异常或早期数据缺少根任务时，至少保留原始会话内容。
                nodes.push(...messages.map(message => messageNode(message, leader)));
                continue;
            }
            if (!turns.has(entry)) {
                turns.set(entry, chatTurn({ owner, id: entry, request, leader, labels, viewport }));
            }
            const turn = turns.get(entry);
            const input = job.question || messages.find(m => m.role === "user")?.text;
            const last = messages.findLast(m => m.role === "assistant");
            const final = last?.answer_text === undefined ? last?.text : last.answer_text;
            if (entry === running?.job_id) active = turn;
            turn.update(job, input, final || "", active === turn && view.active ? view.turn_id : null);
            nodes.push(turn.node);
        }
        for (const [id, turn] of turns) {
            if (!byRoot.has(id)) {
                turn.stop();
                turns.delete(id);
            }
        }
        if (host.children.length !== nodes.length || nodes.some((n, i) => host.children[i] !== n)) {
            host.replaceChildren(...nodes);
        }
        if (missing && view.messages && !view.message_jobs && !archive) archive = loadArchive(owner);
        return nodes.length;
    }

    function target(id) {
        return id ? turns.get(id) : active;
    }

    return {
        render, reset,
        resetDraft() { active?.resetDraft(); },
        refresh(id) { target(id)?.refresh(); },
        progress(data, text) {
            const turn = target(data.root_job_id);
            if (!turn || turn !== active) return;
            turn.progress(text, data);
            viewport.refresh();
        },
        stream(data, segment) {
            const turn = target(data.root_job_id);
            if (!turn || turn !== active) return;
            turn.append(data, segment);
            viewport.refresh();
        },
    };
}

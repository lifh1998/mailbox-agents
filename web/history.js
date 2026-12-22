import { modeName } from "./modes.js";
import { assistanceView } from "./assistance.js";
import { traceRows } from "./trace.js";
import { traceEntry } from "./trace-entry.js";
import { readEventPages } from "./event-pages.js";
import { branchView } from "./branches.js";

const finished = new Set(["succeeded", "interrupted", "cancelled", "failed"]);
const pollInterval = 1800;

// 订阅只作刷新提示。历史游标始终取自本次任务已读取的持久化事件，不使用 SSE 的游标。
export function historyDrawer(request, statuses) {
    const panel = document.querySelector("#history");
    const tasks = panel.querySelector("#history-tasks");
    const actors = panel.querySelector("#history-actors");
    const timeline = panel.querySelector("#timeline");
    const message = panel.querySelector("#history-status");
    const assistance = panel.querySelector("#history-assistance");
    const order = panel.querySelector("#history-order");
    const overview = panel.querySelector("#history-overview");
    const debugButton = panel.querySelector("#history-debug");
    let dialog;
    let active;
    let debug = false;

    function stop() {
        clearTimeout(active?.timer);
        active = null;
        timeline.replaceChildren();
        assistance.replaceChildren();
        assistance.hidden = true;
        actors.replaceChildren(new Option("全部角色", ""));
        actors.value = "";
        message.textContent = "";
    }

    function render() {
        if (!active?.job) return;
        const { job, events } = active;
        const tree = order.value !== "time";
        const rows = traceRows(events, { tree, debug, actor: actors.value });
        const nodes = new Map();
        const scrollTop = timeline.scrollTop;
        active.layout(rows, row => {
            const seq = row.first.seq;
            const previous = active.nodes.get(seq);
            if (previous && previous.last === row.events.at(-1) && previous.debug === debug && previous.tree === tree) {
                nodes.set(seq, previous);
                return previous.item;
            }
            const item = traceEntry(row, statuses, debug);
            if (previous) item.open = previous.item.open;
            nodes.set(seq, { item, last: row.events.at(-1), debug, tree });
            return item;
        }, { finished: finished.has(job.status), filtered: Boolean(actors.value) });
        active.nodes = nodes;
        timeline.scrollTop = scrollTop;
        const status = statuses[job.status] || job.status;
        const count = rows.length ? `显示 ${rows.length} 项` : "当前筛选无记录";
        message.textContent = events.length
            ? `${modeName(job)} · ${status} · 共 ${events.length} 条记录 · ${count}`
            : "这项任务暂无可回放的记录。";
    }

    function setDebug(value) {
        debug = value;
        debugButton.setAttribute("aria-pressed", String(value));
        overview.setAttribute("aria-pressed", String(!value));
        render();
    }

    function addEvent(target, event) {
        if (event.seq <= target.after) return;
        const helper = event.kind.startsWith("assistance_") && event.name;
        for (const name of [event.actor, helper]) {
            if (name && !target.actors.has(name)) {
                actors.add(new Option(name, name));
                target.actors.add(name);
            }
        }
        target.events.push(event);
        target.after = event.seq;
    }

    async function load(target) {
        if (active !== target) return;
        clearTimeout(target.timer);
        if (target.loading) {
            target.dirty = true;
            return;
        }
        target.loading = true;
        target.dirty = false;
        let delay;
        try {
            const path = "/jobs/" + encodeURIComponent(target.id);
            // 先查状态再读尾页。见到终态时，同一事务提交的尾部已经可见。
            const job = await request(target.owner.url(path));
            if (active !== target) return;
            assistance.replaceChildren();
            assistance.hidden = !job.assistance?.length;
            if (!assistance.hidden) assistance.append(assistanceView(job.assistance));
            const changed = job.status !== target.job?.status || job.mode !== target.job?.mode;
            target.job = job;
            await readEventPages(request, target.owner, target.id, target.after,
                () => active === target, event => addEvent(target, event));
            if (active !== target) return;
            if (changed || target.rendered !== target.after || target.retry) render();
            target.rendered = target.after;
            target.retry = false;
            if (!finished.has(job.status)) delay = pollInterval;
        } catch (error) {
            if (active !== target) return;
            message.textContent = error.message;
            target.retry = true;
            if (error.status !== 404) delay = 4000;
        } finally {
            target.loading = false;
            if (active === target) {
                if (target.dirty && !target.retry) delay = 0;
                if (delay !== undefined) target.timer = setTimeout(() => load(target), delay);
            }
        }
    }

    function followTask() {
        stop();
        timeline.scrollTop = 0;
        message.textContent = "正在读取记录…";
        active = { id: tasks.value, owner: dialog.owner, after: 0, events: [], actors: new Set(),
            nodes: new Map(), layout: branchView(timeline) };
        return load(active);
    }

    async function open(current) {
        stop();
        const token = { owner: current };
        dialog = token;
        tasks.replaceChildren();
        message.textContent = "正在读取任务…";
        panel.showModal();
        try {
            const jobs = await request(current.url("/jobs"));
            if (token !== dialog || !panel.open) return;
            if (!jobs.length) {
                message.textContent = "当前会话还没有任务。";
                return;
            }
            jobs.forEach((job, index) => {
                const label = `#${jobs.length - index} · ${modeName(job)} · ${job.question || "团队任务"}`;
                tasks.add(new Option(label, job.job_id));
            });
            tasks.value = jobs[0].job_id;
            await followTask();
        } catch (error) {
            if (token === dialog) message.textContent = error.message;
        }
    }

    tasks.addEventListener("change", followTask);
    actors.addEventListener("change", render);
    order.addEventListener("change", render);
    overview.addEventListener("click", () => setDebug(false));
    debugButton.addEventListener("click", () => setDebug(true));
    panel.addEventListener("close", () => {
        stop();
        dialog = null;
        tasks.replaceChildren();
    });
    return {
        open,
        close() { if (panel.open) panel.close(); },
        refresh(rootId) {
            if (active && panel.open && (!rootId || active.id === rootId)) return load(active);
        },
    };
}

import { modeName, phases, planView } from "./modes.js";
import { assistanceEvent, assistanceView } from "./assistance.js";

const names = {
    model_call: "模型调用",
    request: "提出问题", mode: "选择模式", plan: "计划更新", start: "开始执行", status: "执行状态",
    assignment: "派发分工", report: "专家回信", resolve: "核验结论", text: "输出",
    tool_call: "调用工具", tool_result: "工具返回",
    answer: "补充信息", decision: "审批决定", cancel: "停止任务", recovery: "恢复检查", finish: "任务结束",
    assistance_request: "请求协助", assistance_reuse: "复用协助", assistance_result: "协助结果",
};
const finished = new Set(["succeeded", "interrupted", "cancelled", "failed"]);
const clock = new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
});

function showSnapshot(event, info, content) {
    const split = event.content.indexOf("\n");
    if (split < 0) return;
    try {
        const value = JSON.parse(event.content.slice(split + 1));
        if (value?.snapshot !== true || !/^res_[0-9a-f]{32}$/.test(value.result_id)) return;
        const { result_id, size_bytes, created_at, ...preview } = value;
        const count = Number.isInteger(value.total_rows) ? ` · ${value.total_rows} 条` : "";
        info.textContent = `${event.name} · 快照预览${count}`;
        content.textContent = [
            event.content.slice(0, split), result_id,
            `${size_bytes} 字节 · ${created_at}`,
            "仅展示预览，可在同一会话中让有权限的角色查询快照。",
            JSON.stringify(preview, null, 2),
        ].join("\n");
    } catch { /* 普通文本和旧版回执保留原有显示。 */ }
}

function eventNode(event, statuses) {
    const entry = document.createElement("details");
    entry.dataset.kind = event.kind;
    entry.dataset.actor = event.actor;
    const heading = document.createElement("summary");
    const time = document.createElement("time");
    time.textContent = clock.format(new Date(event.timestamp * 1000));
    const title = document.createElement("strong");
    const label = names[event.kind] || event.kind;
    const assistance = event.kind.startsWith("assistance_") ? assistanceEvent(event) : null;
    if (assistance) entry.dataset.helper = event.name;
    title.textContent = [!assistance && event.actor, event.step_id, label].filter(Boolean).join(" · ");
    const info = document.createElement("span");
    const name = event.name;
    if (assistance) info.textContent = assistance.label;
    else if (event.kind === "assignment" || event.kind === "report") info.textContent = "→ " + name;
    else if (event.kind === "resolve") info.textContent = "工具回执 " + name;
    else if (event.kind === "plan") info.textContent = phases[name] || name;
    else if (event.kind === "request") info.textContent = modeName({ mode: name });
    else if (event.kind === "start") info.textContent = event.content;
    else if (name) info.textContent = statuses[name] || name;
    else {
        info.className = "event-preview";
        info.textContent = event.content.slice(0, 60);
    }
    heading.append(time, title, info);
    entry.append(heading);
    const content = document.createElement("pre");
    content.textContent = assistance ? assistance.text : statuses[event.content] || event.content;
    if (event.kind === "tool_result") showSnapshot(event, info, content);
    if (event.kind === "plan") {
        try {
            const plan = JSON.parse(event.content);
            entry.append(planView(plan));
            content.textContent = JSON.stringify(plan, null, 2);
        } catch { /* 旧版记录按原文展示。 */ }
    }
    entry.append(content);
    entry.open = ["request", "report", "resolve", "text", "answer", "decision"].includes(event.kind);
    return entry;
}

export function historyDrawer(request, statuses) {
    const panel = document.querySelector("#history");
    const tasks = panel.querySelector("#history-tasks");
    const actors = panel.querySelector("#history-actors");
    const timeline = panel.querySelector("#timeline");
    const message = panel.querySelector("#history-status");
    const assistance = panel.querySelector("#history-assistance");
    let scope;
    let generation = 0;
    let timer;

    function invalidate() {
        clearTimeout(timer);
        assistance.replaceChildren();
        assistance.hidden = true;
        return ++generation;
    }

    function hidden(entry) {
        return Boolean(actors.value && actors.value !== entry.dataset.actor && actors.value !== entry.dataset.helper);
    }

    function filter() {
        for (const entry of timeline.children) {
            entry.hidden = hidden(entry);
        }
    }

    function addEvent(event) {
        const entry = eventNode(event, statuses);
        for (const name of [entry.dataset.actor, entry.dataset.helper]) {
            if (name && ![...actors.options].some(option => option.value === name)) {
                actors.add(new Option(name, name));
            }
        }
        entry.hidden = hidden(entry);
        timeline.append(entry);
    }

    async function followTask() {
        const turn = invalidate();
        const owner = scope;
        const taskPath = "/jobs/" + encodeURIComponent(tasks.value);
        let after = 0;
        timeline.replaceChildren();
        actors.replaceChildren(new Option("全部角色", ""));
        message.textContent = "正在读取记录…";

        async function load() {
            try {
                // 先读状态。看到终态后，之后的事件查询一定能读到同一事务提交的尾部。
                const job = await request(owner.url(taskPath));
                if (turn !== generation) return;
                if (job.assistance?.length) {
                    assistance.replaceChildren(assistanceView(job.assistance));
                    assistance.hidden = false;
                }
                let events;
                do {
                    events = await request(owner.url(`${taskPath}/events`, { after, limit: 100 }));
                    if (turn !== generation) return;
                    for (const event of events) {
                        addEvent(event);
                        after = event.seq;
                    }
                } while (events.length === 100);
                const status = statuses[job.status] || job.status;
                message.textContent = after ? `${modeName(job)} · ${status} · ${timeline.childElementCount} 条记录`
                    : "这项任务暂无可回放的记录。";
                if (!finished.has(job.status)) timer = setTimeout(load, 1800);
            } catch (error) {
                if (turn === generation) {
                    message.textContent = error.message;
                    if (error.status !== 404) timer = setTimeout(load, 4000);
                }
            }
        }
        await load();
    }

    tasks.addEventListener("change", followTask);
    actors.addEventListener("change", filter);
    panel.addEventListener("close", () => {
        invalidate();
        scope = null;
        tasks.replaceChildren();
        actors.replaceChildren();
        timeline.replaceChildren();
        message.textContent = "";
    });
    return async function open(current) {
        const turn = invalidate();
        scope = current;
        timeline.replaceChildren();
        tasks.replaceChildren();
        actors.replaceChildren(new Option("全部角色", ""));
        message.textContent = "正在读取任务…";
        panel.showModal();
        try {
            const jobs = await request(current.url("/jobs"));
            if (turn !== generation) return;
            if (!jobs.length) {
                message.textContent = "当前会话还没有任务。";
                return;
            }
            jobs.forEach((job, index) => {
                const label = `#${jobs.length - index} · ${modeName(job)} · ${job.question || "团队任务"}`;
                tasks.add(new Option(label, job.job_id));
            });
            await followTask();
        } catch (error) {
            if (turn === generation) message.textContent = error.message;
        }
    };
}

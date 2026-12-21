// 只汇总只读协助的进度。正式分工的结论和审批仍由原任务展示。
const labels = {
    queued: "排队中", running: "查询中", cancelling: "停止中", cancelled: "已停止",
    completed: "已返回", blocked: "受阻", failed: "失败",
};
const pending = new Set(["queued", "running", "cancelling"]);

export function waitingOn(view) {
    return view?.jobs?.flatMap(job => job.assistance || []).find(item => pending.has(item.status));
}

export function assistanceView(items) {
    const box = document.createElement("section");
    box.className = "expert-assistance";
    const heading = document.createElement("strong");
    const active = items.filter(item => pending.has(item.status));
    heading.textContent = active.length
        ? `只读协助 · ${active.length} 项进行中`
        : `只读协助 · ${items.length} 项已结束`;
    box.append(heading);
    for (const item of items) {
        const row = document.createElement("div");
        row.dataset.state = item.status;
        const assignment = item.step_id || (item.assignment_no ? `分工 #${item.assignment_no}` : "");
        const route = document.createElement("span");
        route.textContent = [assignment, `${item.requester} → ${item.helper}`].filter(Boolean).join(" · ");
        const status = document.createElement("small");
        status.textContent = [item.reused && "复用", labels[item.status] || item.status].filter(Boolean).join(" · ");
        row.append(route, status);
        box.append(row);
    }
    return box;
}

export function assistanceEvent(event) {
    if (event.kind === "assistance_result") {
        const [status, ...body] = event.content.split("\n");
        return { label: `${event.name} → ${event.actor} · ${labels[status] || status}`, text: body.join("\n") };
    }
    return { label: `${event.actor} → ${event.name}`, text: event.content };
}

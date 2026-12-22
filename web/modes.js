const labels = { react: "ReAct", plan: "Plan", auto: "自动" };
const steps = {
    pending: "待执行", dispatched: "已派发", completed: "已完成", reviewing: "待评估",
    superseded: "已改派", blocked: "受阻", failed: "执行失败",
    rejected: "已拒绝", skipped: "已跳过", interrupted: "已中断", waiting_approval: "待审批",
    waiting_assistance: "等待协助",
};
export const phases = {
    planning: "制定计划", executing: "执行中", reviewing: "评估中", summarizing: "汇总中",
    completed: "已结束", interrupted: "已中断",
};

export function modeName(job) {
    const label = labels[job.mode] || "";
    return job.requested_mode === "auto" && job.mode !== "auto" ? `自动 → ${label}` : label;
}

export function modePicker(element) {
    const buttons = [...element.querySelectorAll("button")];
    let selected = "react";

    function select(mode) {
        selected = mode;
        for (const button of buttons) {
            button.setAttribute("aria-pressed", String(button.dataset.mode === mode));
        }
    }

    for (const button of buttons) button.addEventListener("click", () => select(button.dataset.mode));
    return {
        get value() { return selected; },
        enable(modes) { element.hidden = !modes?.length; },
        update(locked, active) {
            if (active?.requested_mode) select(active.requested_mode);
            for (const button of buttons) button.disabled = locked;
        },
        restore(job) { select(job?.requested_mode || "react"); },
    };
}

export function planView(plan) {
    const box = document.createElement("section");
    box.className = "execution-plan";
    const heading = document.createElement("strong");
    heading.textContent = `计划 v${plan.version} · ${phases[plan.phase] || plan.phase}`;
    box.append(heading);
    for (const step of plan.steps) {
        const item = document.createElement("div");
        const title = document.createElement("span");
        title.textContent = `${step.id} · ${step.title}`;
        const detail = document.createElement("small");
        const dependencies = step.depends_on.length ? ` · 依赖 ${step.depends_on.join("、")}` : "";
        const label = step.status === "completed" && step.outcome === "no_change"
            ? "无需变更" : steps[step.status] || step.status;
        detail.textContent = `${step.agent} · ${label}${dependencies}`;
        item.dataset.state = step.status;
        item.append(title, detail);
        const grant = step.assistance;
        if (grant?.enabled === true && Array.isArray(grant.allowed_agents) && grant.allowed_agents.length) {
            const permission = document.createElement("small");
            permission.className = "step-permission";
            permission.textContent = `计划授权 · 可向 ${grant.allowed_agents.join("、")} 请求只读协助`;
            item.append(permission);
        }
        box.append(item);
    }
    return box;
}

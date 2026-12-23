import { modeName, planView } from "./modes.js";
import { assistanceView } from "./assistance.js";

export const jobLabels = {
    waiting_user_input: "待回答", waiting_assistance: "等待协助",
    queued: "排队中", running: "进行中", waiting_approval: "待审批", cancelling: "停止中",
    succeeded: "已完成", failed: "失败", interrupted: "已中断", cancelled: "已停止",
};

export function renderJobs(ui, sidePanel, { stoppingJobs, cancelJob, locked }, jobs = []) {
    ui.jobsPanel.hidden = jobs.length === 0;
    ui.jobs.replaceChildren(...jobs.map((job) => {
        const entry = document.createElement("li");
        const description = document.createElement("span");
        description.textContent = job.question || "团队任务";
        const state = document.createElement("small");
        state.textContent = jobLabels[job.status] || job.status;
        const direct = job.status === "succeeded" && job.delegated === false;
        if (direct) state.textContent = "已回复 · 未委派";
        else if (job.delegated && job.status === "running") state.textContent = "已委派 · 处理中";
        if (job.last_error) state.title = job.last_error;
        if (job.mode) state.textContent = `${modeName(job)} · ${state.textContent}`;
        entry.append(description, state);
        if (direct && job.question) {
            const refill = document.createElement("button");
            refill.type = "button";
            refill.dataset.refill = "";
            refill.textContent = "重新填入";
            refill.title = "将原问题放回输入框，确认后再发送";
            refill.disabled = ui.question.disabled;
            refill.addEventListener("click", () => {
                sidePanel.close();
                ui.question.value = job.question;
                ui.question.focus();
            });
            entry.append(refill);
        }
        if (["queued", "running", "waiting_approval", "waiting_user_input", "cancelling"].includes(job.status)) {
            const stop = document.createElement("button");
            stop.type = "button";
            stop.textContent = "停止";
            stop.disabled = locked || job.status === "cancelling" || stoppingJobs.has(job.job_id);
            stop.addEventListener("click", () => cancelJob(job.job_id));
            entry.append(stop);
        }
        if (job.plan?.steps.length) entry.append(planView(job.plan));
        if (job.assistance?.length) entry.append(assistanceView(job.assistance));
        return entry;
    }));
    sidePanel.fitPreview();
}

// 流事件可先于快照到达。只有快照与展示的审批属于同一个会话、回复和工具调用时才能确认。
export function interactionKey(scope, item) {
    return item ? JSON.stringify([scope, item.reply_id, item.tool_call_id]) : "";
}

export function interactionCards({ answer, decide, viewport }) {
    const ui = {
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
    };
    ui.clarification.addEventListener("submit", (event) => {
        event.preventDefault();
        answer("text", ui.answerText.value.trim());
    });
    ui.approve.addEventListener("click", () => decide(true));
    ui.reject.addEventListener("click", () => decide(false));

    function renderClarification(scope, item) {
        ui.clarification.hidden = !item;
        const key = interactionKey(scope, item);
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

    function renderApproval(scope, pending) {
        ui.approval.dataset.key = interactionKey(scope, pending);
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

    function matchesApproval(scope, pending) {
        return Boolean(pending) && interactionKey(scope, pending) === ui.approval.dataset.key;
    }

    function update(scope, snapshot, locked) {
        for (const element of ui.clarification.elements) {
            element.disabled = locked || !snapshot?.clarification;
        }
        ui.approve.disabled = ui.reject.disabled = locked || !matchesApproval(scope, snapshot?.pending);
    }

    return { renderClarification, renderApproval, matchesApproval, update };
}

// 每次打开会话都为该身份绑定一组处理器。
export function sessionEvents({
    current, leaderName, chat, viewport, executionHistory, cards,
    onOpen, renderState, showStatus, setStatus, updateControls,
}) {
    return {
        open() {
            onOpen();
            executionHistory.refresh();
            chat.refresh();
        },
        disconnect() { setStatus("连接中断，正在重新连接…"); },
        trace_changed(data) {
            executionHistory.refresh(data.root_job_id);
            chat.refresh(data.root_job_id);
        },
        snapshot(view) {
            executionHistory.refresh();
            // 失效游标可能跨过工具边界。新基线不能继续拼接此前未确认的正文。
            chat.resetDraft();
            renderState(view);
            chat.refresh();
            viewport.refresh();
            showStatus(view);
        },
        jobs_changed(view) {
            renderState(view);
            viewport.refresh();
            showStatus(view);
        },
        turn_start(data) {
            if (data.view) renderState(data.view);
            if (data.view) showStatus(data.view);
            if (data.agent === leaderName && data.view && data.event_turn_id !== data.view.turn_id) return;
            chat.progress(data, data.question ? "正在分析问题" : data.agent + " 开始处理");
            chat.refresh(data.root_job_id);
        },
        activity(data) {
            const who = data.agent || leaderName;
            if (data.kind === "tool" && data.tool === "ask_requester") chat.progress(data, who + " 正在向请求方追问");
            else if (data.kind === "tool") chat.progress(data, who + " 正在调用 " + data.tool);
            else if (data.kind === "finalizing") chat.progress(data, who + " 正在核对答复");
            else if (data.kind === "progress") chat.progress(data, who + " 正在撰写");
            else chat.progress(data, who + " 开始处理");
        },
        mail(data) {
            chat.progress(data, data.kind === "sent" ? "已发给 " + data.to : "收到 " + data.from + " 的来信");
            chat.refresh(data.root_job_id);
        },
        answer_delta(data) { chat.stream(data, false); },
        answer_segment(data) { chat.stream(data, true); },
        clarification(data) {
            cards.renderClarification(current, data);
            updateControls();
        },
        approval(data) {
            // 先展示计划，等 done 更新 snapshot.pending 后再开放审批按钮。
            cards.renderApproval(current, data);
            updateControls();
            viewport.refresh();
        },
        done(view) {
            executionHistory.refresh(view.root_job_id);
            renderState(view);
            chat.refresh(view.root_job_id);
            viewport.refresh();
            showStatus(view);
        },
        error(data) {
            setStatus(data.detail, true);
        },
    };
}

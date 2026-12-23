// 只接受当前 EventSource 的事件。断线重连后，旧游标上的修正快照仍然有效。
export function sessionStream({
    chat, viewport, executionHistory, onOpen, renderState, showStatus, setStatus,
    renderClarification, renderApproval, updateControls,
}) {
    let stream = null;
    let lastCursor = null;

    function detach() {
        if (stream) {
            stream.close();
            stream = null;
        }
        lastCursor = null;
        chat.reset();
    }

    function attach(current, leaderName) {
        if (stream) return;
        const source = new EventSource(current.url("/stream"));
        stream = source;
        const bind = (type, handle) => source.addEventListener(type, (event) => {
            if (stream !== source || typeof event.data !== "string") return;
            if (type !== "snapshot" && event.lastEventId === lastCursor) return;
            lastCursor = event.lastEventId;
            handle(JSON.parse(event.data));
        });
        source.addEventListener("error", (event) => {
            if (stream === source && typeof event.data !== "string") setStatus("连接中断，正在重新连接…");
        });
        source.addEventListener("open", () => {
            if (stream !== source) return;
            onOpen();
            executionHistory.refresh();
            chat.refresh();
        });
        bind("trace_changed", data => {
            executionHistory.refresh(data.root_job_id);
            chat.refresh(data.root_job_id);
        });
        bind("snapshot", (view) => {
            executionHistory.refresh();
            // 失效游标可能跨过工具边界。新基线不能继续拼接此前未确认的正文。
            chat.resetDraft();
            renderState(view);
            chat.refresh();
            viewport.refresh();
            showStatus(view);
        });
        bind("jobs_changed", (view) => {
            renderState(view);
            viewport.refresh();
            showStatus(view);
        });
        bind("turn_start", (data) => {
            if (data.view) renderState(data.view);
            if (data.view) showStatus(data.view);
            if (data.agent === leaderName && data.view && data.event_turn_id !== data.view.turn_id) return;
            chat.progress(data, data.question ? "正在分析问题" : data.agent + " 开始处理");
            chat.refresh(data.root_job_id);
        });
        bind("activity", data => {
            const who = data.agent || leaderName;
            if (data.kind === "tool" && data.tool === "ask_requester") chat.progress(data, who + " 正在向请求方追问");
            else if (data.kind === "tool") chat.progress(data, who + " 正在调用 " + data.tool);
            else if (data.kind === "finalizing") chat.progress(data, who + " 正在核对答复");
            else if (data.kind === "progress") chat.progress(data, who + " 正在撰写");
            else chat.progress(data, who + " 开始处理");
        });
        bind("mail", data => {
            chat.progress(data, data.kind === "sent" ? "已发给 " + data.to : "收到 " + data.from + " 的来信");
            chat.refresh(data.root_job_id);
        });
        bind("answer_delta", data => chat.stream(data, false));
        bind("answer_segment", data => chat.stream(data, true));
        bind("clarification", (data) => {
            renderClarification(data);
            updateControls();
        });
        bind("approval", (data) => {
            // 先展示计划，等 done 更新 snapshot.pending 后再开放审批按钮。
            renderApproval(data);
            updateControls();
            viewport.refresh();
        });
        bind("done", (view) => {
            executionHistory.refresh(view.root_job_id);
            renderState(view);
            chat.refresh(view.root_job_id);
            viewport.refresh();
            showStatus(view);
        });
        bind("error", (data) => {
            setStatus(data.detail, true);
        });
    }

    return { attach, detach, get cursor() { return lastCursor; } };
}

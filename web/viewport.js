// 会话区独立滚动。读历史时保留位置，回到底部后才跟随新消息。
export function chatViewport(pane) {
    let following = true;
    function refresh() {
        if (following) pane.scrollTop = pane.scrollHeight;
    }
    pane.addEventListener("scroll", () => {
        following = pane.scrollHeight - pane.clientHeight - pane.scrollTop <= 32;
    }, { passive: true });
    new ResizeObserver(refresh).observe(pane);
    return {
        refresh,
        prepend(render) {
            const height = pane.scrollHeight;
            const top = pane.scrollTop;
            following = false;
            render();
            pane.scrollTop = top + pane.scrollHeight - height;
        },
        latest() {
            following = true;
            refresh();
        },
    };
}

// 固定侧栏只展示能完整放下的任务。详情面板复用同一份节点和事件监听器。
export function sessionDetails(jobs) {
    const panel = document.querySelector("#session-details");
    const sidebar = panel.parentElement;
    const dialog = document.querySelector("#details-dialog");

    function fitPreview() {
        if (dialog.open || !jobs.clientHeight) return;
        for (const row of jobs.children) {
            row.classList.toggle("outside-preview", row.offsetTop + row.offsetHeight > jobs.clientHeight);
        }
    }
    new ResizeObserver(fitPreview).observe(jobs);
    document.querySelector("#open-details").addEventListener("click", () => {
        dialog.append(panel);
        dialog.showModal();
    });
    dialog.addEventListener("close", () => {
        sidebar.append(panel);
        fitPreview();
    });
    return {
        fitPreview,
        close() {
            if (dialog.open) dialog.close();
        },
    };
}

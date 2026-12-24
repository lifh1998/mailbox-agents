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

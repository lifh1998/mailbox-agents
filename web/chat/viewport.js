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

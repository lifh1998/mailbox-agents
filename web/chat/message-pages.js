// 只拼接连续窗口。断线超过窗口时从新的首屏重建，避免把缺页显示成连续对话。
export function messagePages(button, request, viewport, redraw) {
    let messages = [];
    let before = null;
    let pending;

    function reset() {
        pending = null;
        before = null;
        messages = [];
        button.hidden = true;
        button.disabled = false;
        button.textContent = "加载更早的消息";
    }

    function merge(view) {
        if (!Array.isArray(view.messages)) return messages;
        const first = view.messages[0]?.seq;
        const continuous = view.next_before != null && first <= messages.at(-1)?.seq + 1;
        const older = continuous ? messages.filter(item => item.seq < first) : [];
        if (!older.length) before = view.next_before ?? null;
        messages = [...older, ...view.messages];
        button.hidden = before == null;
        return messages;
    }

    async function load(owner) {
        if (!owner || before == null || pending) return;
        const ticket = { before };
        pending = ticket;
        button.disabled = true;
        button.textContent = "正在加载…";
        try {
            const page = await request(owner.url("/messages", { before }));
            if (pending !== ticket || ticket.before !== before) return;
            viewport.prepend(() => {
                messages = [...page.messages, ...messages];
                before = page.next_before ?? null;
                button.hidden = before == null;
                redraw(page.message_jobs || []);
            });
        } catch {
            if (pending === ticket) button.textContent = "加载失败，点击重试";
        } finally {
            if (pending === ticket) {
                pending = null;
                button.disabled = false;
                if (button.textContent === "正在加载…") button.textContent = "加载更早的消息";
            }
        }
    }

    return { reset, merge, load };
}

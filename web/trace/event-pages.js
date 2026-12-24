// 同一根任务的增量读取。SSE 只提供刷新通知，翻页只认数据库中的 seq。
export async function readEventPages(request, owner, rootId, after, valid, append) {
    const path = "/jobs/" + encodeURIComponent(rootId) + "/events";
    const limit = 100;
    while (valid()) {
        const page = await request(owner.url(path, { after, limit }));
        if (!valid()) return;
        const start = after;
        for (const event of page) {
            if (event.seq <= after) continue;
            append(event);
            after = event.seq;
        }
        if (page.length < limit || after === start) return;
    }
}

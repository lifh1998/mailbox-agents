// 工作空间仅展示服务端返回的授权文件。分页、刷新和下载均绑定打开面板时的会话。
const scopeLabels = {
    user: "用户共享", session: "会话共享", agent: "角色级", task: "任务级",
};
const kindLabels = {
    tool: "工具结果", intermediate: "中间结果", deliverable: "交付文件", evidence: "凭据", upload: "上传",
};
const date = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" });

function bytes(value) {
    const units = ["B", "KiB", "MiB", "GiB"];
    let index = 0;
    while (value >= 1024 && index < units.length - 1) {
        value /= 1024;
        index++;
    }
    return `${value.toLocaleString("zh-CN", { maximumFractionDigits: 1 })} ${units[index]}`;
}

function fileRow(owner, file) {
    const entry = document.createElement("li");
    const title = document.createElement("strong");
    title.textContent = file.name || file.result_id;
    const badge = document.createElement("span");
    badge.textContent = scopeLabels[file.scope] || file.scope;
    const detail = document.createElement("small");
    const expiry = file.pinned ? "已收藏" : file.expires_at ? date.format(file.expires_at * 1000) + " 到期" : "长期保留";
    detail.textContent = [
        kindLabels[file.kind] || file.kind,
        bytes(file.size_bytes),
        date.format(file.created_at * 1000) + " 创建",
        expiry,
    ].join(" · ");
    const reference = document.createElement("code");
    reference.textContent = file.result_id;
    const download = document.createElement("a");
    download.href = owner.url(`/workspace/${encodeURIComponent(file.result_id)}`);
    download.download = "";
    download.textContent = "下载";
    download.setAttribute("aria-label", "下载 " + title.textContent);
    entry.append(badge, title, download, detail, reference);
    return entry;
}

export function workspaceDrawer(request) {
    const panel = document.querySelector("#workspace-dialog");
    const label = document.querySelector("#workspace-owner");
    const meter = document.querySelector("#workspace-meter");
    const summary = document.querySelector("#workspace-usage");
    const status = document.querySelector("#workspace-status");
    const list = document.querySelector("#workspace-files");
    const refresh = document.querySelector("#refresh-workspace");
    const more = document.querySelector("#workspace-more");
    let owner;
    let next = null;
    let generation = 0;

    function reset() {
        generation++;
        owner = null;
        next = null;
        label.textContent = "";
        meter.value = 0;
        summary.textContent = "";
        status.textContent = "";
        list.replaceChildren();
        more.hidden = true;
    }

    async function load(offset = 0) {
        if (!owner || offset == null) return;
        const turn = ++generation;
        refresh.disabled = more.disabled = true;
        status.textContent = "正在读取文件…";
        try {
            const page = await request(owner.url("/workspace", { offset, limit: 50 }));
            if (turn !== generation) return;
            const { used_bytes, max_bytes, protected_bytes = 0 } = page.usage;
            meter.max = max_bytes;
            meter.value = used_bytes;
            summary.textContent = `已使用 ${bytes(used_bytes)} / ${bytes(max_bytes)}，其中受保护 ${bytes(protected_bytes)}`;
            if (offset === 0) list.replaceChildren();
            list.append(...page.files.map(file => fileRow(owner, file)));
            next = page.next_offset;
            more.hidden = next == null;
            status.textContent = list.children.length
                ? `当前会话 Leader 可访问的文件，已显示 ${list.children.length} 份。`
                : "当前会话 Leader 暂无可访问的文件。";
        } catch (error) {
            if (turn === generation) status.textContent = error.message;
        } finally {
            if (turn === generation) refresh.disabled = more.disabled = false;
        }
    }

    refresh.addEventListener("click", () => load());
    more.addEventListener("click", () => load(next));
    panel.addEventListener("close", () => {
        if (!panel.open) reset();
    });

    return {
        open(scope) {
            reset();
            owner = scope;
            label.textContent = `${scope.user} · ${scope.session}`;
            panel.showModal();
            return load();
        },
        close() {
            reset();
            if (panel.open) panel.close();
        },
    };
}

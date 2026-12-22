// 聊天和日志共用的执行项外壳。分支只负责归组，调用详情由各视图绘制。
const states = {
    succeeded: "已完成", interrupted: "已中断", failed: "失败", cancelled: "已停止",
    waiting_user_input: "待回答", waiting_approval: "待审批", waiting_assistance: "等待协助",
};

function part(tag, name, text = "") {
    const node = document.createElement(tag);
    node.className = name;
    node.textContent = text;
    return node;
}

function makeBranch(group) {
    const node = part("details", "work-branch");
    node.dataset.job = group.id;
    node.dataset.role = group.role;
    node.open = true;
    const heading = part("summary", "branch-heading");
    const { actor, step_id } = group.start;
    const icon = part("span", "branch-mark", [...actor][0]);
    icon.setAttribute("aria-hidden", "true");
    const label = part("span", "branch-purpose", [step_id, group.title].filter(Boolean).join(" · "));
    const state = part("span", "branch-status");
    const body = part("div", "branch-children");
    heading.append(icon, part("strong", "branch-name", actor), label, state);
    node.append(heading, body);
    return { node, heading, state, body };
}

function arrange(parent, nodes) {
    const needed = new Set(nodes);
    for (const child of [...parent.children]) {
        if (!needed.has(child)) parent.removeChild(child);
    }
    nodes.forEach((node, i) => {
        const here = parent.children[i];
        if (node !== here) parent.insertBefore(node, here || null);
    });
}

export function branchView(container) {
    const groups = new Map();
    const bar = part("div", "branch-bar");
    const totals = part("span", "branch-count");
    const toggle = part("button", "branch-toggle");
    toggle.type = "button";
    bar.append(totals, toggle);
    let outline = false;
    let active = [];
    const previouslyClosed = new Set();

    function setOutline(value) {
        if (value !== outline) {
            if (value) {
                previouslyClosed.clear();
                for (const entry of active) if (!entry.node.open) previouslyClosed.add(entry);
            }
            for (const entry of active) entry.node.open = value || !previouslyClosed.has(entry);
        }
        outline = value;
        container.dataset.structure = String(value);
        toggle.textContent = value ? "显示步骤" : "只看结构";
        toggle.setAttribute("aria-pressed", String(value));
    }

    toggle.addEventListener("click", () => setOutline(!outline));

    return function render(rows, draw, { finished, filtered = false }) {
        const children = new Map([[container, []]]);
        const current = new Set();
        const people = new Set();
        function parentOf(group) {
            if (!group) return container;
            let entry = groups.get(group.id);
            if (!entry) {
                entry = makeBranch(group);
                entry.heading.addEventListener("click", event => {
                    if (!outline) return;
                    event.preventDefault();
                    setOutline(false);
                    for (let selected = entry; selected; selected = selected.parent) selected.node.open = true;
                    entry.heading.scrollIntoView({ block: "nearest" });
                });
                groups.set(group.id, entry);
            }
            if (!children.has(entry.body)) {
                const parent = filtered ? container : parentOf(group.parent);
                entry.parent = !filtered && group.parent ? groups.get(group.parent.id) : null;
                current.add(entry);
                people.add(group.start.actor);
                children.get(parent).push(entry.node);
                children.set(entry.body, []);
                const state = group.last?.status || (group.last?.kind === "status" && group.last.name);
                entry.node.dataset.state = state || "";
                entry.state.textContent = states[state] || (finished ? "" : "进行中");
            }
            return entry.body;
        }
        for (const row of rows) {
            const parent = parentOf(row.branch);
            children.get(parent).push(draw(row));
        }
        if (current.size > 1 && !filtered) {
            totals.textContent = people.size + " 个角色 · " + current.size + " 个执行项";
            children.get(container).unshift(bar);
        } else if (outline) setOutline(false);
        active = [...current];
        setOutline(outline);
        // 保留展开状态及已聚焦的原节点，避免每次通知都重建整棵树。
        for (const [parent, nodes] of children) arrange(parent, nodes);
    };
}

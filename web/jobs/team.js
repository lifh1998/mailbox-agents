export function renderTeam(host, { leader, members }) {
    const roles = [{ name: leader, description: "对话与协调" }, ...members];
    host.replaceChildren(...roles.map(({ name, description }) => {
        const row = document.createElement("li");
        row.dataset.member = name;
        const mark = document.createElement("span");
        mark.className = `role-mark ${name === leader ? "leader" : "explain"}`;
        mark.setAttribute("aria-hidden", "true");
        mark.textContent = [...name][0] || "A";
        const label = document.createElement("div");
        label.textContent = name;
        if (name !== leader) {
            const role = document.createElement("span");
            role.className = "expert-label";
            role.textContent = "专家 Agent";
            label.append(role);
        }
        if (description) {
            const detail = document.createElement("small");
            detail.textContent = description;
            label.append(detail);
        }
        const badge = document.createElement("span");
        badge.className = "working-badge";
        badge.textContent = "处理中";
        badge.hidden = true;
        row.append(mark, label, badge);
        return row;
    }));
}

export function updateBadges(host, leader, { active, working }) {
    host.querySelectorAll("[data-member]").forEach((li) => {
        const name = li.dataset.member;
        const on = name === leader ? active : working?.includes(name);
        li.querySelector(".working-badge").hidden = !on;
    });
}

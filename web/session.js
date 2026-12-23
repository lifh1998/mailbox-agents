// 一次会话切换成功后整体替换身份，已发出的异步请求仍绑定原身份。
const LOCAL = "local-user";
const USER_KEY = "mailbox-agents-user";
const SESSION_KEY = "agent-team-session";

function storedSessionKey(user) {
    return user === LOCAL ? SESSION_KEY : `${SESSION_KEY}:${user}`;
}

export class SessionScope {
    constructor(user, session) {
        this.user = user.trim();
        this.session = session.trim();
        Object.freeze(this);
    }

    static restore(authenticatedUser) {
        const user = authenticatedUser || globalThis.sessionStorage?.getItem(USER_KEY) || LOCAL;
        const key = storedSessionKey(user);
        const session = globalThis.sessionStorage?.getItem(key) || localStorage.getItem(key) || "team-001";
        return new SessionScope(user, session);
    }

    remember() {
        // 刷新时恢复本标签的身份与会话。新标签仅复用对应用户最近的会话名。
        const key = storedSessionKey(this.user);
        globalThis.sessionStorage?.setItem(USER_KEY, this.user);
        globalThis.sessionStorage?.setItem(key, this.session);
        localStorage.setItem(key, this.session);
    }

    url(suffix = "", params = {}) {
        const query = new URLSearchParams({ ...params, user_id: this.user });
        return `/api/sessions/${encodeURIComponent(this.session)}${suffix}?${query}`;
    }

    matches(user, session) {
        return this.user === user.trim() && this.session === session.trim();
    }

    validate() {
        if (!/^[\p{L}\p{N}_-][\p{L}\p{N}_.-]{0,63}$/u.test(this.user)) {
            throw new Error("请输入有效的用户 ID，可用字母、数字、下划线、连字符和点。");
        }
        if (!this.session || [...this.session].length > 100 || this.session.includes("::") || this.session.includes("/") ||
            this.session === "." || this.session === "..") {
            throw new Error("请使用有效的会话 ID。");
        }
    }
}

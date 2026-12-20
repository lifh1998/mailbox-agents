"""将专家的稳定身份绑定到原邮箱。只改名册，不迁移会话、文件或信件。"""

from core.domain.identity import MEMBER_SEP, MemberIdentity, member_key

from .database import TERMINAL_SQL, SQLiteDatabase


class RoleRepository:
    """一个数据库对应一支团队，历史名称永久保留给最初的角色 ID。"""

    def __init__(self, db: SQLiteDatabase):
        self._db = db.connection
        self._transaction = db.transaction
        with self._transaction():
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS team_roles (
                    role_id TEXT PRIMARY KEY, address TEXT NOT NULL UNIQUE, name TEXT NOT NULL UNIQUE
                )
            """)
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS team_role_names (
                    name TEXT PRIMARY KEY, role_id TEXT NOT NULL REFERENCES team_roles(role_id)
                )
            """)
            self._names = self._snapshot()

    def _snapshot(self) -> dict[str, MemberIdentity]:
        rows = self._db.execute("""
            SELECT n.name, r.role_id, r.name, r.address
            FROM team_role_names n JOIN team_roles r ON r.role_id = n.role_id
        """)
        return {alias: MemberIdentity(role_id, name, address) for alias, role_id, name, address in rows}

    def bind(self, members: tuple[MemberIdentity, ...]) -> None:
        """整批登记。检查发生在写事务内，跨进程首次装配也不能抢占同一历史名称。"""
        if self._db.in_transaction:
            raise RuntimeError("角色绑定需要独立事务，必须在启动调度器前完成。")
        roster = {member.role_id for member in members}
        if len(roster) != len(members):
            raise ValueError("团队中不能重复登记同一角色 ID。")
        with self._transaction():
            for member in members:
                self._bind_one(member)
            names = self._snapshot()
            self._check_active(names, roster)
        self._names = names

    def _check_active(self, names: dict[str, MemberIdentity], roster: set[str]) -> None:
        """旧库首次升级时拒绝猜测未结算分工和待派发步骤的归属。"""
        active = self._db.execute(f"""
            SELECT substr(actor_session_key, length(conversation_id) + length(:sep) + 1) FROM jobs
            WHERE status NOT IN {TERMINAL_SQL} AND actor_session_key != conversation_id
            UNION
            SELECT json_extract(step.value, '$.agent') FROM jobs AS root
            JOIN execution_plans AS plan ON plan.root_job_id = root.job_id,
                 json_each(plan.snapshot, '$.steps') AS step
            WHERE root.status NOT IN {TERMINAL_SQL}
              AND json_extract(step.value, '$.status') IN ('pending', 'dispatched', 'reviewing')
        """, {"sep": MEMBER_SEP})
        for (name,) in active:
            if name not in names or names[name].role_id not in roster:
                raise ValueError(f"未完成分工的专家「{name}」不在名册。首次升级同时改名请指定 legacy_name。")

    def _bind_one(self, member: MemberIdentity) -> None:
        row = self._db.execute("SELECT address FROM team_roles WHERE role_id = ?", (member.role_id,)).fetchone()
        address = row[0] if row else member.address
        if row and member.address not in (member.name, address):
            raise ValueError("指定的旧邮箱名称与已登记的专家身份不一致。")
        for alias in {address, member.name}:
            owner = self._db.execute("SELECT role_id FROM team_role_names WHERE name = ?", (alias,)).fetchone()
            if owner and owner[0] != member.role_id:
                raise ValueError(f"专家名称「{alias}」已绑定到其他角色 ID，不能复用。")
            if not owner and alias != address and self._legacy_used(alias):
                raise ValueError(f"「{alias}」已有独立历史记录，无法自动合并两个邮箱。")
        self._db.execute("""
            INSERT INTO team_roles(role_id, address, name) VALUES (?, ?, ?)
            ON CONFLICT(role_id) DO UPDATE SET name = excluded.name WHERE name != excluded.name
        """, (member.role_id, address, member.name))
        self._db.executemany(
            "INSERT INTO team_role_names(name, role_id) VALUES (?, ?) ON CONFLICT(name) DO NOTHING",
            [(name, member.role_id) for name in {address, member.name}],
        )

    def _legacy_used(self, name: str) -> bool:
        """仅在新别名首次出现时检查旧地址，避免合并互不相关的历史身份。"""
        suffix = member_key("", name)
        return self._db.execute("""
            SELECT 1 FROM jobs WHERE actor_session_key = conversation_id || :suffix
            UNION ALL SELECT 1 FROM artifacts WHERE actor_session_key = conversation_id || :suffix
            UNION ALL SELECT 1 FROM sessions WHERE substr(session_id, -length(:suffix)) = :suffix
            UNION ALL SELECT 1 FROM execution_plans, json_each(snapshot, '$.steps') AS s
                WHERE json_extract(s.value, '$.agent') = :name
            LIMIT 1
        """, {"suffix": suffix, "name": name}).fetchone() is not None

    def identity(self, conversation: str, actor: str | None) -> MemberIdentity | None:
        if not actor or actor == conversation:
            return None
        # 以完整会话键为前缀，避免把会话末尾的单个冒号误识别成分隔符的一部分。
        prefix = member_key(conversation, "")
        return self._names.get(actor[len(prefix):]) if actor.startswith(prefix) else None

    def address(self, name: str) -> str:
        return role.address if (role := self._names.get(name)) else name

    def display(self, name: str) -> str:
        return role.name if (role := self._names.get(name)) else name

"""将专家的稳定身份绑定到原邮箱。只改名册，不迁移会话、文件或信件。"""

from uuid import uuid4

from core.domain.identity import MEMBER_SEP, MemberIdentity, member_key

from .database import TERMINAL_SQL, PostgreSQLDatabase


class RoleRepository:
    """一个 schema 对应一支团队，历史名称永久保留给最初的角色 ID。"""

    def __init__(self, db: PostgreSQLDatabase):
        self._db = db.connection
        self._database = db
        self._transaction = db.transaction
        self._roster: set[str] = set()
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
            SELECT n.name AS alias, r.role_id, r.name, r.address
            FROM team_role_names n JOIN team_roles r ON r.role_id = n.role_id
        """)
        return {
            row["alias"]: MemberIdentity(row["role_id"], row["name"], row["address"]) for row in rows
        }

    def bind(self, members: tuple[MemberIdentity, ...]) -> None:
        """整批登记。检查发生在写事务内，跨进程首次装配也不能抢占同一历史名称。"""
        if self._database.in_transaction:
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
        self._roster = roster

    def _check_active(self, names: dict[str, MemberIdentity], roster: set[str]) -> None:
        """旧库首次升级时拒绝猜测未结算分工和待派发步骤的归属。"""
        active = self._db.execute(f"""
            SELECT CASE WHEN j.kind = 'assistance' THEN r.address
                        ELSE substr(j.actor_session_key, length(j.conversation_id) + length(%(sep)s) + 1) END AS name
            FROM jobs j LEFT JOIN team_roles r ON j.kind = 'assistance'
                AND r.role_id = (j.input_json::json ->> 'target_role_id')
            WHERE j.status NOT IN {TERMINAL_SQL} AND j.actor_session_key != j.conversation_id
            UNION
            SELECT step.value ->> 'agent' FROM jobs AS root
            JOIN execution_plans AS plan ON plan.root_job_id = root.job_id,
                 json_array_elements(plan.snapshot::json -> 'steps') AS step
            WHERE root.status NOT IN {TERMINAL_SQL}
              AND step.value ->> 'status' IN ('pending', 'dispatched', 'reviewing')
        """, {"sep": MEMBER_SEP})
        for row in active:
            name = row["name"]
            if name not in names or names[name].role_id not in roster:
                raise ValueError(f"未完成分工的专家「{name}」不在名册。首次升级同时改名请指定 legacy_name。")

    def _bind_one(self, member: MemberIdentity) -> None:
        row = self._db.execute("SELECT address FROM team_roles WHERE role_id = %s", (member.role_id,)).fetchone()
        address = row["address"] if row else member.address
        if row and member.address not in (member.name, address):
            raise ValueError("指定的旧邮箱名称与已登记的专家身份不一致。")
        for alias in {address, member.name}:
            owner = self._db.execute("SELECT role_id FROM team_role_names WHERE name = %s", (alias,)).fetchone()
            if owner and owner["role_id"] != member.role_id:
                raise ValueError(f"专家名称「{alias}」已绑定到其他角色 ID，不能复用。")
            if not owner and alias != address and self._legacy_used(alias):
                raise ValueError(f"「{alias}」已有独立历史记录，无法自动合并两个邮箱。")
        self._db.execute("""
            INSERT INTO team_roles(role_id, address, name) VALUES (%s, %s, %s)
            ON CONFLICT(role_id) DO UPDATE SET name = excluded.name WHERE team_roles.name != excluded.name
        """, (member.role_id, address, member.name))
        self._db.execute(
            """INSERT INTO team_role_names(name, role_id)
               SELECT unnest(%s::text[]), %s ON CONFLICT(name) DO NOTHING""",
            (list({address, member.name}), member.role_id),
        )

    def _legacy_used(self, name: str) -> bool:
        """仅在新别名首次出现时检查旧地址，避免合并互不相关的历史身份。"""
        suffix = member_key("", name)
        return self._db.execute("""
            SELECT 1 FROM jobs WHERE actor_session_key = conversation_id || %(suffix)s
            UNION ALL SELECT 1 FROM artifacts WHERE actor_session_key = conversation_id || %(suffix)s
            UNION ALL SELECT 1 FROM sessions WHERE right(session_id, length(%(suffix)s)) = %(suffix)s
            UNION ALL SELECT 1 FROM execution_plans, json_array_elements(snapshot::json -> 'steps') AS s
                WHERE s.value ->> 'agent' = %(name)s
            LIMIT 1
        """, {"suffix": suffix, "name": name}).fetchone() is not None

    def identity(self, conversation: str, actor: str | None) -> MemberIdentity | None:
        if not actor or actor == conversation:
            return None
        # 以完整会话键为前缀，避免把会话末尾的单个冒号误识别成分隔符的一部分。
        prefix = member_key(conversation, "")
        if not actor.startswith(prefix):
            return None
        suffix = actor[len(prefix):]
        # 原角色名不能包含 ::。独立协助地址在原后缀前加一次性执行标识。
        if suffix.startswith("assist-") and MEMBER_SEP in suffix:
            suffix = suffix.partition(MEMBER_SEP)[2]
        return self._names.get(suffix)

    def by_id(self, role_id: str) -> MemberIdentity | None:
        if role_id not in self._roster:
            return None
        return next((entry for entry in self._names.values() if entry.role_id == role_id), None)

    def role_id(self, name: str) -> str:
        return self._names[name].role_id

    @staticmethod
    def helper_key(conversation: str, target: MemberIdentity) -> str:
        return member_key(member_key(conversation, f"assist-{uuid4().hex}"), target.address)

    def address(self, name: str) -> str:
        return role.address if (role := self._names.get(name)) else name

    def display(self, name: str) -> str:
        return role.name if (role := self._names.get(name)) else name

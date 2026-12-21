#!/bin/sh
# PostgreSQL 官方入口只在空数据卷上执行。应用账号只管理专属数据库。
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv dbpassword TEAM_DB_PASSWORD
CREATE ROLE mailbox LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'dbpassword';
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT CONNECT, CREATE ON DATABASE mailbox TO mailbox;
SQL

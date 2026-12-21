#!/usr/bin/env bash
# 从项目根目录执行。应用与验收以不同 Compose 项目运行，绝不自动删除数据卷。
set -euo pipefail
cd "$(dirname "$0")"
umask 077
action=${1:-release}
if [[ $action == update ]]; then
  [[ -z $(git status --porcelain) ]] || { echo '存在本地改动，停止更新。' >&2; exit 2; }
  git switch main
  git pull --ff-only origin main
  exec bash ./deploy.sh release
fi
case "$action" in
  infra|verify|up|release|status|stop) ;;
  *) echo "用法: bash deploy.sh [infra|verify|up|release|update|status|stop]" >&2; exit 2 ;;
esac
if [[ -z ${DOCKER_HOST:-} && $EUID != 0 ]]; then
  bash deploy/rootless.sh
  export DOCKER_HOST="unix:///run/user/$(id -u)/docker.sock"
fi
docker info >/dev/null
docker compose version
export TEAM_CONFIG_DIR=${TEAM_CONFIG_DIR:-"$HOME/.config/mailbox-agents"}
[[ $TEAM_CONFIG_DIR == /* ]] || { echo "TEAM_CONFIG_DIR 需要绝对路径" >&2; exit 2; }
mkdir -p "$TEAM_CONFIG_DIR"
envfile="$TEAM_CONFIG_DIR/compose.env"
exec 9>"$TEAM_CONFIG_DIR/deploy.lock"
flock -n 9 || { echo "另一次部署正在执行，请稍后重试。" >&2; exit 1; }
if [[ ! -e $envfile ]]; then
  (
    set -C
    for key in POSTGRES_PASSWORD TEAM_DB_PASSWORD REDIS_PASSWORD; do
      printf '%s=%s\n' "$key" "$(openssl rand -hex 32)"
    done >"$envfile"
  )
fi
chmod 600 "$envfile"
export TEAM_BUILD=${TEAM_BUILD:-$(git rev-parse --short=12 HEAD 2>/dev/null || echo local)}
dc() { docker compose --env-file "$envfile" "$@"; }
check() { docker compose --env-file "$envfile" -p mailbox-verify --profile verify "$@"; }
start_db() { dc up -d --wait --wait-timeout 120 postgres redis; }
verify() {
  # 不把正式模型密钥传入验收容器。独立的 PG、Redis 和网络，测试内部再按用例隔离。
  trap 'check down --remove-orphans' EXIT
  check up -d --wait --wait-timeout 120 postgres redis
  check run --rm -T --no-deps web-test </dev/null
  check build verify </dev/null
  check run --rm -T --no-deps verify </dev/null
  check down --remove-orphans
  trap - EXIT
}
start_app() {
  local keyfile="$TEAM_CONFIG_DIR/dashscope.key"
  if [[ ! -s $keyfile ]]; then
    echo "模型密钥尚未配置。请在 $keyfile 写入按量 Key，并设置权限 600。" >&2
    exit 2
  fi
  chmod 600 "$keyfile"
  if [[ $action == up ]]; then dc --profile app build app </dev/null; fi
  dc --profile app up -d --wait --wait-timeout 150 --no-build app
  dc --profile app ps
}
dc --profile app --profile verify config --quiet
case "$action" in
  infra) start_db ;;
  verify) verify ;;
  up) start_app ;;
  release) verify; start_app ;;
  status) dc --profile app ps ;;
  stop) dc --profile app stop ;;
esac

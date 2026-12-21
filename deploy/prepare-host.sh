#!/usr/bin/env bash
# 仅在 Ubuntu 24.04 首次初始化时由管理员执行。不给业务用户 docker 组或 sudo 权限。
set -euo pipefail
[[ $EUID == 0 && $# == 1 ]] || { echo "usage: sudo bash deploy/prepare-host.sh <existing-user>" >&2; exit 2; }
[[ $(id -u "$1") -ge 1000 ]] || { echo "需要已有普通账号" >&2; exit 2; }
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io docker-compose-v2 uidmap rootlesskit \
  slirp4netns dbus-user-session fuse-overlayfs ca-certificates curl git gnupg python3-venv
loginctl enable-linger "$1"
docker compose version

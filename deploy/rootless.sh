#!/usr/bin/env bash
# Ubuntu 的 docker.io 包可能不附 rootless 安装脚本和 Buildx。只解包通过签名检查的组件。
set -euo pipefail
[[ $EUID != 0 ]] || { echo "请切换到普通部署用户。" >&2; exit 2; }
export PATH="$HOME/.local/bin:$PATH"
export DOCKER_HOST="unix:///run/user/$(id -u)/docker.sock"
if docker info >/dev/null 2>&1 && docker buildx version >/dev/null 2>&1; then exit 0; fi
for bin in rootlesskit newuidmap newgidmap slirp4netns docker dockerd gpg gpgv; do
  command -v "$bin" >/dev/null || { echo "缺少 $bin，请先执行 deploy/prepare-host.sh" >&2; exit 2; }
done
umask 077
mkdir -p "$HOME/.local/bin" "$HOME/.docker/cli-plugins"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
repo=${DOCKER_APT_REPO:-https://download.docker.com/linux/ubuntu}
dist="dists/noble"
architecture=$(dpkg --print-architecture)
packages="stable/binary-$architecture/Packages.gz"
fetch() { curl -fsSL --proto '=https' --retry 3 --max-time 180 "$repo/$1" -o "$2"; }
fetch gpg docker.key
gpg --batch --dearmor <docker.key >docker.gpg
fetch "$dist/InRelease" InRelease
gpgv --status-fd 1 --keyring "$work/docker.gpg" InRelease >signed
grep -E '^\[GNUPG:\] VALIDSIG .*9DC858229FC7DD38854AE2D88D81803C0EBFCD88$' signed >/dev/null
fetch "$dist/$packages" Packages.gz
awk -v name="$packages" 'length($1)==64 && $3==name {print $1," Packages.gz"}' InRelease | sha256sum -c -
gzip -dc Packages.gz >Packages
unpack() {
  local package=$1 revision=$2 deb hash
  read -r deb hash < <(awk -v pkg="$package" -v ver="$revision" '
      /^Filename: / {f=$2}
      /^SHA256: / && index(f, "/"pkg"_"ver) {print f,$2}
    ' Packages | sort -V | tail -1)
  fetch "$deb" "$package.deb"
  echo "$hash  $package.deb" | sha256sum -c -
  dpkg-deb -x "$package.deb" "$package"
}
if ! docker buildx version >/dev/null 2>&1; then
  unpack docker-buildx-plugin ""
  install -m 0755 docker-buildx-plugin/usr/libexec/docker/cli-plugins/docker-buildx "$HOME/.docker/cli-plugins/"
fi
if ! docker info >/dev/null 2>&1; then
  if ! command -v dockerd-rootless-setuptool.sh >/dev/null; then
    version=$(dockerd --version | awk -F '[ ,]+' '{print $3}')
    unpack docker-ce-rootless-extras "$version-"
    install -m 0755 docker-ce-rootless-extras/usr/bin/dockerd-rootless*.sh "$HOME/.local/bin/"
    if [[ ! -e $HOME/.local/bin/docker ]]; then
      ln -s /usr/bin/docker "$HOME/.local/bin/docker"
    fi
  fi
  env -u DOCKER_HOST dockerd-rootless-setuptool.sh install
  systemctl --user enable --now docker
fi
docker info --format '{{.ServerVersion}} {{.SecurityOptions}}'

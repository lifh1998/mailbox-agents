# 从 GitHub 部署一台云服务器

[首页](../README.md) · [使用指南](getting-started.md) · [协助与权限](assistance.md) · [替换存储驱动](development.md#替换存储驱动)

本仓库提供 Ubuntu 24.04 单机部署。Compose 项目包含应用、PostgreSQL 17 和 Redis 7。应用在容器内启动独立的船厂 MCP 子进程。文件原件使用持久卷，模型通过百炼接口访问。脚本不创建新的云资源。

## 首次准备

以下步骤假定已通过 SSH 进入普通账号。先确认服务器能访问 GitHub、Python 包索引和镜像源。默认使用 Docker 官方镜像在 Amazon ECR Public 上的发布地址。初次构建包含可选的 WASI 运行时，下载量较大。

```bash
git clone https://github.com/lifh1998/mailbox-agents.git
cd mailbox-agents
```

已有可用的 Docker 引擎、Compose v2 和 Buildx 时可以直接配置密钥。已有其他 Docker 上下文时，显式设置 `DOCKER_HOST` 指向希望使用的引擎。

新机器由管理员先检查并执行一次 [prepare-host.sh](../deploy/prepare-host.sh)。参数是现有的普通 Linux 账号。安装完成后用该账号重新登录。安装脚本无需给这个账号分配 sudo 或 docker 组权限。

```bash
sudo bash deploy/prepare-host.sh ecs-user
```

使用已经单独安装好系统软件的服务器时，普通账号可执行 `bash deploy/rootless.sh`。该脚本检查用户态 Docker，必要时按已安装的 Engine 版本获取 Docker 官方 rootless 辅助脚本与 Buildx，校验软件仓库签名和包摘要后在用户目录安装。镜像源网络受限时可先设置以下变量，保留签名校验。

```bash
export DOCKER_APT_REPO=https://mirrors.aliyun.com/docker-ce/linux/ubuntu
export PACKAGE_INDEX=https://mirrors.aliyun.com/pypi/simple/
```

## 配置模型并启动

仅在首次设置或主动轮换时写入按量模型密钥。不要将密钥作为命令参数发送。以下命令不会覆盖已有文件。

```bash
umask 077
mkdir -p "$HOME/.config/mailbox-agents"
read -rsp '百炼按量 API Key ' model_key
(set -C; printf '%s' "$model_key" > "$HOME/.config/mailbox-agents/dashscope.key")
unset model_key
bash deploy.sh release
```

脚本以本地提交号标识镜像，先在独立 Compose 项目启动测试数据库、Redis 和脚本模型验收容器，全部通过后启动正式应用。正式密钥仅挂载到应用容器。真实对话、自动提取和语义向量化都可能产生模型费用。默认仅监听服务器 `127.0.0.1:8010`，PostgreSQL 和 Redis 仅能通过容器内部网络访问。

## 命令与更新

| 命令 | 行为 |
| --- | --- |
| `bash deploy.sh infra` | 只启动正式数据库和 Redis 并等待健康检查 |
| `bash deploy.sh verify` | 只做离线验收，不要求模型密钥。测试结束停止并移除测试容器和网络，保留命名卷 |
| `bash deploy.sh release` | 构建并测试当前版本，通过后部署同一镜像 |
| `bash deploy.sh update` | 要求 Git 工作树干净，从 origin/main 仅快进更新并执行 release |
| `bash deploy.sh up` | 构建并启动当前版本，适用于已单独验收的版本 |
| `bash deploy.sh status` | 查看当前服务、状态和端口 |
| `bash deploy.sh stop` | 停止正式服务，保留数据 |

在自己的电脑上建立 SSH 转发，将下面的账号、主机和私钥路径换成自己的值。首次连接前从云控制台核对主机指纹。

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18010:127.0.0.1:8010 -i /path/to/key.pem user@host
```

保持 SSH 运行，访问[本机转发入口](http://127.0.0.1:18010/)。不要把演示应用直接开放给不受信任的用户。用户 ID 在默认演示模式中仅用于区分数据。

## 身份验证

设置 `TEAM_AUTH_FILE` 后，服务端根据用户与高熵随机令牌的映射验证身份，前端锁定登录用户。未设置时保留单机演示模式。文件内容无效或不可读会阻止受保护应用启动。浏览器通过 HTTP Basic 提交用户名和原令牌，凭据必须经 HTTPS 或可信的本机 SSH 转发传输。参见 [MDN HTTP 认证说明](https://developer.mozilla.org/en-US/docs/Web/HTTP/Guides/Authentication)。

可以在服务器的私有终端运行以下命令生成一份初始凭据。将输出的令牌保存在密码管理器中，不要在共享终端或流水线日志中运行。

```bash
umask 077
mkdir -p "$HOME/.config/mailbox-agents"
python3 - <<'PY'
import hashlib, json, secrets
from pathlib import Path
path = Path.home() / ".config/mailbox-agents/users.json"
token = secrets.token_urlsafe(32)
with path.open("x", encoding="utf-8") as file:
    json.dump({"alice": hashlib.sha256(token.encode()).hexdigest()}, file)
print("alice", token)
PY
```

把 `TEAM_AUTH_FILE=/home/实际用户名/.config/mailbox-agents/users.json` 写入配置目录的 `compose.env`，替换为真实绝对路径，重新部署。Compose 通过只读 secret 挂载文件。使用 Python 启动时直接设置环境变量。为其他用户分别生成独立随机令牌，按用户名追加摘要。仅使用随机长令牌，不能以短密码替代。轮换或删除用户后重启应用。认证控制会话和工作空间的身份，船厂示例的业务库存仍由 MCP 进程共享。

反向代理请保留外部请求 Host 和协议，仅信任受控代理传递的转发头。写请求会检查浏览器提供的来源。不可把密钥放入查询字符串。

## 就绪检查与数据库升级

- `/health/live` 仅检查响应进程。`/health/ready` 检查调度及续租任务、数据库访问和已配置的 Redis，故障时返回 503。Compose 使用就绪探针。探针不会调用计费模型。调度或续租循环超过 30 秒未完成一次检查时也会变为未就绪。启用 INFO 级日志后，调度器约每分钟汇总活跃数、本周期领取数、恢复数、失败数与距上次成功扫描的秒数。
- [迁移脚本](../core/adapters/postgres/migrations)在每个团队 schema 内由独占事务按序执行，`schema_migrations` 记录版本和校验值。旧库首次升级会补全缺失结构并保留已有记录。已应用脚本不得改写，升级追加连续编号的 SQL。迁移失败回滚，版本超前或已记录的校验值不符时停止启动。
- 更新代码前备份数据库和文件卷，先在备份副本核验升级。新版本不自动降级表结构，回滚需要匹配的备份和应用版本。连接池可替换失效连接，不会重放提交结果未知的业务操作。

## 运维边界

- 服务凭据保存在独立目录 `~/.config/mailbox-agents`。首次启动生成 `compose.env`。数据库卷初始化时使用其中的随机凭据，已有数据卷不得直接重建或覆盖该文件。请妥善备份凭据，避免把完整的 Compose 配置输出到日志。
- 数据库和文件原件分别存放在 `database`、`artifacts` 命名卷中。升级前备份这两个卷，停止在途工作，按版本验证恢复。Redis 的 `redis-data` 卷存储事件回放数据。正式工作不依赖 Redis 的单次通知可靠送达。
- 演示库存只保存在 MCP 内存中。重启应用会重置库存，PostgreSQL 中的历史记录不会随之删除。旧 SQLite 文件不做自动迁移。
- 首次初始化需要足够磁盘空间。保留旧版本以备回滚，定期用 `docker system df` 检查镜像和构建缓存。部署脚本不自动清理数据卷。
- 如需跨会话语义召回，按[Milvus 接入步骤](memory.md#启用-milvus)设置开关后执行 `bash deploy.sh release`。默认使用单进程 Lite 和独立的 `memory-index` 卷，亦可连接私有 Milvus 服务。
- 在配置目录的 `compose.env` 里可追加 `TEAM_MEMORY=on` 以开启长期记忆。Compose 默认关闭自动提取，需要时再设置 `TEAM_MEMORY_AUTO_EXTRACT=on`。使用 `DASHSCOPE_MODEL` 指定模型，`TEAM_PORT` 调整本机监听端口，`WITH_SANDBOX=0` 跳过沙箱依赖。

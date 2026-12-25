# iptv-epg

IPTV EPG / M3U 自动刷新服务（Docker，Python 标准库实现，无第三方依赖）。

它定期重放运营商的 IPTV EPG 认证流程，用新的 token 拉取频道与节目单，在输出目录原子生成：

| 文件 | 编码 | 用途 |
|---|---|---|
| `live.m3u` | GB18030 | 通用播放列表：支持时移的频道输出 `rtsp://`（经 rtp2httpd 转发），其余输出组播 `/udp/` 地址 |
| `live-full.m3u` | UTF-8 | 全量 `/udp/` 播放列表，时移频道附带 `catchup="default"` 与 `catchup-source` 回看模板 |
| `epg.xml` | UTF-8 (XMLTV) | 当天节目单，供 TV Station 等播放器显示与回看 |

同时内置一个轻量管理页与 HTTP 接口，可查看运行状态、更新日志并手动触发刷新。

## 工作方式

1. 通过容器内 `ssh`（专用只读密钥）到 OpenWrt 路由器执行 `ip -4 -o addr show br-iptv`，取得 `br-iptv` 接口当前的运营商内网 IP（`StbIP`）。该 IP 变化或跨日都会触发刷新。
2. 以 `StbIP` 重放 6 步 EPG HTTP 认证（`auth.jsp` → `index.jsp` → `funcportalauth.jsp` → `frame.jsp` → `frameset_judger.jsp` → `frameset_builder.jsp`），解析全部频道记录。
3. 拉取参考分组 M3U（`EPG_GROUP_SOURCE`，按 `tvg-id` 匹配），补齐分组、频道号等属性。
4. 写入 `live.m3u` 与 `live-full.m3u`（先校验数量，再原子替换）。
5. 逐频道拉取当天节目单并生成 `epg.xml`；有效频道数达到 `EPG_MIN_CHANNELS` 才替换旧文件，否则保留旧文件并按失败重试。
6. 循环调度：启动即刷新；正常每 `EPG_REFRESH_INTERVAL`（默认 4 小时）刷新一次；失败或 EPG 不完整时每 `EPG_RETRY_INTERVAL`（默认 300 秒）重试；每 5 分钟检查 `br-iptv` IP 是否变化。

## 目录结构

```
.
├── app/refresh.py                    # 全部逻辑：抓取、生成、调度、管理接口
├── config/iptv-epg.conf.example      # 认证配置示例（真实配置不入库）
├── Dockerfile
├── docker-compose.yml
└── README.md
```

## 部署

### 1. 准备认证配置

```bash
mkdir -p config ssh cache out
cp config/iptv-epg.conf.example config/iptv-epg.conf
# 编辑 config/iptv-epg.conf，填入 USERID / STBID / AUTHENTICATOR
chmod 600 config/iptv-epg.conf
```

### 2. 准备 SSH 只读密钥

容器需要 SSH 到路由器读取 `br-iptv` 的 IP，建议只授权这一条只读命令：

```bash
ssh-keygen -t ed25519 -N '' -C iptv-epg-docker -f ssh/id_ed25519
```

把 `ssh/id_ed25519.pub` 追加到路由器 `/etc/dropbear/authorized_keys`（如需限制命令，可在路由器侧通过 `restrict` / `command` 选项收紧，或在 Dropbear 配置中管理）。

生成 `known_hosts`：

```bash
ssh-keyscan -t ed25519 192.168.10.1 > ssh/known_hosts
```

> 注意：部分路由器固件（如 OpenWrt LuCI 保存 Dropbear 配置时）可能重写 `authorized_keys`，若日志出现 `Permission denied (publickey)`，请确认该公钥仍在。

### 3. 调整 `docker-compose.yml`

示例中的挂载路径、`user` 与端口按需修改：

- `/vol1/1005/Applications/nginx/html/iptv:/out`：输出目录（需由 nginx/静态服务器对外发布）
- `config/iptv-epg.conf`、`ssh/`：只读挂入容器
- `cache/`：持久化日志 `refresh.log` 与状态 `status.json`
- `user: "1005:1001"`：对应宿主机目录属主；容器内已同步写入同名 `billw` 账号供 `ssh` 客户端使用
- `8088:8088`：管理页与接口端口

### 4. 启动

```bash
docker compose up -d --build
docker compose ps          # 等待 healthy
curl http://127.0.0.1:8088/api/status
```

发布后的产物路径示例：

- `http://<host>:<port>/iptv/live.m3u`
- `http://<host>:<port>/iptv/live-full.m3u`
- `http://<host>:<port>/iptv/epg.xml`

## 配置项

### 认证配置（`config/iptv-epg.conf`，`KEY=VALUE`，支持 `export ` 前缀与引号）

| 键 | 说明 |
|---|---|
| `USERID` | IPTV 账号（必填） |
| `STBID` | 机顶盒标识（必填） |
| `AUTHENTICATOR` | 认证串（必填） |

### 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `EPG_BASE` | `http://10.136.0.43:8080` | EPG 平台地址 |
| `RTP2HTTPD_BASE` | `http://192.168.10.1:4022` | rtp2httpd 地址，用于生成 M3U 中的 `/udp/`、`/rtsp/` 地址 |
| `EPG_GROUP_SOURCE` | `http://192.168.10.66:8080/iptv.m3u` | 参考分组 M3U（按 `tvg-id` 匹配分组/频道号；失败时用缓存或“未分组”） |
| `EPG_OUT_DIR` | `/out` | 产物输出目录 |
| `EPG_CACHE_DIR` | `/app/cache` | 缓存目录（参考 M3U 缓存） |
| `EPG_CONFIG` | `/app/config/iptv-epg.conf` | 认证配置文件 |
| `EPG_SSH_KEY` | `/app/ssh/id_ed25519` | SSH 私钥 |
| `EPG_SSH_KNOWN_HOSTS` | `/app/ssh/known_hosts` | SSH known_hosts |
| `EPG_ROUTER` | `root@192.168.10.1` | 路由器 SSH 目标 |
| `EPG_REFRESH_INTERVAL` | `14400` | 正常刷新周期（秒） |
| `EPG_RETRY_INTERVAL` | `300` | 失败/不完整重试间隔（秒） |
| `EPG_BR_IP_CHECK_INTERVAL` | `300` | 检查 `br-iptv` IP 变化的间隔（秒） |
| `EPG_MIN_CHANNELS` | `120` | 至少多少个频道有节目单才替换 `epg.xml` |
| `EPG_CHANNEL_DELAY` | `0.15` | 逐频道抓取节目单的间隔（秒） |
| `EPG_ADMIN_LISTEN` | `0.0.0.0` | 管理接口监听地址（建议仅内网） |
| `EPG_ADMIN_PORT` | `8088` | 管理接口端口 |
| `EPG_LOG_FILE` | `<cache>/refresh.log` | 日志文件（1 MB 自动轮转为 `.1`） |
| `EPG_STATUS_FILE` | `<cache>/status.json` | 状态文件 |

## 管理接口

访问 `http://<host>:8088/` 可打开简易管理页：查看状态、最近日志、点击“立即刷新”。

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/` | 管理页面（移动端适配） |
| `GET` | `/api/health` | 健康检查 |
| `GET` | `/api/status` | 容器状态、上次刷新结果、下次计划时间、产物更新时间与大小等 |
| `GET` | `/api/logs?lines=200` | 最近日志（JSON）；加 `&format=text` 返回纯文本 |
| `POST` | `/api/refresh` | 手动触发刷新，异步执行返回 `202`；已有任务在跑返回 `409` |

手动刷新与定时刷新共用同一把互斥锁，不会并发打上游。

## 调度与容错

- 每次刷新分别记录 M3U 与 EPG 是否成功；**EPG 频道数不足或抓取异常时整体视为不完整**，即使 M3U 已更新也会按 `EPG_RETRY_INTERVAL` 重试，而不是等下一个 4 小时周期。
- M3U 先校验数量（总数、RTSP 数、catchup 数）再原子替换，校验失败不会写坏线上文件。
- `epg.xml` 仅在有效频道数 `>= EPG_MIN_CHANNELS` 时原子替换，否则保留旧文件。
- 启动时载入 `refresh.log` 尾部到内存，重启后仍可在管理页查看历史日志。
- `docker-compose.yml` 已配置基于 `/api/health` 的健康检查。

## 常见问题

| 现象 | 排查 |
|---|---|
| 日志反复 `ssh failed ... Permission denied (publickey)` | 路由器 `authorized_keys` 缺少容器公钥，补回后下一轮（或点手动刷新）即恢复 |
| 日志 `epg.xml NOT updated (only N/M channels have programmes ...)` | 上游当天节目单不全或拉取失败；服务会自动重试，`/api/status` 的 `last_attempt` 可看具体数量 |
| 日志 `auth failed: no UserToken` | 认证串失效或 `StbIP` 不在运营商白名单（确认路由器 `br-iptv` IP 已更新） |
| 日志 `config incomplete: missing ...` | `config/iptv-epg.conf` 缺键或权限不可读 |

## 安全说明

- 仓库**不包含**任何真实账号、认证串、私钥或运行缓存，请勿把 `config/iptv-epg.conf`、`ssh/`、`cache/` 提交入库（已在 `.gitignore` 中忽略）。
- 管理接口无内置鉴权，默认对局域网开放；如需公网访问请在前面加反向代理与访问控制。
- 容器内公钥对路由器应尽量只授予读取 `br-iptv` IP 的最小权限。

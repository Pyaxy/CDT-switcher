# CDT-switcher

CDT-switcher 是运行在独立 Linux 控制机上的阿里云国际站 ECS 轮换服务。程序根据账户的本月 CDT 非中国内地流量和累计运行时长选择节点，启动并验证目标服务后，将原节点置于节省停机状态。

项目适用于多个账户各管理一台 ECS 的场景。支持通过可选的 Web 管理台或 Telegram Bot 查询状态、切换节点和执行保护停机；可选启用账户账单查询与每日费用汇总。

## 功能

- **节点调度**：根据流量、运行时长和账户可用性选择目标，支持自动及手动切换。
- **服务检查**：通过实例状态、公网 IP 和 TCP 端口检查确认目标可用，再停止原节点。
- **额度保护**：节点超出配置阈值后切换；无候选时执行全局保护停机，切换持续失败时按宽限期停止已确认运行且超额的节点，即使其他节点状态未知；其他自动云端写操作通常在状态未知时暂停。
- **状态持久化**：保存切换进度、运行时长、流量快照和事件记录。
- **可选 Web 管理台**：内置单文件控制台，提供总览、节点管理、趋势分析、事件与实时日志、脱敏配置查看及节点切换/熔断/恢复/刷新控制（默认关闭，支持单密码登录与只读模式）。
- **可选 Telegram 管理**：通过本地 SQLite 发件箱持久化待发送通知并在重启后继续重试（极端情况下可能重复投递），提供运行报告、流量查询和控制命令；仅使用 Web 管理台时可关闭或省略。
- **账户账单**：查询本月税前费用和产品明细，在每日运行报告中附加账户费用。
- **可选 OOS 恢复**：使用当班标签选择需要定时启动的实例。

## 部署条件

- 一台持续在线的 Linux 控制机，独立于被管理的实例。
- 已创建的 ECS、稳定公网地址和随系统启动的业务服务；实例需支持 `StopCharging` 节省停机。
- 各账户的 CDT 服务已开通，相关公网流量已纳入 CDT 计量。
- 每个账户各自的 RAM 用户凭据，以及具有查询、启停和标签管理权限的自定义策略。
- 可选：Telegram Bot Token 和授权聊天 ID（仅使用 Web 管理台时可不配置 Telegram）。

稳态目标是保留一个运行节点；切换期间可短暂同时运行多个节点。实际服务连续性受库存、抢占回收、网络和业务服务状态影响。项目管理已有实例，不负责购买实例、创建替代实例、分配 EIP 或更新客户端路由。

## 部署流程

1. 完成[控制台准备与最小权限配置](docs/permissions.md)。
2. 按[部署指南](docs/deploy.md)使用 Git、uv 和 systemd 安装服务。
3. 填写 [config.example.yaml](config.example.yaml) 中的账户、阈值，以及可选的 Web 管理台或 Telegram 配置。
4. 完成只读验证，启动服务后通过 Web 管理台或 Telegram `/check` 检查运行状态。
5. 按需配置[账单查询](docs/billing.md)或 [OOS 定时恢复](docs/oos-setup.md)。

Python 最低版本为 3.10，部署指南使用 Python 3.12。配置和运行数据保存在控制机本地。

## Telegram 命令

Telegram 为可选控制与通知入口；仅使用 Web 管理台时可设置 `telegram.enabled: false` 或省略 `telegram` 配置节。启用 Telegram 后支持以下命令：

| 命令 | 功能 |
| --- | --- |
| `/check` | 查看系统状态、切换进度及各节点的运行时长和流量快照。 |
| `/traffic` | 刷新并查看各账户本月 CDT 流量。 |
| `/switch` | 根据调度规则选择并切换节点。 |
| `/switch A` | 切换至账号键 `A` 对应的节点。 |
| `/breaker confirm` | 停止全部受管实例并确认节省停机。 |
| `/resume` | 从全局保护停机中恢复，仍需满足节点资格条件。 |
| `/last` | 查看最近 10 条事件。 |
| `/bill` | 查看全部账户本月税前费用，需启用账单功能。 |
| `/bill A` | 按产品展开账户 `A` 的费用，需启用账单功能。 |

`/switch`、`/resume` 和 `/breaker confirm` 控制意图有效期为 120 秒，过期后不会执行。

账号键来自 `accounts` 映射；`instance_name` 用作显示名称。`telegram.chat_ids` 授权整个聊天，在授权群组内具有发送命令权限的成员均可触发控制操作。报告和通知发送到全部授权聊天。

## 可选账单功能

为各账户配置的 RAM 用户增加 `bss:DescribeBillList` 权限，并在 `config.yaml` 顶层设置：

```yaml
billing:
  enabled: true
```

重启后启用 `/bill` 和每日 23:58（UTC+8）的费用汇总。手动查询在五分钟内复用账户结果；失败显示当前金额未知，同月旧结果附带查询时间。账单统计范围为凭据所属账户，默认仅用于报告。可选设置 `billing.threshold_usd`，按每账号本月 USD 正向费用（包含预付费）参与额度保护；启用后默认每小时后台刷新，超额证据按月持久化。账单存在延迟，不能作为实时费用硬上限。授权、金额口径和终端查询见[账单指南](docs/billing.md)。

## 可选 Web 管理台

在 `config.yaml` 顶层配置（默认关闭，修改后重启主程序）：

```yaml
web_ui:
  enabled: true
  listen: "127.0.0.1:8788"
  password: "scrypt$<生成的哈希>"    # 也支持明文，或通过环境变量 WEB_UI_PASSWORD 提供
  trust_proxy: false                # 通过本机 Caddy / Nginx 反代暴露公网时设为 true
  trusted_hosts: []                 # 公网反代域名白名单，如 ["cdt.example.com"]；回环地址始终放行
  allow_remote: false               # 默认仅绑定回环；非回环直接监听时才设为 true
  session_ttl_hours: 168            # 登录态有效期（小时，默认 7 天）
  read_only: false                  # true 时仅开放只读观测，屏蔽所有控制操作
```

生成推荐的 `scrypt` 密码哈希（零额外依赖）：

```bash
python -m cdt_switcher.web hash-password
```

- **主要视图与能力**：提供总览（含 T1–T5 切换流水线、全局告警横幅与快捷控制）、节点管理（CDT/实时流量、运行时长、账单与单节点切换）、趋势分析（7 天/30 天/当月流量曲线与多月对比）、活动与日志（事件检索、实时脱敏日志与 Telegram 发件箱）以及只读脱敏配置与会话管理；支持浅色/深色主题切换与自适应轮询（稳态 10 秒，切换中或触发操作后 30 秒内提速至 2 秒，页面切至后台自动暂停）。
- **本地访问（SSH 隧道）**：保持 `listen: "127.0.0.1:8788"`，在本地执行端口转发后访问 `http://127.0.0.1:8788/`：

  ```bash
  ssh -N -L 8788:127.0.0.1:8788 user@控制机地址
  ```

- **公网访问（本机 Caddy HTTPS 反代）**：将 `trust_proxy` 设为 `true` 并在 `trusted_hosts` 填入公网域名，Caddy 配置如下：

  ```caddyfile
  cdt.example.com {
      reverse_proxy 127.0.0.1:8788
  }
  ```

- **安全边界**：默认仅允许绑定回环地址（`127.0.0.1` / `[::1]`），开启写操作、开启 `trust_proxy: true`、设置 `trusted_hosts` 或开启 `allow_remote` 时强制要求配置非空密码（免密模式仅限严格本地回环、未启用 `trust_proxy` / `trusted_hosts` / `allow_remote` 且 `read_only: true`）。单密码登录后在 SQLite 持久化会话令牌哈希（`HttpOnly`、`SameSite=Lax`，本机受信任 HTTPS 反代下自动附加 `Secure`），支持单端退出和退出所有设备，修改 `web_ui.password`（或 `WEB_UI_PASSWORD`）并重启后会自动使所有旧登录会话失效；具备按客户端 IP 的暴力破解锁定（5 次失败锁定 10 分钟）与并发/全局限流、`Host` 白名单校验、写接口 CSRF 校验、严格 CSP（零外链静态资源）以及快照/日志/配置中的敏感信息自动脱敏。

详细部署与反代配置见[部署指南](docs/deploy.md#32-可选功能)。

## 运行边界

- 同一批实例由一个控制器管理。本机文件锁不能协调不同主机上的控制器。
- 流量查询和账单数据存在延迟，阈值需要按账户实际额度和业务流量留出余量。
- 运行时长用于调度均衡，根据巡检观测累计，不等于云平台的计费时长。
- 节省停机不代表账户全部资源停止计费；磁盘、EIP 等资源费用需单独核对。
- TCP 探测验证端口连通性，业务认证及端到端可用性由业务客户端验证。

状态、切换步骤、持久化和故障处理见[运行机制](docs/state-machine.md)。

## 代码结构

使用 `python -m cdt_switcher config.yaml` 启动主控制器，独立账单查询使用 `python -m cdt_switcher.billing`，生成 Web 登录密码哈希使用 `python -m cdt_switcher.web hash-password`：

- `cdt_switcher/config.py`、`models.py`、`clock.py`：配置校验、共享数据类型与时间规则。
- `cdt_switcher/aliyun.py`：阿里云 ECS/CDT API 适配。
- `cdt_switcher/realtime_traffic.py`：可选 Komari 实时流量采集与 UTC+8 月度累加。
- `cdt_switcher/billing.py`：账单查询及独立命令行入口。
- `cdt_switcher/storage.py`：SQLite 数据与 JSON 切换进度持久化。
- `cdt_switcher/telegram.py`：可选 Telegram 收发、重试与持久发件箱。
- `cdt_switcher/rotator.py`：节点选择、切换状态机、保护逻辑和报告。
- `cdt_switcher/app.py`：进程锁、调度器、HTTP 服务与启动退出。
- `cdt_switcher/web/`：Web 管理台后端，包含 `auth.py`（单密码鉴权、SQLite 会话与限流）、`snapshot.py`（脱敏状态快照）、`queries.py`（趋势/事件/发件箱查询）、`log_buffer.py`（内存脱敏日志缓冲）、`server.py`（HTTP/API 服务）、`__main__.py`（密码哈希 CLI）及预构建单文件页面 `management.html`。
- `frontend/`：Web 管理台前端源码（Vue 3 + TypeScript + Vite + Tailwind CSS + `vite-plugin-singlefile`），构建产物直接输出到 `cdt_switcher/web/management.html`（生产部署无需安装 Node.js）。
- `pyproject.toml`、`requirements.txt`、`cdt-switcher.service`：包元数据、依赖清单与 systemd 服务定义。

部署时保留完整仓库；从早期根目录 `cdt_switcher.py` 启动方式升级时，需按[部署指南](docs/deploy.md#7-更新代码与配置)重新安装 `cdt-switcher.service` 并执行 `systemctl daemon-reload`。

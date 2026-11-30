# CDT-switcher

CDT-switcher 是运行在独立 Linux 控制机上的阿里云国际站 ECS 轮换服务。程序根据账户的本月 CDT 非中国内地流量和累计运行时长选择节点，启动并验证目标服务后，将原节点置于节省停机状态。

项目适用于多个账户各管理一台 ECS 的场景。Telegram 提供状态查询、节点切换和保护停机命令；可选启用账户账单查询与每日费用汇总。

## 功能

- **节点调度**：根据流量、运行时长和账户可用性选择目标，支持自动及手动切换。
- **服务检查**：通过实例状态、公网 IP 和 TCP 端口检查确认目标可用，再停止原节点。
- **额度保护**：节点超出配置阈值后切换；无候选时执行全局保护停机，切换持续失败时按宽限期停止已确认运行且超额的节点，即使其他节点状态未知；其他自动云端写操作通常在状态未知时暂停。
- **状态持久化**：保存切换进度、运行时长、流量快照和事件记录。
- **Telegram 管理**：通过本地 SQLite 发件箱持久化待发送通知并在重启后继续重试（极端情况下可能重复投递），提供运行报告、流量查询和控制命令。
- **账户账单**：查询本月税前费用和产品明细，在每日运行报告中附加账户费用。
- **可选 OOS 恢复**：使用当班标签选择需要定时启动的实例。
- **可选只读状态页**：在本地回环地址提供只读运行状态页面与 JSON 快照接口（默认关闭）。

## 部署条件

- 一台持续在线的 Linux 控制机，独立于被管理的实例。
- 已创建的 ECS、稳定公网地址和随系统启动的业务服务；实例需支持 `StopCharging` 节省停机。
- 各账户的 CDT 服务已开通，相关公网流量已纳入 CDT 计量。
- 每个账户各自的 RAM 用户凭据，以及具有查询、启停和标签管理权限的自定义策略。
- Telegram Bot Token 和授权聊天 ID。

稳态目标是保留一个运行节点；切换期间可短暂同时运行多个节点。实际服务连续性受库存、抢占回收、网络和业务服务状态影响。项目管理已有实例，不负责购买实例、创建替代实例、分配 EIP 或更新客户端路由。

## 部署流程

1. 完成[控制台准备与最小权限配置](docs/permissions.md)。
2. 按[部署指南](docs/deploy.md)使用 Git、uv 和 systemd 安装服务。
3. 填写 [config.example.yaml](config.example.yaml) 中的账户、Telegram 和阈值配置。
4. 完成只读验证，启动服务后通过 `/check` 检查运行状态。
5. 按需配置[账单查询](docs/billing.md)或 [OOS 定时恢复](docs/oos-setup.md)。

Python 最低版本为 3.10，部署指南使用 Python 3.12。配置和运行数据保存在控制机本地。

## Telegram 命令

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

## 可选只读状态页

在 `config.yaml` 顶层设置（默认关闭）：

```yaml
status_page:
  enabled: true
  listen: "127.0.0.1:8788"
```

状态页仅允许绑定本地回环地址（`127.0.0.1` 或 `[::1]`），仅支持只读 `GET /` 与 `GET /api/status`（展示本地缓存/持久化快照及其采集时间），不提供任何控制接口，不触发强制云端刷新，不返回 CORS 头，不输出密钥凭据，并校验 `Host` 头以防 DNS 重绑定。从本机远程查看时请使用 SSH 本地端口转发：

```bash
ssh -N -L 8788:127.0.0.1:8788 user@控制机地址
```

随后在本地浏览器访问 `http://127.0.0.1:8788/`。

## 运行边界

- 同一批实例由一个控制器管理。本机文件锁不能协调不同主机上的控制器。
- 流量查询和账单数据存在延迟，阈值需要按账户实际额度和业务流量留出余量。
- 运行时长用于调度均衡，根据巡检观测累计，不等于云平台的计费时长。
- 节省停机不代表账户全部资源停止计费；磁盘、EIP 等资源费用需单独核对。
- TCP 探测验证端口连通性，业务认证及端到端可用性由业务客户端验证。

状态、切换步骤、持久化和故障处理见[运行机制](docs/state-machine.md)。

## 代码结构

使用 `python -m cdt_switcher config.yaml` 启动主控制器，独立账单查询使用 `python -m cdt_switcher.billing`：

- `cdt_switcher/config.py`、`models.py`、`clock.py`：配置校验、共享数据类型与时间规则。
- `cdt_switcher/aliyun.py`：阿里云 ECS/CDT API 适配。
- `cdt_switcher/realtime_traffic.py`：可选 Komari 实时流量采集与 UTC+8 月度累加。
- `cdt_switcher/billing.py`：账单查询及独立命令行入口。
- `cdt_switcher/storage.py`：SQLite 数据与 JSON 切换进度持久化。
- `cdt_switcher/telegram.py`：Telegram 收发、重试与持久发件箱。
- `cdt_switcher/rotator.py`：节点选择、切换状态机、保护逻辑和报告。
- `cdt_switcher/app.py`：进程锁、调度器、HTTP 服务与启动退出。
- `cdt_switcher/status/`：`snapshot.py`（状态快照）、`page.py`（只读 HTTP 服务）与 `web/`（页面 HTML、CSS、JavaScript，启动状态页时组合为单个页面响应）。
- `pyproject.toml`、`requirements.txt`、`cdt-switcher.service`：包元数据、依赖清单与 systemd 服务定义。

部署时保留完整仓库；从早期根目录 `cdt_switcher.py` 启动方式升级时，需按[部署指南](docs/deploy.md#7-更新代码与配置)重新安装 `cdt-switcher.service` 并执行 `systemctl daemon-reload`。

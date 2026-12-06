# 部署指南

本文使用 Debian/Ubuntu、Git、uv 和 systemd，在独立 Linux 控制机上部署 CDT-switcher。其他发行版需调整软件包及服务管理命令。

## 1. 部署准备

先完成[控制台准备与最小权限](permissions.md)中的 ECS/CDT 配置和 RAM 授权。准备各账户的地域、实例 ID、RAM AccessKey、公网地址，以及可选的 Telegram Bot Token 或 Web 管理台登录密码。

控制机需要访问阿里云 API、各实例的业务 TCP 端口，以及启用 Telegram 时的 Telegram API。业务服务应随受管实例启动；客户端自行负责选择可用节点。一个受管实例组使用一个控制器。

以下安装命令在控制机的 root shell 中执行；使用 sudo 的管理员可先运行 `sudo -i`。`runuser -u cdt-switcher --` 表示以本地服务用户执行后续命令。

| 用途 | 默认值 |
| --- | --- |
| 服务用户、服务组 | `cdt-switcher` |
| 项目、配置和状态目录 | `/opt/cdt-switcher` |
| Python 虚拟环境 | `/opt/cdt-switcher/.venv` |
| uv | `/usr/local/bin/uv` |
| uv 托管的 Python | `/var/lib/cdt-switcher/python` |
| systemd 服务 | `cdt-switcher.service` |
| 日志 | systemd journal |

使用其他目录或服务用户时，同步修改 unit 的 `User`、`Group`、`WorkingDirectory`、`ExecStart` 及配置中的状态路径。

## 2. 安装代码与运行环境

### 2.1 安装系统工具并下载项目

```bash
apt-get update
apt-get install -y git curl ca-certificates tzdata nano

git clone https://github.com/Pyaxy/CDT-switcher.git /opt/cdt-switcher
cd /opt/cdt-switcher
```

已有安装使用本文的更新流程。首次安装前确认系统时间同步正常，Python 和 HTTPS 请求依赖正确的系统时间及证书。

### 2.2 创建服务用户

```bash
id cdt-switcher >/dev/null 2>&1 || useradd --system --user-group \
  --home-dir /opt/cdt-switcher --shell /usr/sbin/nologin cdt-switcher

chown -R cdt-switcher:cdt-switcher /opt/cdt-switcher
chmod 750 /opt/cdt-switcher
install -d -o cdt-switcher -g cdt-switcher -m 750 /var/lib/cdt-switcher
```

服务用户负责读取配置和写入数据库、状态及运行锁。RAM 用户负责阿里云 API 授权，两者独立。

### 2.3 安装 uv 与 Python 依赖

若 `/usr/local/bin/uv` 尚未安装，执行：

```bash
curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
```

在项目目录创建 Python 3.12 环境：

```bash
cd /opt/cdt-switcher
runuser -u cdt-switcher -- /usr/local/bin/uv --version

runuser -u cdt-switcher -- env UV_PYTHON_INSTALL_DIR=/var/lib/cdt-switcher/python \
  /usr/local/bin/uv venv --managed-python --python 3.12 .venv

runuser -u cdt-switcher -- /usr/local/bin/uv pip install \
  --python .venv/bin/python --no-cache -r requirements.txt

runuser -u cdt-switcher -- /usr/local/bin/uv pip check --python .venv/bin/python
runuser -u cdt-switcher -- .venv/bin/python --version
```

虚拟环境依赖 `/var/lib/cdt-switcher/python` 下的解释器，该目录需保持服务用户可访问。程序通过 `.venv/bin/python` 运行；uv 用于安装阶段的环境和依赖管理。安装参数见 [uv 官方文档](https://docs.astral.sh/uv/reference/environment/#uv_install_dir)。

## 3. 填写配置

首次创建配置文件：

```bash
cd /opt/cdt-switcher
runuser -u cdt-switcher -- cp -n config.example.yaml config.yaml
chmod 600 config.yaml
nano config.yaml
```

替换模板中的 `YOUR_*` 占位符和文档示例地址。所有配置节位于 YAML 顶层：

| 配置 | 必填 | 说明 |
| --- | --- | --- |
| `accounts` | 是 | 每个键对应一组账户凭据及一台受管 ECS。 |
| `accounts.<key>.region` | 是 | 实例所在地域 ID。 |
| `accounts.<key>.access_key_id` / `access_key_secret` | 是 | 该账户的控制器 RAM 用户凭据。 |
| `accounts.<key>.instance_id` | 是 | 已授权的 ECS 实例 ID。 |
| `accounts.<key>.eip` | 是 | 预期在实例信息中出现的公网地址。 |
| `accounts.<key>.service_port` | 是 | 控制机探测的公网 TCP 端口。 |
| `accounts.<key>.instance_name` | 否 | 通知显示名；未配置时使用观测到的 ECS 名称。 |
| `telegram.enabled` | 否 | 布尔值；省略时按是否填写 `bot_token` 判断。设为 `false` 或省略整个 `telegram` 节时关闭 Telegram。 |
| `telegram.bot_token` | 启用 Telegram 时 | Bot Token。 |
| `telegram.chat_ids` | 启用 Telegram 时 | 授权聊天的数字 ID 列表。 |
| `billing.enabled` | 否 | 布尔值，默认 `false`；开启账单命令和每日费用汇总。 |
| `web_ui.enabled` | 否 | 布尔值，默认 `false`；开启 Web 管理台。 |
| `web_ui.listen` | 否 | 默认 `"127.0.0.1:8788"`；默认仅允许回环地址，设为 `allow_remote: true` 后可绑定其他地址。 |
| `web_ui.password` | 写操作/反代/远程监听时 | 登录密码（支持明文或 `scrypt$` 哈希）；支持 `WEB_UI_PASSWORD` 环境变量覆盖。开启 `trust_proxy: true` 时也必须配置非空密码；修改密码并重启后会自动使所有旧登录会话失效。 |
| `web_ui.trust_proxy` / `trusted_hosts` | 否 | 本机反代暴露公网时设 `trust_proxy: true`，并在 `trusted_hosts` 中配置允许的域名白名单。 |
| `web_ui.read_only` | 否 | 布尔值，默认 `false`；设为 `true` 时仅开放只读观测并屏蔽所有控制操作。 |
| `thresholds` | 否 | 调度、探测、历史保留及状态路径参数。 |

账号键用于命令参数和本地历史记录，例如 `/switch A`、`/bill A`；运行期间应保持稳定。`chat_ids` 授权整个聊天，群组内的命令权限边界见 [Telegram 配置](permissions.md#6-telegram-bot-与聊天授权)。

安装环境准备完成后，可按该页面取得聊天 ID，再填写 `telegram.chat_ids`。

### 3.1 流量与运行时长

按账户实际非中国内地额度和业务需求设置：

```yaml
thresholds:
  traffic_threshold_gb: 188
  tmax_hours: 360
  db_path: /opt/cdt-switcher/rotator.db
  state_path: /opt/cdt-switcher/state.json
```

将字段合并到现有 `thresholds`，避免重复定义同名顶层键。程序以 `1024 ** 3` 换算流量，界面字段标记为 GB；核对控制台时需注意单位口径。流量累计范围、快照有效期和时长算法见[运行机制](state-machine.md)。

支持环境变量覆盖的字段在[配置示例](../config.example.yaml)中注明。systemd 服务不会继承交互式终端临时设置的环境变量；长期配置优先写入 YAML，或在 unit 的 `[Service]` 中使用 `Environment=`。

阈值的 YAML 值须使用对应的数值、整数、布尔值或列表类型。`accounts.<key>.service_port` 和 `telegram.chat_ids` 中的每个聊天 ID 都须写为整数，升级时请去掉这些值原有的引号。无效阈值、环境变量覆盖值和未替换的示例凭据会阻止启动，未知顶层字段会记录警告。实验性 webhook 的监听地址可写为 `127.0.0.1:8787`、`[::1]:8787`，或仅写端口字符串 `"8787"` 使用 IPv4 回环。

### 3.2 可选功能

- **可选 Telegram 模式**：仅使用 Web 管理台管理节点时，可在 `config.yaml` 中设置 `telegram.enabled: false` 或直接省略 `telegram` 节，控制器不会启动 Telegram 轮询与发件箱工作线程；85% 流量预警仍按月去重并写入事件日志供 Web 管理台展示。
- **账单查询**：按[账单指南](billing.md)增加只读权限并设置 `billing.enabled: true`。
- **Web 管理台（`web_ui`）**：默认关闭（`web_ui.enabled: false`，默认监听 `127.0.0.1:8788`）。仓库已预构建单文件前端 `cdt_switcher/web/management.html`，部署控制机**无需安装 Node.js**。
  - **生成密码哈希**：开启写操作（`read_only: false`）、开启 `trust_proxy: true`、配置 `trusted_hosts` 或开启 `allow_remote: true` 时必须配置非空密码（免密模式仅限严格本地回环、未开启 `trust_proxy` / `trusted_hosts` / `allow_remote` 且 `read_only: true` 的场景）。修改 `web_ui.password`（或 `WEB_UI_PASSWORD`）并重启服务后，此前签发的所有登录会话会自动失效。推荐使用内置工具生成 `scrypt` 哈希填入 `web_ui.password`，或通过 systemd `Environment=WEB_UI_PASSWORD=...` 覆盖：
    ```bash
    runuser -u cdt-switcher -- .venv/bin/python -m cdt_switcher.web hash-password
    ```
  - **本地访问（SSH 本地端口转发）**：保持默认回环监听 `127.0.0.1:8788`，无需开放公网端口：
    ```bash
    ssh -N -L 8788:127.0.0.1:8788 <user>@<控制机地址>
    ```
    建立隧道后在本地浏览器打开 `http://127.0.0.1:8788/`（或 `http://localhost:8788/`）。
  - **公网访问（本机 Caddy HTTPS 反代）**：将 `web_ui` 保持绑定 `127.0.0.1:8788`，配置 `trust_proxy: true` 与 `trusted_hosts` 白名单：
    ```yaml
    web_ui:
      enabled: true
      listen: "127.0.0.1:8788"
      password: "scrypt$<生成的哈希>"
      trust_proxy: true
      trusted_hosts: ["cdt.example.com"]
      session_ttl_hours: 168
      read_only: false
    ```
    在同一台控制机配置 `/etc/caddy/Caddyfile`（Caddy 自动签发并续期 HTTPS 证书）：
    ```caddyfile
    cdt.example.com {
        reverse_proxy 127.0.0.1:8788
    }
    ```
  - **安全边界**：仅当 `trust_proxy: true` 且 TCP 来源为本机回环（`127.0.0.1` / `::1`）时才信任 `X-Forwarded-Proto` 和 `X-Forwarded-For`（且启用 `trust_proxy: true` 时强制要求配置非空密码）；HTTPS 反代下自动为会话 Cookie 添加 `Secure` 标记，修改 `web_ui.password` 重启后所有旧会话自动失效。内置 `Host` 白名单校验、写接口 CSRF 校验、按客户端 IP 的失败锁定（5 次锁定 10 分钟）与并发/全局限流、严格 CSP 及敏感凭据脱敏。切勿在未配置 HTTPS 反代与强密码的情况下开启 `allow_remote: true` 直接暴露公网。
- **OOS 恢复**：按 [OOS 指南](oos-setup.md)在云端独立配置，不需要在控制器中启用开关。
- **EventBridge Webhook**：实验性事件入口，默认关闭。启用时由部署者提供来源认证和受限的网络入口；Telegram 长轮询不需要此入口。请求体须为 JSON 对象；`detail`（如提供）须为对象，`instance_id`（顶层或 `detail` 中，如提供）须为非空字符串。无效输入返回 400，超过 64 KiB 返回 413；有效但不匹配受管实例的事件返回 200 并忽略，意图队列无法接收时返回 503。

## 4. 启动前验证

### 4.1 本地配置与离线测试

```bash
cd /opt/cdt-switcher
runuser -u cdt-switcher -- .venv/bin/python -c \
  'import cdt_switcher as m; m.load_config("config.yaml"); print("配置校验通过")'

runuser -u cdt-switcher -- .venv/bin/python tests/mock_e2e.py
runuser -u cdt-switcher -- .venv/bin/python -m unittest discover -s tests -p 'test_*.py' -v
```

离线测试使用模拟云服务，验证程序流程；配置校验检查结构和字段，不验证云端授权。故障测试中的告警日志可能是预期输出，以测试最终结果和退出码为准。

### 4.2 云端只读验证

以下命令仅查询实例、CDT 用量，并检查运行中实例的 TCP 端口：

```bash
runuser -u cdt-switcher -- .venv/bin/python - <<'PY'
import socket
import cdt_switcher as m

cfg = m.load_config('config.yaml')
for name, account in cfg.accounts.items():
    client = m.AliyunAccountClient(account)
    obs = client.get_instance_obs()
    print(name, '状态=', obs.obs, '停机模式=', obs.stopped_mode,
          '公网地址匹配=', obs.eip_bound, '当班标签=', obs.duty_on)
    print(name, '本月非内地流量=', client.get_traffic_gb(), 'GB')
    if obs.obs == m.OBS_RUNNING:
        with socket.create_connection((account.eip, account.service_port), timeout=5):
            print(name, 'TCP 端口可达')
PY
```

预期获得有效实例状态和 CDT 数据；运行节点的公网地址应匹配，端口应可达。账户权限、网络或实例配置不匹配时，修正对应配置后再启动。

启用账单功能时，另执行：

```bash
runuser -u cdt-switcher -- .venv/bin/python -m cdt_switcher.billing --config config.yaml
```

这些只读检查不验证启停和标签写权限。写权限及完整切换流程需在服务启动后的维护窗口验证。

## 5. 安装并启动 systemd 服务

从此步骤开始，程序会根据当前状态调用真实实例的启停和标签接口。建议首次启动时保留一台业务正常的运行实例，其余实例处于节省停机状态。

安装仓库提供的 unit：

```bash
install -m 644 /opt/cdt-switcher/cdt-switcher.service \
  /etc/systemd/system/cdt-switcher.service
```

可通过 `systemctl edit cdt-switcher` 设置服务退出等待和启动限速：

```ini
[Unit]
StartLimitIntervalSec=300
StartLimitBurst=10

[Service]
RestartSec=15
TimeoutStopSec=120
```

`TimeoutStopSec` 给进行中的请求及任务留出退出时间；服务连续启动失败时，systemd 按上述规则限制重启频率。沿用已有服务管理策略时，可按实际要求调整这些值。

```bash
systemd-analyze verify /etc/systemd/system/cdt-switcher.service
systemctl daemon-reload
systemctl enable --now cdt-switcher
systemctl status cdt-switcher --no-pager
journalctl -u cdt-switcher -n 80 --no-pager
```

服务应显示 `active (running)`。通过 Web 管理台或 Telegram `/check`、`/traffic` 核对当班节点、实例状态及流量，并使用业务客户端确认认证和实际访问正常。

需要验证切换时，在维护窗口通过 Web 管理台或 Telegram `/switch 账号键` 触发切换，观察启动、探测、停机和收尾结果，再到 ECS 控制台确认原节点已进入节省停机。启用账单时可在 Web 管理台查看账单明细或执行 `/bill` 和 `/bill 账号键`。

## 6. 运行管理

| 操作 | 命令 |
| --- | --- |
| 查看服务状态 | `systemctl status cdt-switcher --no-pager` |
| 查看最近日志 | `journalctl -u cdt-switcher -n 100 --no-pager` |
| 持续查看日志 | `journalctl -u cdt-switcher -f` |
| 查看实际服务配置 | `systemctl cat cdt-switcher` |
| 查看进程和重启次数 | `systemctl show cdt-switcher -p MainPID -p NRestarts` |
| 停止控制器 | `systemctl stop cdt-switcher` |
| 修改应用配置后重启 | `systemctl restart cdt-switcher` |
| 修改 unit 后加载 | `systemctl daemon-reload`，然后重启服务。 |
| 启动限速解除 | 排除启动错误后执行 `systemctl reset-failed cdt-switcher`，再启动服务。 |

停止控制器会结束管理进程，实例保持其云端状态。`/breaker confirm` 则请求停止受管实例，控制器继续运行。

日志由 systemd journal 管理（启用 Web 管理台时，内存环形缓冲额外保留最近 1000 条已脱敏日志供界面实时查看，重启清空）。数据库中的流量和事件默认保留 180 天，运行时长按月份清理；启用 Telegram 时待发送通知持久化在本地 SQLite 发件箱中，服务重启后继续重试（极端情况下可能重复投递）；账单查询缓存保存在内存（启用阈值时预算记录写入 SQLite；开启 Web 管理台时展示快照与登录会话哈希也写入 SQLite）。保留参数见配置示例。磁盘占用可使用 `journalctl --disk-usage` 和 `du -sh /opt/cdt-switcher` 检查；全机日志保留策略由系统管理员统一设置。

### 主机重启验证

检查 `systemctl is-enabled cdt-switcher` 返回 `enabled`。在允许重启控制机的维护窗口重启，重新登录后确认：

```bash
systemctl status cdt-switcher --no-pager
journalctl -u cdt-switcher -b -n 80 --no-pager
```

再次使用 `/check` 和业务客户端验证。开机自启注册、进程运行及业务可用性是三个独立检查项。

## 7. 更新代码与配置

等待正在执行的切换完成，再更新控制器。若本次更新包含 `frontend/**` 改动，请先等待 `main` 分支上的 GitHub Actions **Build Web UI** 工作流执行成功并回写最新的 `cdt_switcher/web/management.html` 后，再在控制机上拉取部署。以下命令逐条执行，失败时停止后续步骤：

```bash
systemctl stop cdt-switcher
cd /opt/cdt-switcher
runuser -u cdt-switcher -- git status --short
runuser -u cdt-switcher -- git pull --ff-only

runuser -u cdt-switcher -- /usr/local/bin/uv pip install \
  --python .venv/bin/python --no-cache -r requirements.txt
runuser -u cdt-switcher -- /usr/local/bin/uv pip check --python .venv/bin/python

nano config.yaml
runuser -u cdt-switcher -- .venv/bin/python -c \
  'import cdt_switcher as m; m.load_config("config.yaml"); print("配置校验通过")'

install -m 644 /opt/cdt-switcher/cdt-switcher.service \
  /etc/systemd/system/cdt-switcher.service
systemctl daemon-reload
systemctl cat cdt-switcher

systemctl start cdt-switcher
systemctl status cdt-switcher --no-pager
journalctl -u cdt-switcher -n 50 --no-pager
```

更新前可按下一节备份。若源码存在本地修改，先检查差异；`--ff-only` 不会强行覆盖本地分支。依赖文件未变化时可跳过依赖安装。`config.yaml` 和运行状态不由 Git 跟踪，需按更新说明手动合并新增配置字段；如旧配置仍包含已移除的 `status_page` 配置节，控制器启动时会记录迁移告警并忽略该节，建议尽快迁移至 `web_ui` 配置节。

从早期 `cdt_switcher.py` 启动方式升级时，**必须在 `systemctl start` 之前**重新安装 `cdt-switcher.service` 并执行 `systemctl daemon-reload`（否则旧 unit 仍会调用已移除的 `cdt_switcher.py`）；同时通过 `systemctl cat cdt-switcher` 检查本地 drop-in（如 `/etc/systemd/system/cdt-switcher.service.d/*.conf`）是否覆盖了 `ExecStart`，如有则将其更新为 `/opt/cdt-switcher/.venv/bin/python -m cdt_switcher /opt/cdt-switcher/config.yaml`。常规更新若确认 unit 文件未变更，可跳过重装 unit；仅修改 `config.yaml` 时，编辑后直接重启服务即可。

## 8. 备份与迁移

本地数据包括 `config.yaml`、`state.json`、`rotator.db` 及可能存在的 SQLite WAL/SHM 文件。配置包含密钥，备份应存放在仅管理员可读的位置。

等待切换完成并停止控制器后，执行：

```bash
systemctl stop cdt-switcher
install -d -m 700 /root/cdt-backups
CDT_BACKUP="/root/cdt-backups/cdt-$(date +%Y%m%d-%H%M%S).tar.gz"
cd /opt/cdt-switcher
(
  umask 077
  tar --exclude='./.venv' --exclude='./.git' --exclude='./*.lock' --exclude='./__pycache__' \
    -czf "$CDT_BACKUP" .
)
ls -lh "$CDT_BACKUP"
```

普通备份完成后重新启动服务；迁移时保持旧控制器停止。新控制机先安装代码和环境，再将备份解压到暂存目录，核对并复制配置及状态文件。虚拟环境在目标机重建。

恢复文件后设置属主和权限：

```bash
chown -R cdt-switcher:cdt-switcher /opt/cdt-switcher
chmod 600 /opt/cdt-switcher/config.yaml
```

核对账号键、状态路径及服务配置，再启动新控制器。SQLite 保存本地时长历史，`state.json` 保存切换进度和保护意图；使用更早的备份会回退这些本地记录。运行锁由本机内核管理，迁移不复制锁文件；运行期间保留锁文件路径不变。

## 9. 故障排查

| 现象 | 检查方向 |
| --- | --- |
| ECS/CDT 权限错误 | RAM 用户、动作名称、实例 ARN 和账户范围，见[权限配置](permissions.md)。 |
| 服务启动失败 | `journalctl` 中的配置错误、Python 路径、服务用户及文件权限。 |
| 本地运行锁冲突 | 是否存在另一前台进程或 systemd 服务使用相同配置和状态路径。 |
| Telegram 轮询冲突 | 是否有其他进程使用同一 Bot，或仍配置了 Telegram Webhook。 |
| 实例状态未知 | 阿里云 API 连通性、权限和返回数据。 |
| TCP 探测失败 | 公网地址、安全组、实例防火墙、业务监听及控制机到入口的连接。 |
| 控制器反复停止人工启动的实例 | 检查是否处于全局保护状态；恢复服务使用 `/resume`。 |
| 账单失败或旧数据 | 参见[账单故障排查](billing.md#7-常见问题)。 |
| Web 管理台返回 403 / 无法登录 | 检查 `trusted_hosts` 是否包含当前域名、反代是否位于本机回环且开启 `trust_proxy: true`，以及密码配置或连续失败锁定状态。 |

在提交日志用于排查前，移除密钥、Bot Token 和不需公开的资源标识。

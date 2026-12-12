# CDT-switcher Web UI 设计与前端开发规范

本文档固化 CDT-switcher Web 控制台（`frontend/src/console/`）的视觉语言、排版线条层级与可复用原语控件。后续拓展新页面、新增统计/汇报模块或重构视图时，必须遵循本规范，以保持全站克制、精密、一致的工程控制台质感。

---

## 1. 核心原则：非必要不卡片 + 字体与线条定层级

CDT-switcher Web UI 采用 **Cardless Swiss Telemetry（无卡片仪器画布）** 风格：

- **默认零卡片**：页面内容直接落在主画布（`--background`）上，通过 **字号跳变 + 灰度对比 + 1px 极细线条 + 留白节奏** 建立视觉层级，禁止用圆角灰盒把普通列表、表格、指标组、配置项包起来。
- **严禁卡片套卡片**：在已经抬升的抽屉（`NodeSheet`）或弹窗（`AlertDialog`）内部，禁止再绘制带边框/底色的子卡片（例如账单明细、轮换路径必须用细线平铺）。

### 允许保留边界/底色的 4 类白名单（仅限“必要”）

| 类别 | 允许的形式 | 对应场景 |
| :--- | :--- | :--- |
| **悬浮交互层** | `1px` 边框 + `--popover` / `--card` 底色 + 投影 | `HoverCard`（Portal）、下拉菜单（`ChoiceMenu`）、确认弹窗（`AlertDialog`）、右侧抽屉（`NodeSheet`） |
| **异常/交接提示带** | 左侧语义色条或极淡语义底色（`--error-bg` / `--warn-bg`） | `Notice`、故障告警 `Incident`、交接进行中提示（平时零底色，出故障时才跳出） |
| **独立图纸视口** | `<ViewportFrame>`（极淡 `1px solid var(--rule-section)`，圆角 `8px`） | 状态机点阵拓扑图（`SchedulerStatus`）等需要明确图纸边界的空间画布 |
| **交互控件本身** | 按钮、输入框、分段控制器（`Segmented`） | 表单输入与动作触发器 |

---

## 2. 字号与灰度层级（5 档字号 + 3 档墨色）

去掉卡片后，字号与字重承担主要视觉分组职责：

| 层级 | 字号 / 字重 | 墨色变量 | 典型用途 |
| :--- | :--- | :--- | :--- |
| **L0 · 主读数** | `32–38px` · `680–690` · `-0.04em` · 等宽 | `--foreground` | 总览全池主数字（`525.6`）、用量页累计主数字（`118.4`） |
| **L1 · 页面标题** | `24–27px` · `680` · `-0.035em` | `--foreground` | `PageHeader` 一级标题（`总览` / `节点` / `用量` / `活动` / `系统`） |
| **L2 · 章节标题 / 焦点对象** | 主章节 `16px` (`660`)；焦点实体 `22px` (`680`)；子分组 `13.5px` (`620`) | 主章节 `--foreground`；子分组 `--ink-soft` | `香港 01`（`22px`）；`运行环境` / `近期调度` / `月度统计`（`16px`）；`调度策略与运行阈值`（`13.5px`） |
| **L3 · 正文与数据值** | `13–15px` · `560–650` | `--foreground` / `--ink-soft` | 表格数据、指标值、配置值、事件摘要 |
| **L4 · 眉题 / 列名 / 注脚** | `11.5–12px` · `540` | `--muted-foreground` | 字段标签、表头列名、采样时间戳、图例说明 |

> **等宽数字纪律**：所有流量（GB）、时长（h）、账单（USD）、比例（%）、IP/端口、时间戳必须应用 `.mono-meta`（`font-family: var(--font-mono); font-variant-numeric: tabular-nums;`），确保纵向小数点与位数稳定对齐。

---

## 3. 线条语法（仅 3 种线条）

全站禁用厚重边框，仅使用以下 3 种线条 Token（定义于 `frontend/src/console.css`）：

1. **章节主线 `--rule-section`**（约 `12%` 不透明度）：用于 `PageHeader` 下沿、页面一级章节之间（`<SectionRule />` 或 `<Section borderedTop>`）、表头底线与表格合计行上沿（`1.5px`）。
2. **行内细线 `--rule-row`**（约 `6.5%` 不透明度）：用于表格行间、时间线事件行间、配置键值对行间，以及子分组标题底线。
3. **列间短竖线 `--rule-row`**：仅用于 `<MetricStrip>` 横向指标项之间，两端不加外框。

> **防双线原则**：相邻两个区块之间只允许存在 **1 条** 水平分割线。不要在紧挨 `<SectionRule />` 的上下再重复绘制 `border-top` / `border-bottom`。

### 全站表格排版规范（`<Table>`）
无卡片表格统一遵循 **线宽全通、字距内收（Edge Inset）**：
1. **对称边缘收口**：表头底线、行细线、合计线与 hover 行背景与页面主内容区 **100% 同宽**；**首列固定 `padding-left: 12px`、末列固定 `padding-right: 12px`**（`<= 640px` 收紧至 `8px`），严禁将首末列清零为 `0`，避免右对齐数字顶死行尾产生“被裁切/可横滑”的错觉，同时让行 hover 高亮左右保留呼吸余白。
2. **汇总分隔节奏**：常规列水平内边距 `12–14px`；带纵向分隔线的汇总列（如月度表「近 N 个月累计」），分隔线两侧保持对称呼吸（`20–24px`），最右侧保持 `12px` 收口。
3. **对齐纪律**：实体/文本/状态列统一**左对齐**；纯数值/配额/时长/账单/优先级/时间戳统一**右对齐 + `.mono-meta` 等宽数字**；行末操作按钮列右对齐并遵守 `12px` 右收口。

---

## 4. 色彩与动作按钮语法

### 语义色纪律
主色调严格保持 **黑白灰单色系**。有彩色仅用于真实运行状态，严禁作为装饰背景：
- `--success`（绿）：当班运行中、TCP 端口可达、已完成路径、实时同步指示
- `--warn`（琥珀）：85% 流量预警、节点冷却中、回收预警、环境变量 `ENV` 覆盖标记
- `--destructive`（红）：已达/超出保护阈值、TCP 不可达、常规停机计费风险、破坏性熔断动作

### 3 级动作按钮（严格分层）
- **L1 主动作 `.action-primary`**：全页最多 1 个（如 `触发轮换` / `恢复服务` / `确认轮换`），反色高对比实心按钮。
- **L2 次动作 `.action-secondary` / 行内 `.action-row-inline`**：常规辅助操作（`采集 CDT`、`重载配置`、`退出当前设备`、`切换`、`取消`），低对比细边框。
- **L3 危险熔断 `.action-danger-fuse` / 确认态 `.danger-solid`**：
  - 入口按钮用低饱和暗红边/字（`保护停机`、`注销所有设备`）。
  - 破坏性二次确认弹窗内，确认按钮在未输入 `CONFIRM` 锁定时必须保留**弱红禁用态**（清晰传达“危险但已锁定”），绝不可退化成纯灰。

---

## 5. 可复用组件库速查

开发新页面或拓展功能（例如在「系统」页新增周期汇总报告、节点健康摘要等）时，直接从以下两层已对齐主题风格的可复用组件中组合，禁止重新手写圆角卡片外框：

### 5.1 无卡片排版与遥测原语（`frontend/src/console/primitives.tsx`）

| 场景需求 | 选用原语 | 关键 Props 与示例 |
| :--- | :--- | :--- |
| 页面章节 / 子分组 | `<Section>` | `title="月度汇总"` `level="major" \| "sub"` `borderedTop` `headerRule="none" \| "row" \| "section"` `action={...}` |
| 章节间水平主线 | `<SectionRule />` | 直接置于两个顶层区块之间 |
| 横向一字指标带（2–4 列或自适应） | `<MetricStrip>` | `items={[{ label, value, suffix, meta, tone }]}` `columns={3 \| 4 \| 'auto'}` `density="default" \| "compact"` |
| 单列/双列细线键值表 | `<KeyValueGrid>` | `items={[{ key, label, value, badge }]}` `columns={1 \| 2}` `compact`（用于配置项、账单明细、摘要属性） |
| 无框时间线 / 调度动态流 | `<ActivityFeed>` | `items={[{ key, kind, timestamp, message }]}` |
| 空间图纸/拓扑画布视口 | `<ViewportFrame>` | 仅用于状态机等需要 `1px` 图纸框的画布，**禁止当作内容卡片** |
| 全池/多段配额仪表条 | `PoolQuotaBar` | 参考 `pool-quota-bar.tsx`：无缝切缝（`4px`）+ `85%` 虚线 + AlDente `±5px` 保护针 + hover 仅抬升 `.pool-seg-surface` + `createPortal` 磁吸 `HoverCard` |

### 5.2 控制台通用复合控件（`frontend/src/console/shared.tsx` & `choice-menu.tsx`）

- 页面标题与动作栏：`PageHeader`
- 状态与事件标记：`StatusBadge`、`NodeMark`、`EventKind`、`EventTime`、`formatCompactStamp`
- 反馈与空态：`Notice`、`Pending`、`Empty`、`LogEmpty`
- 切换与表格读数：`Segmented`、`ChoiceMenu`、`NodeCdtMeter`

### 5.3 底层基础交互组件（`frontend/src/components/ui/`）

仅保留与当前主题 Token 严格一致且在用的 11 个基础交互控件（已移除与无卡片规范冲突或冗余的 `card.tsx`、`progress.tsx`）：

- **悬浮层**：`alert-dialog.tsx`、`dropdown-menu.tsx`、`sheet.tsx`、`sonner.tsx`（由应用直接传入 `theme`，无 `next-themes` 依赖）
- **表单与控件**：`button.tsx`、`input.tsx`、`label.tsx`、`tabs.tsx`、`badge.tsx`
- **数据展示**：`table.tsx`、`chart.tsx`

---

## 6. 数据口径、动效与自检清单

### 数据口径一致
- 集群配额一律以**单机保护阈值之和**（如 `4 × 190 = 760 GB`）作为保护总量口径；单机有效用量与调度器保持一致，取未过期的当月 CDT 与有效实时流量（Komari，未过期或已触及保护阈值）的较大值；缺失采样与过期 CDT 节点不计入当前已用/余量汇总（过期读数仅保留供追溯），明确标示有效采样覆盖率（`已采样 m/n 节点`）及单机 `待采样` / `采样过期`；单机余量按 `max(0, threshold - used)` 截断，超限节点显示 `0.0 GB` 而非负数。
- 常规轮换（非熔断切换）期间必须保留「保护停机」紧急入口（仅受只读、快照过期与 `CONFIRM` 二次确认约束）；总览「触发轮换」保持自动改选语义（不传固定 `account`，由后端优先迁离当班节点并在目标无库存时自动改选其他备用），节点页/详情抽屉的定向切换继续提交明确目标 `account`。
- 所有时间统一使用 `formatCompactStamp`（`MM-DD HH:mm`）或实时日志 `HH:mm:ss`，避免混用多种日期格式。

### 动效纪律
- 切回标签页、页面从浏览器缓存恢复、电脑唤醒或网络恢复时，保留当前视图和 TCP 探测结果，后台复核会话与快照。手动刷新立即旋转刷新图标，自动请求超过 2 秒才显示旋转反馈。
- 快照有效期使用服务端时间和 `stale_after_sec`。单次网络失败静默重试，连续失败或请求超时（8 秒）在顶栏提示“正在重连”。过期快照标为“快照过期”。两种提示都不占用正文空间，窄屏用刷新按钮右上角的琥珀色圆点表示。业务告警仍在正文展示。
- 切回后允许查看节点和打开确认弹窗。会话和快照复核通过前，禁止提交轮换、恢复和保护停机。若当班或预计接替节点发生变化，用户需要重新发起轮换。
- 仅对 `transform`、`opacity` 等 GPU 合成属性做过渡动画，禁止 `transition: all`。
- 数值滚动组件（`@number-flow/react`）必须配固定单行高度（`height: 1.12em; overflow: hidden;`）与上下边缘淡出遮罩，且关联百分比与主数值同步滚动；所有动画必须尊重 `prefers-reduced-motion`。
- 严禁在已停机（`STOPPED_SC`）节点上渲染活跃流动粒子。

### 提交前视觉自检清单
1. 新增区域是否引入了非白名单的圆角灰卡片或内嵌小卡片？
2. 任意两个区块之间是否出现了冗余双线？
3. H1 (`24–27px`) → 主章节 H2 (`16px`) → 子分组 H3 (`13.5px`) 的字号阶梯是否严格递减？
4. 所有数字、IP、时间是否开启 `.mono-meta` 等宽对齐，且跨页面合计数严丝合缝？
5. 若本地装有 Node 环境，可先运行 `npm --prefix frontend run typecheck` 与 `npm --prefix frontend run build` 做本地自检（可选；无本地 Node 时，PR / 开发分支会由 GitHub Actions `Offline tests` 自动做类型检查与构建验证，合入 `main` 后由 `Build Web UI` 自动重建并回写 `cdt_switcher/web/management.html`）；涉及后端联动改动时运行 `.venv/bin/python -m unittest discover -s tests -p "test_*.py"`。

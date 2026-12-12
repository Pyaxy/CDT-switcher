import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ArrowRight, ChevronDown } from 'lucide-react'
import { AnimatePresence, domAnimation, LazyMotion, m, useReducedMotion } from 'motion/react'
import { Button } from '@/components/ui/button'
import type { AccountStatus, StatusResponse, TransitionInfo } from '@/types/api'
import { formatDateTime, formatNumber, parseIsoMs, STRATEGY_LABELS } from '@/utils/format'
import { formatCompactStamp, PageHeader } from './shared'
import { MetricStrip } from './primitives'
import type { MetricStripItem } from './primitives'
import { nextCandidates, nodeName, probeOf } from './state'
import './scheduler-status.css'

type NodeId =
  | 'steady'
  | 'zero'
  | 'multi'
  | 'qualify'
  | 'start'
  | 'probe'
  | 'stop-previous'
  | 'handoff'
  | 'stop-all'
  | 'verify-protection'
  | 'protected'

type LaneId = 'running' | 'handover' | 'protection'
type NodeVisualState = 'active' | 'done' | 'origin' | 'upcoming' | 'idle' | 'dim'
type NodeTone = 'emerald' | 'rose' | 'amber' | 'active' | undefined
type EdgeVisual = 'done' | 'done-danger' | 'active' | 'danger' | 'upcoming' | 'ready' | 'dim'
type HandoverOrigin = 'steady' | 'zero' | 'protected' | 'multi'
type Point = readonly [number, number]

type StationSpec = {
  id: NodeId
  tag: string
  label: string
  title: string
  desc: string
  publicDesc?: string
  flowHint: string
  publicFlowHint?: string
  row: 1 | 2 | 3
  x: number
  y: number
  labelPos: 'right' | 'bottom'
  step?: string
  lane: LaneId
}

// Frameless Swiss Metro coordinate system (952 x 326, uniform 188px column pitch, 0 crossings, balanced right margin)
const STATIONS: readonly StationSpec[] = [
  {
    id: 'steady', tag: 'S1', label: '当班中', title: '单节点当班',
    desc: '单台 ECS 正常对外承载流量，持续巡检 CDT 配额、实时流量与 TCP 连通性。',
    flowHint: '触线/手动 → T1 轮换 · 紧急 → P1 熔断',
    publicFlowHint: '触线轮换 → T1 检查资格 · 保护 → P1 熔断',
    row: 1, x: 168, y: 68, labelPos: 'right', lane: 'running',
  },
  { id: 'zero', tag: 'S2', label: '无在线', title: '等待可用节点接管', desc: '当前集群无运行中节点，调度器等待有资格的备用节点就绪并自动拉起。', flowHint: '可用备用就绪 → T1 检查资格', row: 1, x: 356, y: 68, labelPos: 'right', lane: 'running' },
  { id: 'multi', tag: 'S3', label: '多机在线', title: '多节点在线', desc: '检测到多台受管实例同时处于运行状态，调度器按资格与调度策略选出保留节点，并停止其余冗余实例。', flowHint: '自动收敛 → T1 检查资格', row: 1, x: 544, y: 68, labelPos: 'right', lane: 'running' },

  {
    id: 'qualify', tag: 'T1', label: '检查资格', title: '正在检查资格',
    desc: '过滤配额、账单、时长上限、回收预警与冷却期，选出最优接替节点。',
    publicDesc: '过滤配额、时长上限与冷却期，选出最优接替节点。',
    flowHint: '资格通过 → T2 启动节点',
    row: 2, x: 168, y: 158, labelPos: 'bottom', step: 'T1', lane: 'handover',
  },
  { id: 'start', tag: 'T2', label: '启动节点', title: '正在启动节点', desc: '调用阿里云 ECS 接口启动目标实例；如遇无库存自动退避重试或改选其他备用。', flowHint: '实例运行 → T3 探测服务', row: 2, x: 356, y: 158, labelPos: 'bottom', step: 'T2', lane: 'handover' },
  { id: 'probe', tag: 'T3', label: '探测服务', title: '正在探测服务', desc: '连续多次探测目标节点服务端口连通，确认新节点可用后才停止旧节点。', flowHint: '连续可达 → T4 确认停机', row: 2, x: 544, y: 158, labelPos: 'bottom', step: 'T3', lane: 'handover' },
  { id: 'stop-previous', tag: 'T4', label: '确认停机', title: '正在确认停机', desc: '向原当班或多余实例发送节省停机指令，并等待云端确认停止计费。', flowHint: '停机确认 → T5 确认交接', row: 2, x: 732, y: 158, labelPos: 'bottom', step: 'T4', lane: 'handover' },
  { id: 'handoff', tag: 'T5', label: '确认交接', title: '正在确认交接', desc: '更新云端 duty 当班标签并回读校验，完成后沿上方回环返回 S1 单机稳态。', flowHint: '标签一致 → S1 当班中', row: 2, x: 920, y: 158, labelPos: 'bottom', step: 'T5', lane: 'handover' },

  { id: 'stop-all', tag: 'P1', label: '停止全部', title: '正在确认各节点停机', desc: '触发全局保护停机，向所有运行中受管实例下发节省停机指令。', flowHint: '全部停机 → P2 确认保护', row: 3, x: 168, y: 268, labelPos: 'bottom', step: 'T4', lane: 'protection' },
  { id: 'verify-protection', tag: 'P2', label: '确认保护', title: '正在确认保护状态', desc: '复核所有受管实例已完全停止计费并将熔断保护状态安全落盘。', flowHint: '复核完成 → P3 保护停机', row: 3, x: 356, y: 268, labelPos: 'bottom', step: 'T5', lane: 'protection' },
  {
    id: 'protected', tag: 'P3', label: '保护停机', title: '全局保护停机',
    desc: '集群处于锁存熔断状态，不会自动拉起实例，需确认配额/账单后手动恢复或等待月初重置。',
    publicDesc: '集群处于锁存熔断状态，不会自动拉起实例，等待管理员恢复或月初重置。',
    flowHint: '恢复服务 / 月初重置 → T1 检查资格',
    publicFlowHint: '恢复服务 / 月初重置 → T1 检查资格',
    row: 3, x: 544, y: 268, labelPos: 'bottom', lane: 'protection',
  },
]

const STATION_BY_ID = Object.fromEntries(STATIONS.map(s => [s.id, s])) as Record<NodeId, StationSpec>
const HANDOVER_ORDER: readonly NodeId[] = ['qualify', 'start', 'probe', 'stop-previous', 'handoff']
const PROTECTION_ORDER: readonly NodeId[] = ['stop-all', 'verify-protection', 'protected']

const stateBySnapshot: Record<string, NodeId> = {
  STEADY: 'steady',
  DEGRADED_MULTI: 'multi',
  DEGRADED_ZERO: 'zero',
}

type TrackDef = {
  id: string
  from: NodeId
  to: NodeId
  /** Optional extra stations whose hover should highlight this shared segment */
  linkedNodes?: readonly NodeId[]
  pts: readonly Point[]
  label?: string
  lx?: number
  ly?: number
  labelAnchor?: 'start' | 'middle' | 'end'
  chevrons?: readonly { x: number; y: number; angle: number }[]
  /** Suppress per-segment sheen when rendered as a unified full-route sheen overlay */
  sheenHandledExternally?: boolean
}

// Non-overlapping pure 45-degree Swiss Metro geometry:
// S2 (`zero-spur`) and S3 (`multi-spur`) merge tangentially at (316, 116) into ONE single-drawn `entry-trunk` into T1.
// `protected-qualify` enters T1 at a pure 45° angle (passes x=202 at y=192, cleanly clearing `检查资格` ascender top, 0 overlap with `h-0`).
const TRACKS: readonly TrackDef[] = [
  {
    id: 'handoff-steady', from: 'handoff', to: 'steady',
    pts: [[920, 158], [920, 48], [892, 20], [196, 20], [168, 48], [168, 68]],
    label: '交接完成', lx: 544, ly: 20, labelAnchor: 'middle',
    chevrons: [{ x: 504, y: 20, angle: 180 }],
  },
  {
    id: 'steady-protect', from: 'steady', to: 'stop-all',
    pts: [[168, 68], [142, 68], [116, 94], [116, 242], [142, 268], [168, 268]],
    label: '熔断', lx: 116, ly: 158, labelAnchor: 'middle',
    chevrons: [{ x: 116, y: 188, angle: 90 }],
  },
  {
    id: 'steady-qualify', from: 'steady', to: 'qualify',
    pts: [[168, 68], [168, 158]],
    label: '轮换', lx: 168, ly: 105, labelAnchor: 'middle',
    chevrons: [{ x: 168, y: 132, angle: 90 }],
  },
  {
    id: 'zero-spur', from: 'zero', to: 'qualify',
    pts: [[356, 68], [356, 86], [326, 116], [316, 116]],
    label: '恢复', lx: 330, ly: 96, labelAnchor: 'end',
    sheenHandledExternally: true,
  },
  {
    id: 'multi-spur', from: 'multi', to: 'qualify',
    pts: [[544, 68], [544, 86], [514, 116], [316, 116]],
    label: '收敛', lx: 518, ly: 96, labelAnchor: 'end',
    chevrons: [{ x: 450, y: 116, angle: 180 }],
    sheenHandledExternally: true,
  },
  {
    id: 'entry-trunk', from: 'zero', to: 'qualify',
    linkedNodes: ['zero', 'multi', 'qualify'],
    pts: [[316, 116], [210, 116], [168, 158]],
    chevrons: [{ x: 262, y: 116, angle: 180 }],
    sheenHandledExternally: true,
  },
  {
    id: 'protected-qualify', from: 'protected', to: 'qualify',
    pts: [[544, 268], [544, 248], [524, 228], [238, 228], [168, 158]],
    label: '解除恢复', lx: 450, ly: 228, labelAnchor: 'middle',
    chevrons: [{ x: 408, y: 228, angle: 180 }],
  },
  { id: 'h-0', from: 'qualify', to: 'start', pts: [[168, 158], [356, 158]], chevrons: [{ x: 262, y: 158, angle: 0 }] },
  { id: 'h-1', from: 'start', to: 'probe', pts: [[356, 158], [544, 158]], chevrons: [{ x: 450, y: 158, angle: 0 }] },
  { id: 'h-2', from: 'probe', to: 'stop-previous', pts: [[544, 158], [732, 158]], chevrons: [{ x: 638, y: 158, angle: 0 }] },
  { id: 'h-3', from: 'stop-previous', to: 'handoff', pts: [[732, 158], [920, 158]], chevrons: [{ x: 826, y: 158, angle: 0 }] },
  { id: 'p-0', from: 'stop-all', to: 'verify-protection', pts: [[168, 268], [356, 268]], chevrons: [{ x: 262, y: 268, angle: 0 }] },
  { id: 'p-1', from: 'verify-protection', to: 'protected', pts: [[356, 268], [544, 268]], chevrons: [{ x: 450, y: 268, angle: 0 }] },
]

// Full continuous paths for smooth sheen glide when zero-spur or multi-spur is active
const MERGED_SHEEN_PATHS: Record<'zero' | 'multi', readonly Point[]> = {
  zero: [[356, 68], [356, 86], [326, 116], [210, 116], [168, 158]],
  multi: [[544, 68], [544, 86], [514, 116], [210, 116], [168, 158]],
}

const LANES: readonly { id: LaneId; y: number; name: string; colorVar: string; sequential: boolean }[] = [
  { id: 'running', y: 68, name: '运营', colorVar: 'var(--success)', sequential: false },
  { id: 'handover', y: 158, name: '交接', colorVar: 'var(--foreground)', sequential: true },
  { id: 'protection', y: 268, name: '保护', colorVar: 'var(--destructive)', sequential: true },
]

const SPRING_CARD = { type: 'spring', stiffness: 360, damping: 34, mass: 0.7 } as const
const HOVER_CARD_GAP = 10
const HOVER_CARD_PAD = 16

const VISUAL_STATUS_LABEL: Record<NodeVisualState, string> = {
  active: '当前站点',
  done: '已完成',
  origin: '切换起点',
  upcoming: '后续阶段',
  idle: '可触发',
  dim: '未激活',
}

function roundedMetroPath(points: readonly Point[], radius = 10): string {
  if (points.length < 2) return ''
  let d = `M ${points[0][0].toFixed(1)} ${points[0][1].toFixed(1)}`
  for (let i = 1; i < points.length - 1; i++) {
    const [x0, y0] = points[i - 1]
    const [x1, y1] = points[i]
    const [x2, y2] = points[i + 1]
    const l1 = Math.hypot(x1 - x0, y1 - y0)
    const l2 = Math.hypot(x2 - x1, y2 - y1)
    if (!l1 || !l2) continue
    const maxL1 = i === 1 ? l1 : l1 / 2
    const maxL2 = i === points.length - 2 ? l2 : l2 / 2
    const r = Math.min(radius, maxL1, maxL2)
    const p1x = x1 - ((x1 - x0) / l1) * r
    const p1y = y1 - ((y1 - y0) / l1) * r
    const p2x = x1 + ((x2 - x1) / l2) * r
    const p2y = y1 + ((y2 - y1) / l2) * r
    d += ` L ${p1x.toFixed(1)} ${p1y.toFixed(1)} Q ${x1.toFixed(1)} ${y1.toFixed(1)} ${p2x.toFixed(1)} ${p2y.toFixed(1)}`
  }
  const last = points[points.length - 1]
  d += ` L ${last[0].toFixed(1)} ${last[1].toFixed(1)}`
  return d
}

const TRACK_PATHS = Object.fromEntries(TRACKS.map(t => [t.id, roundedMetroPath(t.pts, 10)])) as Record<string, string>
const MERGED_SHEEN_D = {
  zero: roundedMetroPath(MERGED_SHEEN_PATHS.zero, 10),
  multi: roundedMetroPath(MERGED_SHEEN_PATHS.multi, 10),
}

const EDGE_Z_ORDER: Record<EdgeVisual, number> = {
  dim: 0,
  ready: 1,
  upcoming: 1,
  done: 2,
  'done-danger': 2,
  active: 3,
  danger: 3,
}

function higherEdgeVisual(a: EdgeVisual, b: EdgeVisual): EdgeVisual {
  return EDGE_Z_ORDER[a] >= EDGE_Z_ORDER[b] ? a : b
}

function activeStep(transition: TransitionInfo | null | undefined) {
  if (!transition?.step) return undefined
  const lane = transition.breaker ? 'protection' : 'handover'
  return STATIONS.find(node => node.lane === lane && node.step === transition.step)
}

function currentState(snapshot: StatusResponse | null, stale: boolean): StationSpec | null {
  if (!snapshot || stale || snapshot.state === 'UNKNOWN') return null
  const stage = activeStep(snapshot.transition)
  if (stage) return stage
  if (snapshot.state === 'TRANSITION' || snapshot.transition?.step) return null
  if (snapshot.state === 'BREAKER') return STATION_BY_ID.protected
  const id = stateBySnapshot[snapshot.state]
  return id ? STATION_BY_ID[id] : null
}

function handoverOriginOf(transition: TransitionInfo | null | undefined): HandoverOrigin {
  const origin = transition?.origin_state
  if (origin === 'DEGRADED_ZERO') return 'zero'
  if (origin === 'DEGRADED_MULTI') return 'multi'
  if (origin === 'BREAKER') return 'protected'
  if (origin === 'STEADY') return 'steady'
  const reason = transition?.reason
  if (reason === 'degraded_zero') return 'zero'
  if (reason === 'resume' || reason === 'month_reset') return 'protected'
  if (reason === 'cleanup_multi' || reason === 'quota_multi') return 'multi'
  return 'steady'
}

/** Ring stroke color for origin stations (hollow ring, non-text element) */
function originRingColorOf(id: NodeId, isBreakerOrigin = false): string {
  if (isBreakerOrigin) return 'var(--sm-rail-breaker-done)'
  if (id === 'zero' || id === 'multi') return 'var(--warn)'
  if (id === 'protected') return 'var(--destructive)'
  return 'var(--success)'
}

/** WCAG AA compliant text color for origin/done labels (>= 4.8:1 in both themes) */
function originTextColorOf(id: NodeId, isBreakerOrigin = false): string {
  if (isBreakerOrigin) return 'var(--destructive)'
  if (id === 'zero' || id === 'multi') return 'var(--warn)'
  if (id === 'protected') return 'var(--destructive)'
  return 'var(--success)'
}

function classifyStation(
  station: StationSpec,
  current: StationSpec | null,
  transition?: TransitionInfo | null,
): NodeVisualState {
  if (!current) return 'dim'
  if (station.id === current.id) return 'active'

  if (current.lane === 'handover') {
    const origin = handoverOriginOf(transition)
    const idx = HANDOVER_ORDER.indexOf(current.id)
    const nodeIdx = HANDOVER_ORDER.indexOf(station.id)
    if (nodeIdx >= 0) return nodeIdx < idx ? 'done' : 'upcoming'
    if (station.id === origin) return 'origin'
    return 'dim'
  }

  if (current.lane === 'protection') {
    if (current.id === 'protected' && !transition?.breaker) {
      return station.id === 'qualify' ? 'idle' : 'dim'
    }
    const idx = PROTECTION_ORDER.indexOf(current.id)
    const nodeIdx = PROTECTION_ORDER.indexOf(station.id)
    if (nodeIdx >= 0) return nodeIdx < idx ? 'done' : 'upcoming'
    if (station.id === 'steady') return 'origin'
    return 'dim'
  }

  if (current.id === 'steady') return station.id === 'qualify' || station.id === 'stop-all' ? 'idle' : 'dim'
  if (current.id === 'zero') return station.id === 'qualify' ? 'idle' : 'dim'
  if (current.id === 'multi') return station.id === 'qualify' ? 'idle' : 'dim'
  return 'dim'
}

function computeTrackStates(
  current: StationSpec | null,
  transition?: TransitionInfo | null,
): Record<string, EdgeVisual> {
  const states: Record<string, EdgeVisual> = {}
  const handoverIdx = current?.lane === 'handover' ? HANDOVER_ORDER.indexOf(current.id) : -1
  const handoverOrigin = handoverIdx >= 0 ? handoverOriginOf(transition) : null
  const activeBreaker = Boolean(current?.lane === 'protection' && (transition?.breaker || current.id !== 'protected'))
  const protIdx = activeBreaker && current ? PROTECTION_ORDER.indexOf(current.id) : -1

  for (let i = 0; i < HANDOVER_ORDER.length - 1; i++) {
    states[`h-${i}`] = handoverIdx < 0 ? 'dim'
      : i + 1 < handoverIdx ? 'done'
      : i + 1 === handoverIdx ? 'active'
      : 'upcoming'
  }
  for (let i = 0; i < PROTECTION_ORDER.length - 1; i++) {
    states[`p-${i}`] = protIdx < 0 ? 'dim'
      : i + 1 < protIdx ? 'done-danger'
      : i + 1 === protIdx ? 'danger'
      : 'upcoming'
  }

  states['steady-qualify'] = handoverOrigin === 'steady'
    ? (handoverIdx === 0 ? 'active' : 'done')
    : current?.id === 'steady' ? 'ready' : 'dim'

  const zeroState: EdgeVisual = handoverOrigin === 'zero'
    ? (handoverIdx === 0 ? 'active' : 'done')
    : current?.id === 'zero' ? 'ready' : 'dim'

  const multiState: EdgeVisual = handoverOrigin === 'multi'
    ? (handoverIdx === 0 ? 'active' : 'done')
    : current?.id === 'multi' ? 'ready' : 'dim'

  states['zero-spur'] = zeroState
  states['multi-spur'] = multiState
  states['entry-trunk'] = higherEdgeVisual(zeroState, multiState)

  states['protected-qualify'] = handoverOrigin === 'protected'
    ? (handoverIdx === 0 ? 'active' : 'done')
    : current?.id === 'protected' ? 'ready' : 'dim'

  states['handoff-steady'] = handoverIdx >= 0 ? 'upcoming' : 'dim'

  // Completed emergency breaker entry stays stepped rose (never healthy emerald green)
  states['steady-protect'] = protIdx === 0
    ? 'danger'
    : protIdx > 0 ? 'done-danger'
    : current?.id === 'steady' ? 'ready' : 'dim'

  return states
}

function formatClockElapsed(startedAt: string | null | undefined, now: number): string | null {
  const ms = parseIsoMs(startedAt)
  if (ms == null) return null
  const totalSec = Math.max(0, Math.floor((now - ms) / 1000))
  const m = Math.floor(totalSec / 60)
  const s = totalSec % 60
  return m > 0 ? `${m}m ${String(s).padStart(2, '0')}s` : `${s}s`
}

export function TransitionDetails({ snapshot, now }: { snapshot: StatusResponse; now?: number }) {
  const transition = snapshot.transition
  if (!transition) return null
  const name = (key: string) => nodeName(snapshot.accounts.find(node => node.key === key), key)
  const elapsed = now != null ? formatClockElapsed(transition.started_at, now) : null
  return <div className="state-transition-details">
    <div className="state-transition-row">
      {!transition.breaker && (transition.from || transition.to) &&
        <div className="state-transition-route" aria-label="接替路线">
          {transition.from && <><span>{name(transition.from)}</span><ArrowRight size={14} aria-hidden="true" /></>}
          <span>{transition.to ? name(transition.to) : '等待接替节点'}</span>
        </div>}
      {transition.step === 'T3' && Number(transition.probe_required) > 0 &&
        <span className="mono-meta muted-inline">TCP {transition.probe_ok ?? 0} / {transition.probe_required}</span>}
      {transition.step === 'T2' && Number(transition.nostock_attempts) > 0 &&
        <span className="mono-meta muted-inline">无库存重试 {transition.nostock_attempts} 次</span>}
      {elapsed && <span className="mono-meta muted-inline">已耗时 {elapsed}</span>}
    </div>
    {transition.reason_label && <p className="state-context">{transition.reason_label}</p>}
  </div>
}

export function TransitionSummary({ snapshot, stale, now, onStatus, onUsage }: {
  snapshot: StatusResponse; stale: boolean; now: number; onStatus: () => void; onUsage: () => void
}) {
  const state = currentState(snapshot, stale)
  return <section className="handover" aria-label="当前调度">
    <div className="handover-heading">
      <div className="handover-title-row">
        <span className="state-live-dot" data-tone={snapshot.transition?.breaker ? 'rose' : 'active'} aria-hidden="true" />
        <h2>{state?.title ?? '等待状态确认'}</h2>
      </div>
      {state && <TransitionDetails snapshot={snapshot} now={now} />}
    </div>
    <div className="duty-footer">
      <Button variant="ghost" size="sm" onClick={onStatus}>调度状态 <ArrowRight size={14} /></Button>
      <Button variant="ghost" size="sm" onClick={onUsage}>用量 <ArrowRight size={14} /></Button>
    </div>
  </section>
}

function dutyQuotaReading(node: AccountStatus) {
  const threshold = node.traffic_threshold_gb > 0 ? node.traffic_threshold_gb : 190
  const rawCdt = node.traffic_current_month && node.traffic_gb != null ? node.traffic_gb : null
  const cdtStale = rawCdt != null && Boolean(node.traffic_stale)
  const rt = node.realtime_traffic && node.realtime_traffic.gb != null && (!node.realtime_traffic.stale || node.realtime_traffic.gb >= threshold)
    ? node.realtime_traffic
    : null
  const rtStale = Boolean(rt?.stale)
  return { threshold, rawCdt, cdtStale, rt, rtStale }
}

function activeBadgeOf(
  spec: StationSpec,
  stale: boolean,
  dutyNode: AccountStatus | undefined,
  probeOk: boolean | undefined,
  transition: TransitionInfo | null | undefined,
): string | null {
  if (spec.id === 'steady' && !stale && dutyNode) return probeOk === false ? '不可达' : '运行中'
  if (spec.id === 'probe' && Number(transition?.probe_required) > 0) return `TCP ${transition?.probe_ok ?? 0}/${transition?.probe_required}`
  if (spec.id === 'start' && Number(transition?.nostock_attempts) > 0) return `重试 ${transition?.nostock_attempts}`
  if (spec.id === 'protected') return '已锁存'
  return null
}

function activeAccentOf(spec: StationSpec, probeOk: boolean | undefined): { tone: NodeTone; color: string } {
  if (spec.lane === 'protection') return { tone: 'rose', color: 'var(--destructive)' }
  if (spec.id === 'steady') {
    return probeOk === false
      ? { tone: 'rose', color: 'var(--destructive)' }
      : { tone: 'emerald', color: 'var(--success)' }
  }
  if (spec.id === 'zero' || spec.id === 'multi') return { tone: 'amber', color: 'var(--warn)' }
  return { tone: 'active', color: 'var(--foreground)' }
}

function StationDetailContent({
  spec,
  visual,
  publicMode = false,
  stale,
  dutyNode,
  probeOk,
  transition,
  elapsed,
  accountNameOf,
}: {
  spec: StationSpec
  visual: NodeVisualState
  publicMode?: boolean
  stale: boolean
  dutyNode: AccountStatus | undefined
  probeOk: boolean | undefined
  transition: TransitionInfo | null | undefined
  elapsed: string | null
  accountNameOf: (key: string | null | undefined) => string
}) {
  const isSteadyDuty = spec.id === 'steady' && !stale && Boolean(dutyNode) && (visual === 'active' || visual === 'origin')
  const isActiveTransition = Boolean(!stale && transition && visual === 'active' && (spec.lane === 'handover' || spec.lane === 'protection'))
  const quota = isSteadyDuty && dutyNode ? dutyQuotaReading(dutyNode) : null
  const endpoint = isSteadyDuty && dutyNode?.eip
    ? dutyNode.eip + (!publicMode && dutyNode.service_port ? ':' + dutyNode.service_port : '')
    : null
  const descText = publicMode && spec.publicDesc ? spec.publicDesc : spec.desc
  const flowHintText = publicMode && spec.publicFlowHint ? spec.publicFlowHint : spec.flowHint

  if (isSteadyDuty && dutyNode && quota) {
    return <>
      <div className="sm-hc-duty-box">
        <div className="sm-hc-duty-name">{nodeName(dutyNode)}</div>
        {dutyNode.region && <div className="sm-hc-duty-sub mono-meta">{dutyNode.region}</div>}
      </div>
      <dl className="sm-hc-grid">
        {endpoint && <>
          <dt>接入端点</dt>
          <dd className="mono-meta">{endpoint}</dd>
        </>}
        <dt>服务探测</dt>
        <dd className={probeOk === false ? 'text-danger' : probeOk ? 'sm-hc-ok' : undefined}>
          {probeOk === true ? 'TCP 端口可达' : probeOk === false ? 'TCP 端口不可达' : 'TCP 探测未知'}
        </dd>
        <dt>单机 CDT</dt>
        <dd className={quota.cdtStale ? 'mono-meta text-warn sm-hc-wrap' : 'mono-meta'}>
          {quota.rawCdt != null
            ? `${formatNumber(quota.rawCdt, 1)} / ${formatNumber(quota.threshold, 0)} GB`
            : '本月暂无采样'}
          {quota.cdtStale && <span className="sm-hc-subline">采样已过期</span>}
        </dd>
        {quota.rt != null && <>
          <dt>实时流量</dt>
          <dd className={quota.rtStale ? 'mono-meta text-warn sm-hc-wrap' : 'mono-meta'}>
            {formatNumber(quota.rt.gb, 1)} GB{!publicMode && quota.rt.provider ? ` (${quota.rt.provider})` : ''}
            {quota.rtStale && <span className="sm-hc-subline">采样已过期，仍计入保护</span>}
          </dd>
        </>}
        <dt>运行时长</dt>
        <dd className="mono-meta">{formatNumber(dutyNode.runtime_hours, 1)} / {formatNumber(dutyNode.runtime_limit_hours, 0)} h</dd>
      </dl>
    </>
  }

  if (isActiveTransition && transition) {
    return <>
      <p className="sm-hc-desc">{descText}</p>
      <dl className="sm-hc-grid">
        <dt>执行路径</dt>
        <dd className="sm-hc-route">
          {transition.breaker ? (
            <>
              <span className="sm-hc-route-node">全部受管节点</span>
              <span className="sm-hc-route-arrow" aria-hidden="true">→</span>
              <span className="sm-hc-route-node">节省停机</span>
            </>
          ) : (
            <>
              {transition.from && <>
                <span className="sm-hc-route-node">{accountNameOf(transition.from)}</span>
                <span className="sm-hc-route-arrow" aria-hidden="true">→</span>
              </>}
              <span className="sm-hc-route-node">{accountNameOf(transition.to)}</span>
            </>
          )}
        </dd>
        {elapsed && <>
          <dt>已耗时</dt>
          <dd className="mono-meta">{elapsed}</dd>
        </>}
        {transition.step === 'T3' && Number(transition.probe_required) > 0 && <>
          <dt>探测进度</dt>
          <dd className="mono-meta">TCP {transition.probe_ok ?? 0} / {transition.probe_required}</dd>
        </>}
        {transition.step === 'T2' && Number(transition.nostock_attempts) > 0 && <>
          <dt>无库存重试</dt>
          <dd className="mono-meta">{transition.nostock_attempts} 次</dd>
        </>}
        {(transition.reason_label || transition.reason) && <>
          <dt>触发原因</dt>
          <dd className="sm-hc-wrap">{transition.reason_label || transition.reason}</dd>
        </>}
      </dl>
    </>
  }

  return <>
    <p className="sm-hc-desc">{descText}</p>
    <div className="sm-hc-flow mono-meta">{flowHintText}</div>
  </>
}

function isTrackLinked(track: TrackDef, hoveredId: NodeId | null | undefined): boolean {
  if (!hoveredId) return false
  if (track.linkedNodes) return track.linkedNodes.includes(hoveredId)
  return track.from === hoveredId || track.to === hoveredId
}

function SchedulerMetro({ current, snapshot, publicMode = false, stale, probeOk, now }: {
  current: StationSpec | null; snapshot: StatusResponse | null; publicMode?: boolean; stale: boolean; probeOk?: boolean; now: number
}) {
  const stageRef = useRef<HTMLDivElement>(null)
  const cardRef = useRef<HTMLDivElement>(null)
  const reduced = Boolean(useReducedMotion())
  const [expandedMobile, setExpandedMobile] = useState<NodeId | null>(null)
  const [hovered, setHovered] = useState<{
    id: NodeId
    x: number
    anchorTop: number
    anchorBottom: number
    above: boolean
    cardH: number
    pinned: boolean
  } | null>(null)

  const transition = snapshot?.transition
  const dutyNode = snapshot?.accounts.find(a => a.key === snapshot.duty)
  const trackStates = useMemo(() => computeTrackStates(current, transition), [current, transition])
  const isBreakerActive = Boolean(current?.lane === 'protection' && (transition?.breaker || current.id !== 'protected'))

  const sortedTracks = useMemo(() => {
    return [...TRACKS].sort((a, b) => {
      const sa = trackStates[a.id] ?? 'dim'
      const sb = trackStates[b.id] ?? 'dim'
      const la = isTrackLinked(a, hovered?.id) ? 0.5 : 0
      const lb = isTrackLinked(b, hovered?.id) ? 0.5 : 0
      return (EDGE_Z_ORDER[sa] + la) - (EDGE_Z_ORDER[sb] + lb)
    })
  }, [trackStates, hovered?.id])

  const buildCardPosition = useCallback((id: NodeId, el: Element, pinned: boolean) => {
    const spec = STATION_BY_ID[id]
    const anchor = el.querySelector('.sm-station-anchor') ?? el
    const ringRect = anchor.getBoundingClientRect()
    const svg = el.closest('svg')
    const svgRect = svg?.getBoundingClientRect()
    const scale = svgRect ? svgRect.width / 952 : 1

    // Include visible station label bounds so Row 2 (`labelPos: 'bottom'`) clears its own label
    // and Row 1 (`S1` clears `轮换` edge label; `S2..S3` clear `恢复`/`收敛` comfortably below).
    const anchorTop = ringRect.top
    const bottomOffset = spec.labelPos === 'bottom' ? 42 : spec.id === 'steady' ? 34 : 25
    const anchorBottom = ringRect.bottom + Math.round(bottomOffset * scale)

    const cardW = 308
    // Keep Column 1 (S1/T1/P1) cards aligned clear of the left lane index & `熔断` label
    // while covering T1/P1 labels cleanly with no severed half-glyphs on the left border.
    const rawX = spec.x <= 180
      ? ringRect.left - Math.round(24 * scale)
      : ringRect.left + ringRect.width / 2 - cardW / 2
    const x = Math.max(HOVER_CARD_PAD, Math.min(Math.max(HOVER_CARD_PAD, window.innerWidth - cardW - HOVER_CARD_PAD), rawX))
    const spaceBelow = window.innerHeight - anchorBottom
    const spaceAbove = anchorTop
    const above = spec.row === 3 ? spaceAbove >= spaceBelow : spaceBelow < 240 && spaceAbove > spaceBelow
    return { id, x, anchorTop, anchorBottom, above, cardH: 0, pinned }
  }, [])

  const openCard = useCallback((id: NodeId, el: Element, opts: { requireFinePointer?: boolean; pinned?: boolean } = {}) => {
    if (typeof window === 'undefined') return
    if (opts.requireFinePointer && !window.matchMedia('(hover: hover) and (pointer: fine)').matches) return
    setHovered(prev => {
      // Never let passive hover or re-focus steal or downgrade an already-pinned card
      if (prev?.pinned && (opts.requireFinePointer || prev.id === id)) return prev
      if (prev && prev.id === id) {
        return opts.pinned && !prev.pinned ? { ...prev, pinned: true } : prev
      }
      return buildCardPosition(id, el, Boolean(opts.pinned))
    })
  }, [buildCardPosition])

  const closeHover = useCallback((id: NodeId) => {
    setHovered(prev => prev && prev.id === id && !prev.pinned ? null : prev)
  }, [])

  const togglePin = useCallback((id: NodeId, el: Element) => {
    if (typeof window === 'undefined') return
    setHovered(prev => {
      if (prev && prev.id === id) {
        return prev.pinned ? null : { ...prev, pinned: true }
      }
      return buildCardPosition(id, el, true)
    })
  }, [buildCardPosition])

  const toggleKeyboardCard = useCallback((id: NodeId, el: Element) => {
    if (typeof window === 'undefined') return
    const next = buildCardPosition(id, el, true)
    setHovered(prev => (prev && prev.id === id) ? null : next)
  }, [buildCardPosition])

  const repositionCard = useCallback((el: HTMLDivElement) => {
    const cardH = Math.ceil(el.getBoundingClientRect().height)
    if (!cardH) return
    setHovered(prev => {
      if (!prev) return prev
      const fitsBelow = prev.anchorBottom + HOVER_CARD_GAP + cardH + HOVER_CARD_PAD <= window.innerHeight
      const fitsAbove = prev.anchorTop - HOVER_CARD_GAP - cardH - HOVER_CARD_PAD >= 0
      const preferAbove = STATION_BY_ID[prev.id].row === 3
      let nextAbove: boolean
      if (preferAbove) {
        nextAbove = fitsAbove || !fitsBelow
      } else if (fitsBelow) {
        nextAbove = false
      } else if (fitsAbove) {
        nextAbove = true
      } else {
        nextAbove = prev.anchorTop > window.innerHeight - prev.anchorBottom
      }
      if (nextAbove === prev.above && cardH === prev.cardH) return prev
      return { ...prev, above: nextAbove, cardH }
    })
  }, [])

  useLayoutEffect(() => {
    const el = cardRef.current
    if (!hovered?.id || !el) return
    repositionCard(el)
    if (typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(() => repositionCard(el))
    ro.observe(el)
    return () => ro.disconnect()
  }, [hovered?.id, hovered?.anchorTop, hovered?.anchorBottom, repositionCard])

  const hasHover = Boolean(hovered)
  useEffect(() => {
    if (!hasHover) return
    const dismiss = () => setHovered(null)
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') dismiss() }
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Element | null
      if (target && (target.closest('.sm-station') || target.closest('.sm-hover-card'))) return
      dismiss()
    }
    window.addEventListener('scroll', dismiss, true)
    window.addEventListener('resize', dismiss)
    window.addEventListener('keydown', onKey)
    window.addEventListener('pointerdown', onPointerDown)
    return () => {
      window.removeEventListener('scroll', dismiss, true)
      window.removeEventListener('resize', dismiss)
      window.removeEventListener('keydown', onKey)
      window.removeEventListener('pointerdown', onPointerDown)
    }
  }, [hasHover])

  const activeLane: LaneId | null = current?.lane ?? null
  const activeAccent = current ? activeAccentOf(current, probeOk) : { tone: undefined, color: 'var(--foreground)' }
  const originStationId: NodeId | null = current?.lane === 'handover'
    ? handoverOriginOf(transition)
    : isBreakerActive ? 'steady' : null
  const originLegendColor = originStationId ? originRingColorOf(originStationId, isBreakerActive) : 'var(--success)'
  const showOriginLegend = Boolean(originStationId)
  const showDoneLegend = Boolean(
    current && (
      (current.lane === 'handover' && HANDOVER_ORDER.indexOf(current.id) > 0) ||
      (isBreakerActive && PROTECTION_ORDER.indexOf(current.id) > 0)
    ),
  )

  // Continuous sheen path when S2 (`zero-spur`) or S3 (`multi-spur`) is actively entering T1
  const mergedActiveSheen = !reduced
    ? (trackStates['zero-spur'] === 'active'
      ? MERGED_SHEEN_D.zero
      : trackStates['multi-spur'] === 'active'
        ? MERGED_SHEEN_D.multi
        : null)
    : null

  const hoveredSpec = hovered ? STATION_BY_ID[hovered.id] : null
  const hoveredVisual = hoveredSpec ? classifyStation(hoveredSpec, current, transition) : null
  const accountNameOf = (key: string | null | undefined) => key ? nodeName(snapshot?.accounts.find(a => a.key === key), key) : '待定'
  const elapsed = transition && !stale ? formatClockElapsed(transition.started_at, now) : null

  return <LazyMotion features={domAnimation}>
    <div
      ref={stageRef}
      className="sm-metro-stage"
      onMouseLeave={() => setHovered(prev => prev?.pinned ? prev : null)}
    >
      <div className="sm-metro-wrap">
        <svg
          className="sm-metro-svg"
          viewBox="0 0 952 326"
          role="group"
          aria-label="调度状态地铁线路图"
        >
          {/* Left Swiss transit line index */}
          {LANES.map(lane => {
            const isAct = activeLane === lane.id
            return <g key={lane.id} aria-hidden="true">
              <rect
                className="sm-lane-bar"
                x={0}
                y={lane.y - 1.5}
                width={16}
                height={3}
                rx={1.5}
                fill={lane.colorVar}
                opacity={isAct ? 1 : 0.78}
              />
              <text
                className="sm-lane-name"
                x={24}
                y={lane.y + 4}
                data-active={isAct ? 'true' : undefined}
              >
                {lane.name}
              </text>
            </g>
          })}

          {/* Metro rails & directional sheens (single-drawn non-overlapping segments layered by priority) */}
          {sortedTracks.map(track => {
            const state = trackStates[track.id] ?? 'dim'
            const linked = isTrackLinked(track, hovered?.id)
            const path = TRACK_PATHS[track.id]
            const flow = !track.sheenHandledExternally && (state === 'active' || state === 'danger')
            return <g key={track.id}>
              <path
                className="sm-rail"
                d={path}
                data-state={state}
                data-linked={linked ? 'true' : undefined}
              />
              {flow && !reduced && (
                <path
                  className="sm-rail-sheen"
                  d={path}
                  pathLength={100}
                  data-state={state}
                  aria-hidden="true"
                />
              )}
            </g>
          })}

          {/* Unified smooth sheen along merged S2/S3 -> T1 entry route when active (rendered beneath chevrons) */}
          {mergedActiveSheen && (
            <path
              className="sm-rail-sheen"
              d={mergedActiveSheen}
              pathLength={100}
              data-state="active"
              aria-hidden="true"
            />
          )}

          {/* Directional chevrons layered cleanly above all rails and sheens */}
          {sortedTracks.map(track => {
            if (!track.chevrons?.length) return null
            const state = trackStates[track.id] ?? 'dim'
            const linked = isTrackLinked(track, hovered?.id)
            return <g key={`chev-${track.id}`} aria-hidden="true">
              {track.chevrons.map((chev, idx) => (
                <path
                  key={idx}
                  className="sm-rail-chevron"
                  d="M -3.8 -3.2 L 2.2 0 L -3.8 3.2"
                  transform={`translate(${chev.x}, ${chev.y}) rotate(${chev.angle})`}
                  data-state={state}
                  data-linked={linked ? 'true' : undefined}
                />
              ))}
            </g>
          })}

          {/* Frameless track labels (clear of bends & stations) */}
          {TRACKS.map(track => {
            if (!track.label || track.lx == null || track.ly == null) return null
            const state = trackStates[track.id] ?? 'dim'
            const linked = isTrackLinked(track, hovered?.id)
            return <text
              key={`lbl-${track.id}`}
              className="sm-edge-label"
              x={track.lx}
              y={track.ly + 3.5}
              textAnchor={track.labelAnchor ?? 'middle'}
              data-state={state}
              data-linked={linked ? 'true' : undefined}
              aria-hidden="true"
            >
              {track.label}
            </text>
          })}

          {/* Metro stations */}
          {STATIONS.map(spec => {
            const visual = classifyStation(spec, current, transition)
            const isAct = visual === 'active'
            const accent = activeAccentOf(spec, probeOk)
            const badge = isAct ? activeBadgeOf(spec, stale, dutyNode, probeOk, transition) : null
            const shouldSonar = isAct && spec.id !== 'protected'
            const isHovered = hovered?.id === spec.id
            const doneRingColor = spec.lane === 'protection' ? 'var(--sm-rail-breaker-done)' : 'var(--success)'
            const doneTextColor = spec.lane === 'protection' ? 'var(--destructive)' : 'var(--success)'
            const originRingColor = originRingColorOf(spec.id, isBreakerActive)
            const originTextColor = originTextColorOf(spec.id, isBreakerActive)

            return <g
              key={spec.id}
              className="sm-station"
              data-visual={visual}
              data-lane={spec.lane}
              data-tone={isAct ? accent.tone : undefined}
              data-hovered={isHovered ? 'true' : undefined}
              role="button"
              tabIndex={0}
              aria-expanded={isHovered}
              aria-describedby={isHovered ? 'sm-station-hover-card' : undefined}
              aria-label={`${spec.tag} ${spec.label}，${VISUAL_STATUS_LABEL[visual]}${badge ? `，${badge}` : ''}`}
              aria-current={isAct ? 'step' : undefined}
              onMouseEnter={event => openCard(spec.id, event.currentTarget, { requireFinePointer: true })}
              onMouseLeave={() => closeHover(spec.id)}
              onClick={event => togglePin(spec.id, event.currentTarget)}
              onFocus={event => {
                if (event.currentTarget.matches(':focus-visible')) {
                  openCard(spec.id, event.currentTarget)
                }
              }}
              onBlur={() => closeHover(spec.id)}
              onKeyDown={event => {
                if (event.key === 'Escape') {
                  setHovered(null)
                } else if (event.key === 'Enter' || event.key === ' ') {
                  event.preventDefault()
                  toggleKeyboardCard(spec.id, event.currentTarget)
                }
              }}
            >
              <circle cx={spec.x} cy={spec.y} r={24} fill="transparent" />
              <circle className="sm-station-anchor" cx={spec.x} cy={spec.y} r={10} fill="transparent" pointerEvents="none" />
              <circle className="sm-station-focus" cx={spec.x} cy={spec.y} r={13.5} aria-hidden="true" />

              {isAct ? (
                <>
                  {shouldSonar && (
                    <circle
                      className="sm-station-sonar"
                      cx={spec.x}
                      cy={spec.y}
                      r={8}
                      stroke={accent.color}
                      vectorEffect="non-scaling-stroke"
                      aria-hidden="true"
                    />
                  )}
                  <circle
                    className="sm-station-ring"
                    cx={spec.x}
                    cy={spec.y}
                    r={9.5}
                    stroke={accent.color}
                    strokeWidth={2}
                  />
                  <circle cx={spec.x} cy={spec.y} r={4.5} fill={accent.color} />
                </>
              ) : visual === 'done' ? (
                <>
                  <circle className="sm-station-done" cx={spec.x} cy={spec.y} r={7.5} fill={doneRingColor} />
                  <path
                    d={`M ${spec.x - 3} ${spec.y} L ${spec.x - 0.8} ${spec.y + 2.3} L ${spec.x + 3.3} ${spec.y - 2.3}`}
                    fill="none"
                    stroke="var(--background)"
                    strokeWidth={1.8}
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                  />
                </>
              ) : visual === 'origin' ? (
                <circle
                  className="sm-station-ring"
                  cx={spec.x}
                  cy={spec.y}
                  r={8}
                  stroke={originRingColor}
                  strokeWidth={2}
                />
              ) : (
                <circle
                  className="sm-station-ring"
                  cx={spec.x}
                  cy={spec.y}
                  r={6}
                  stroke={visual === 'idle' || visual === 'upcoming' ? 'var(--sm-st-ready-stroke)' : 'var(--sm-st-dim-stroke)'}
                  strokeWidth={1.6}
                />
              )}

              {spec.labelPos === 'right' ? (
                <>
                  <text
                    className="sm-station-tag"
                    x={spec.x + 19}
                    y={spec.y - 2}
                    style={visual === 'origin' ? { fill: originTextColor } : undefined}
                  >
                    {spec.tag}
                    {badge && <tspan className="sm-station-badge" fill={accent.color}> · {badge}</tspan>}
                  </text>
                  <text className="sm-station-name" x={spec.x + 19} y={spec.y + 14}>
                    {spec.label}
                  </text>
                </>
              ) : (
                <>
                  <text
                    className="sm-station-tag"
                    x={spec.x}
                    y={spec.y + 30}
                    textAnchor="middle"
                    style={visual === 'done' ? { fill: doneTextColor } : visual === 'origin' ? { fill: originTextColor } : undefined}
                  >
                    {spec.tag}
                    {badge && <tspan className="sm-station-badge" fill={accent.color}> · {badge}</tspan>}
                  </text>
                  <text className="sm-station-name" x={spec.x} y={spec.y + 46} textAnchor="middle">
                    {spec.label}
                  </text>
                </>
              )}
            </g>
          })}
        </svg>
      </div>

      {/* Minimal inline footer legend (adapts hint for touch vs pointer; active dot mirrors SVG double-ring) */}
      <div className="sm-metro-legend" aria-hidden="true">
        <span className="sm-legend-hint sm-hint-fine">悬停或点击站点查看实时遥测与流转说明</span>
        <span className="sm-legend-hint sm-hint-coarse">点击站点查看实时遥测与流转说明</span>
        <div className="sm-legend-items">
          {current && (
            <span>
              <i className="sm-leg-dot sm-leg-dot-active" style={{ '--leg-accent': activeAccent.color } as React.CSSProperties} />
              当前站点
            </span>
          )}
          {showOriginLegend && (
            <span>
              <i className="sm-leg-dot sm-leg-dot-origin" style={{ '--leg-origin': originLegendColor } as React.CSSProperties} />
              切换起点
            </span>
          )}
          {showDoneLegend && (
            <span>
              <i
                className="sm-leg-line-done"
                style={isBreakerActive ? { background: 'var(--sm-rail-breaker-done)' } : undefined}
              />
              {isBreakerActive ? '已执行保护' : '已通过轨迹'}
            </span>
          )}
        </div>
      </div>

      {/* Grouped 3-lane mobile metro fallback (independent steady states + sequential handover/protection tracks) */}
      <div className="sm-mobile-metro" role="region" aria-label="调度状态阶段">
        {LANES.map(lane => {
          const laneStations = STATIONS.filter(s => s.lane === lane.id)
          const isLaneAct = activeLane === lane.id
          const ListTag = lane.sequential ? 'ol' : 'ul'
          return <div key={lane.id} className="sm-mobile-lane" data-sequential={lane.sequential ? 'true' : undefined}>
            <div className="sm-mobile-lane-head" data-active={isLaneAct ? 'true' : undefined}>
              <i className="sm-mobile-lane-bar" style={{ background: lane.colorVar }} aria-hidden="true" />
              <span>{lane.name}</span>
            </div>
            <ListTag className="sm-mobile-list">
              {laneStations.map((spec, idx) => {
                const visual = classifyStation(spec, current, transition)
                const nextSpec = laneStations[idx + 1]
                const nextVisual = nextSpec ? classifyStation(nextSpec, current, transition) : null
                const isAct = visual === 'active'
                const accent = activeAccentOf(spec, probeOk)
                const badge = isAct
                  ? activeBadgeOf(spec, stale, dutyNode, probeOk, transition)
                  : visual === 'origin' ? '切换起点' : null
                const badgeColor = isAct ? accent.color : originTextColorOf(spec.id, isBreakerActive)
                const doneRingColor = spec.lane === 'protection' ? 'var(--sm-rail-breaker-done)' : 'var(--success)'
                const doneTextColor = spec.lane === 'protection' ? 'var(--destructive)' : 'var(--success)'
                const originRingColor = originRingColorOf(spec.id, isBreakerActive)
                const originTextColor = originTextColorOf(spec.id, isBreakerActive)
                const tagColor = visual === 'done' ? doneTextColor : visual === 'origin' ? originTextColor : undefined
                const isOpen = expandedMobile === spec.id
                const detailId = `sm-mobile-detail-${spec.id}`
                const dotColor = isAct ? accent.color : visual === 'done' ? doneRingColor : visual === 'origin' ? originRingColor : undefined
                const segTone = lane.sequential && nextSpec
                  ? (visual === 'done' && nextVisual === 'active'
                    ? (spec.lane === 'protection' ? 'danger' : 'active')
                    : visual === 'done'
                      ? (spec.lane === 'protection' ? 'done-danger' : 'done')
                      : (visual === 'active' || visual === 'upcoming') && nextVisual === 'upcoming'
                        ? 'upcoming'
                        : 'dim')
                  : undefined
                return <li
                  key={spec.id}
                  className="sm-mobile-stop"
                  data-visual={visual}
                  data-seg={segTone}
                >
                  <button
                    type="button"
                    className="sm-mobile-trigger"
                    aria-expanded={isOpen}
                    aria-controls={detailId}
                    aria-current={isAct ? 'step' : undefined}
                    aria-label={`${spec.tag} ${spec.label}，${VISUAL_STATUS_LABEL[visual]}${badge && badge !== VISUAL_STATUS_LABEL[visual] ? `，${badge}` : ''}`}
                    onClick={() => setExpandedMobile(prev => prev === spec.id ? null : spec.id)}
                  >
                    <span className="sm-mobile-dot-slot" aria-hidden="true">
                      <span
                        className="sm-mobile-dot"
                        data-visual={visual}
                        style={dotColor ? ({ '--dot-accent': dotColor } as React.CSSProperties) : undefined}
                      >
                        {visual === 'done' && (
                          <svg width="8" height="8" viewBox="0 0 8 8" fill="none">
                            <path d="M1.6 4.1L3.3 5.7L6.5 2.4" stroke="var(--background)" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
                          </svg>
                        )}
                      </span>
                    </span>
                    <span className="sm-mobile-tag mono-meta" style={tagColor ? { color: tagColor } : undefined}>{spec.tag}</span>
                    <span className="sm-mobile-label">{spec.label}</span>
                    {badge && <span className="sm-mobile-badge mono-meta" style={{ color: badgeColor }}>{badge}</span>}
                    <ChevronDown size={13} className="sm-mobile-chev" data-open={isOpen ? 'true' : undefined} aria-hidden="true" />
                  </button>
                  {isOpen && (
                    <div id={detailId} className="sm-mobile-detail">
                      <StationDetailContent
                        spec={spec}
                        visual={visual}
                        publicMode={publicMode}
                        stale={stale}
                        dutyNode={dutyNode}
                        probeOk={probeOk}
                        transition={transition}
                        elapsed={elapsed}
                        accountNameOf={accountNameOf}
                      />
                    </div>
                  )}
                </li>
              })}
            </ListTag>
          </div>
        })}
      </div>
    </div>

    {/* Magnetic Portal HoverCard (consistent with PoolQuotaBar + ResizeObserver auto-reposition) */}
    {typeof document !== 'undefined' && createPortal(
      <AnimatePresence>
        {hovered && hoveredSpec && hoveredVisual && (() => {
          const statusColor = hoveredVisual === 'active'
            ? activeAccentOf(hoveredSpec, probeOk).color
            : hoveredVisual === 'done'
              ? (hoveredSpec.lane === 'protection' ? 'var(--destructive)' : 'var(--success)')
            : hoveredVisual === 'origin'
              ? originTextColorOf(hoveredSpec.id, isBreakerActive)
            : 'var(--muted-foreground)'

          const cardH = hovered.cardH
          const rawTop = hovered.above
            ? hovered.anchorTop - HOVER_CARD_GAP - cardH
            : hovered.anchorBottom + HOVER_CARD_GAP
          const clampedTop = cardH > 0
            ? Math.max(HOVER_CARD_PAD, Math.min(Math.max(HOVER_CARD_PAD, window.innerHeight - cardH - HOVER_CARD_PAD), rawTop))
            : null

          return <m.div
            ref={cardRef}
            id="sm-station-hover-card"
            role="region"
            aria-label={`${hoveredSpec.tag} ${hoveredSpec.label} 详情`}
            key="sm-hover-card"
            className="sm-hover-card"
            data-placement={hovered.above ? 'top' : 'bottom'}
            data-pinned={hovered.pinned ? 'true' : undefined}
            style={clampedTop != null
              ? { top: clampedTop, left: 0 }
              : hovered.above
                ? { bottom: Math.max(HOVER_CARD_PAD, window.innerHeight - (hovered.anchorTop - HOVER_CARD_GAP)), left: 0 }
                : { top: Math.max(HOVER_CARD_PAD, hovered.anchorBottom + HOVER_CARD_GAP), left: 0 }}
            initial={reduced ? { opacity: 1, x: hovered.x } : { opacity: 0, y: hovered.above ? 4 : -4, x: hovered.x }}
            animate={{ opacity: 1, y: 0, x: hovered.x }}
            exit={reduced ? { opacity: 0 } : { opacity: 0, y: hovered.above ? 3 : -3 }}
            transition={reduced ? { duration: 0 } : { x: SPRING_CARD, opacity: { duration: 0.12 }, y: { duration: 0.14 } }}
          >
            <div className="sm-hc-head">
              <div className="sm-hc-title-group">
                <span className="sm-hc-tag mono-meta">{hoveredSpec.tag}</span>
                <span className="sm-hc-title">{hoveredSpec.label}</span>
              </div>
              <span className="sm-hc-status" style={{ color: statusColor }}>
                {VISUAL_STATUS_LABEL[hoveredVisual]}
              </span>
            </div>
            <StationDetailContent
              spec={hoveredSpec}
              visual={hoveredVisual}
              publicMode={publicMode}
              stale={stale}
              dutyNode={dutyNode}
              probeOk={probeOk}
              transition={transition}
              elapsed={elapsed}
              accountNameOf={accountNameOf}
            />
          </m.div>
        })()}
      </AnimatePresence>,
      document.body,
    )}
  </LazyMotion>
}

export function SchedulerStatus({ snapshot, publicMode = false, now, stale, error, retry }: {
  snapshot: StatusResponse | null; publicMode?: boolean; now: number; stale: boolean; error: string; retry: () => void
}) {
  const isStale = stale || (!snapshot && Boolean(error))
  const state = currentState(snapshot, isStale)
  const duty = snapshot?.accounts.find(node => node.key === snapshot.duty)
  const probe = probeOf(duty, now, snapshot?.stale_after_sec || 180, isStale)
  const candidates = snapshot ? nextCandidates(snapshot) : []
  const transition = snapshot?.transition
  const elapsed = transition && !isStale ? formatClockElapsed(transition.started_at, now) : null
  const accountOf = (key: string | null | undefined) => key ? snapshot?.accounts.find(node => node.key === key) : undefined
  const nameOf = (key: string | null | undefined) => key ? nodeName(accountOf(key), key) : '—'
  const strategy = snapshot?.scheduling_strategy ? STRATEGY_LABELS[snapshot.scheduling_strategy] || snapshot.scheduling_strategy : null

  const headerTone = !state ? 'slate'
    : state.id === 'steady' ? (probe?.ok === false ? 'rose' : 'emerald')
    : state.lane === 'protection' ? 'rose'
    : state.id === 'zero' || state.id === 'multi' ? 'amber'
    : state.lane === 'handover' ? 'active'
    : 'slate'

  const statusHeading = !state ? (!snapshot || isStale ? '等待新快照' : '等待状态确认') : state.title

  let footerItems: MetricStripItem[] | null = null
  if (!isStale && transition && state) {
    const targetAcc = accountOf(transition.to)
    const targetAddr = targetAcc?.eip ? targetAcc.eip + (!publicMode && targetAcc.service_port ? ':' + targetAcc.service_port : '') : ''
    const targetMeta = [targetAddr, targetAcc?.region].filter(Boolean).join(' · ')
    footerItems = [
      {
        key: 'route',
        label: '交接路径',
        mono: false,
        value: <span className="sm-route-dd">
          {transition.breaker ? '全部受管节点 → 节省停机'
            : <><span>{nameOf(transition.from)}</span><ArrowRight size={14} aria-hidden="true" /><span>{transition.to ? nameOf(transition.to) : '待定'}</span></>}
        </span>,
      },
      {
        key: 'endpoint',
        label: transition.breaker ? '影响范围' : '目标节点',
        mono: transition.breaker,
        value: transition.breaker
          ? `${snapshot?.accounts.length ?? 0} 节点受管实例`
          : targetAcc ? nodeName(targetAcc) : '待分配',
        note: !transition.breaker && targetMeta ? <span className="mono-meta">{targetMeta}</span> : undefined,
      },
      {
        key: 'reason',
        label: '触发原因',
        mono: false,
        value: transition.reason_label || transition.reason || '调度执行中',
      },
    ]
  } else if (!isStale && state?.id === 'steady' && duty) {
    const addr = duty.eip ? duty.eip + (!publicMode && duty.service_port ? ':' + duty.service_port : '') : ''
    const dutyMeta = [addr, duty.region].filter(Boolean).join(' · ')
    footerItems = [
      {
        key: 'duty',
        label: '当班节点',
        mono: false,
        value: nodeName(duty),
        note: dutyMeta ? <span className="mono-meta">{dutyMeta}</span> : undefined,
      },
      {
        key: 'probe',
        label: '服务探测',
        mono: false,
        value: <span className="probe-summary" data-tone={probe?.ok ? 'emerald' : probe?.ok === false ? 'rose' : 'slate'}>
          <span className="signal-dot" aria-hidden="true" />
          <span>{probe ? (probe.ok ? 'TCP 端口可达' : 'TCP 端口不可达') : 'TCP 探测未知'}</span>
        </span>,
      },
      { key: 'pool', label: '集群接管池', value: `${candidates.length} 节点可接管${strategy ? ` · ${strategy}` : ''}` },
    ]
  } else if (!isStale && state?.id === 'protected') {
    footerItems = [
      { key: 'mode', label: '当前模式', mono: false, value: '全局保护停机（BREAKER）' },
      { key: 'pool', label: '集群接管池', value: `${candidates.length} 节点可接管` },
      { key: 'recover', label: '恢复方式', mono: false, value: publicMode ? '保护停机中，等待管理员恢复' : '确认配额或账单后在总览恢复服务' },
    ]
  } else if (!state && snapshot) {
    const lastStage = activeStep(snapshot.transition)
    footerItems = [
      { key: 'snap', label: '快照状态', mono: false, value: error ? '连接异常' : '快照待确认' },
      { key: 'last', label: '上次记录', mono: false, value: lastStage ? lastStage.label : '无进行中切换' },
      { key: 'nodes', label: '受管节点', value: `${snapshot.accounts.length} 节点` },
    ]
  }

  return <>
    <PageHeader title="调度状态" controls={
      <div className="scheduler-page-meta" role="status" aria-atomic="true">
        <span className="state-live-dot" data-tone={headerTone} aria-hidden="true" />
        <span className="scheduler-page-state">{statusHeading}</span>
        {elapsed && <><span className="meta-sep" aria-hidden="true">·</span><span className="mono-meta muted-meta">已耗时 {elapsed}</span></>}
        {snapshot?.generated_at && <><span className="meta-sep" aria-hidden="true">·</span><time className="mono-meta muted-meta" dateTime={snapshot.generated_at} title={formatDateTime(snapshot.generated_at)}>
          {formatCompactStamp(snapshot.generated_at)} 更新
        </time></>}
        {!snapshot && error && <Button variant="outline" size="sm" onClick={retry}>重试</Button>}
      </div>
    } />
    <section className="scheduler-board">
      <SchedulerMetro current={state} snapshot={snapshot} publicMode={publicMode} stale={isStale} probeOk={probe?.ok} now={now} />
      {footerItems && <div className="scheduler-details"><MetricStrip items={footerItems} columns={3} /></div>}
    </section>
  </>
}

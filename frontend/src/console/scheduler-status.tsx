import { createContext, memo, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type ComponentType } from 'react'
import { createPortal } from 'react-dom'
import { AnimatePresence, domAnimation, LazyMotion, m, useReducedMotion } from 'motion/react'
import {
  Background,
  BackgroundVariant,
  BaseEdge,
  EdgeLabelRenderer,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type Edge,
  type EdgeProps,
  type Node,
  type NodeProps,
} from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import {
  Activity,
  ArrowRight,
  Check,
  CheckCircle2,
  Layers,
  Lock,
  Power,
  PowerOff,
  Radio,
  ShieldAlert,
  ShieldCheck,
  Square,
  WifiOff,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { AccountStatus, StatusResponse, TransitionInfo } from '@/types/api'
import { formatDateTime, formatNumber, parseIsoMs, STRATEGY_LABELS } from '@/utils/format'
import { formatCompactStamp, PageHeader } from './shared'
import { MetricStrip, ViewportFrame } from './primitives'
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
type EdgeVisual = 'done' | 'active' | 'danger' | 'upcoming' | 'ready' | 'dim'
type Point = { x: number; y: number }

type NodeSpec = {
  id: NodeId
  tag: string
  label: string
  hint: string
  title: string
  desc: string
  flowHint: string
  row: 1 | 2 | 3
  col: 1 | 2 | 3 | 4 | 5
  step?: string
  lane: LaneId
  icon: ComponentType<{ size?: number; strokeWidth?: number; className?: string }>
}

const NODES: readonly NodeSpec[] = [
  { id: 'steady', tag: 'S1', label: '当班中', hint: '单机承载', title: '单节点当班', desc: '单台 ECS 正常对外承载流量，持续巡检 CDT 配额、实时流量与 TCP 连通性。', flowHint: '触线/手动 → T1 轮换 · 紧急 → P1 熔断', row: 1, col: 1, lane: 'running', icon: Radio },
  { id: 'zero', tag: 'S2', label: '无在线', hint: '等待接管', title: '等待可用节点接管', desc: '当前集群无运行中节点，调度器等待有资格的备用节点就绪并自动拉起。', flowHint: '可用备用就绪 → T1 检查资格', row: 1, col: 2, lane: 'running', icon: WifiOff },
  { id: 'multi', tag: 'S3', label: '多机在线', hint: '收敛停旧', title: '多节点在线', desc: '检测到多台受管实例同时处于运行状态，调度器按资格与调度策略选出保留节点，并停止其余冗余实例。', flowHint: '自动收敛 → T1 检查资格', row: 1, col: 4, lane: 'running', icon: Layers },

  { id: 'qualify', tag: 'T1', label: '检查资格', hint: '校验候选', title: '正在检查资格', desc: '过滤配额、账单、时长上限、回收预警与冷却期，选出最优接替节点。', flowHint: '资格通过 → T2 启动节点', row: 2, col: 1, step: 'T1', lane: 'handover', icon: ShieldCheck },
  { id: 'start', tag: 'T2', label: '启动节点', hint: '拉起实例', title: '正在启动节点', desc: '调用阿里云 ECS 接口启动目标实例；如遇无库存自动退避重试或改选其他备用。', flowHint: '实例运行 → T3 探测服务', row: 2, col: 2, step: 'T2', lane: 'handover', icon: Power },
  { id: 'probe', tag: 'T3', label: '探测服务', hint: '端口连通', title: '正在探测服务', desc: '连续多次探测目标节点服务端口连通，确认新节点可用后才停止旧节点。', flowHint: '连续可达 → T4 确认停机', row: 2, col: 3, step: 'T3', lane: 'handover', icon: Activity },
  { id: 'stop-previous', tag: 'T4', label: '确认停机', hint: '节省停旧', title: '正在确认停机', desc: '向原当班或多余实例发送节省停机指令，并等待云端确认停止计费。', flowHint: '停机确认 → T5 确认交接', row: 2, col: 4, step: 'T4', lane: 'handover', icon: Square },
  { id: 'handoff', tag: 'T5', label: '确认交接', hint: '切换标签', title: '正在确认交接', desc: '更新云端 duty 当班标签并回读校验，完成后切回 S1 单机稳态。', flowHint: '标签一致 → S1 当班中', row: 2, col: 5, step: 'T5', lane: 'handover', icon: CheckCircle2 },

  { id: 'stop-all', tag: 'P1', label: '停止全部', hint: '全员停机', title: '正在确认各节点停机', desc: '触发全局保护停机，向所有运行中受管实例下发节省停机指令。', flowHint: '全部停机 → P2 确认保护', row: 3, col: 1, step: 'T4', lane: 'protection', icon: PowerOff },
  { id: 'verify-protection', tag: 'P2', label: '确认保护', hint: '状态落盘', title: '正在确认保护状态', desc: '复核所有受管实例已完全停止计费并将熔断保护状态安全落盘。', flowHint: '复核完成 → P3 保护停机', row: 3, col: 2, step: 'T5', lane: 'protection', icon: Lock },
  { id: 'protected', tag: 'P3', label: '保护停机', hint: '锁存熔断', title: '全局保护停机', desc: '集群处于锁存熔断状态，不会自动拉起实例，需确认配额/账单后手动恢复或等待月初重置。', flowHint: '恢复服务 / 月初重置 → T1 检查资格', row: 3, col: 3, lane: 'protection', icon: ShieldAlert },
]

const SPRING_CARD = { type: 'spring', stiffness: 360, damping: 34, mass: 0.7 } as const

type HoverContextValue = {
  hoveredId: NodeId | null
  onEnter: (id: NodeId, el: HTMLElement) => void
  onLeave: (id: NodeId) => void
}

const HoverCtx = createContext<HoverContextValue>({
  hoveredId: null,
  onEnter: () => {},
  onLeave: () => {},
})

const HANDOVER_ORDER: readonly NodeId[] = ['qualify', 'start', 'probe', 'stop-previous', 'handoff']
const PROTECTION_ORDER: readonly NodeId[] = ['stop-all', 'verify-protection', 'protected']

const stateBySnapshot: Record<string, NodeId> = {
  STEADY: 'steady',
  DEGRADED_MULTI: 'multi',
  DEGRADED_ZERO: 'zero',
}

// Avionics schematic coordinates (classic 3:1 compact 138x46 dial modules + wide 60px routing gutters)
// Lane labels x=0..38, dedicated left breaker bus x=68, swimlane bands x=108..1024.
const NODE_W = 138
const NODE_H = 46
const COL_1_X = 124
const COL_PITCH = 186
const ROW_Y: Record<1 | 2 | 3, number> = { 1: 58, 2: 180, 3: 302 }
const BAND_X = 108
const BAND_W = 916
const BAND_H = 66
const BAND_Y: Record<1 | 2 | 3, number> = { 1: 48, 2: 170, 3: 292 }
const LEFT_RAIL_X = 68
const TOP_RAIL_Y = 18
const MID_12_Y = 142
const MID_23_Y = 264
const END_GAP = 2.5

function nodeRect(spec: Pick<NodeSpec, 'row' | 'col'>) {
  const left = COL_1_X + (spec.col - 1) * COL_PITCH
  const top = ROW_Y[spec.row]
  return {
    left,
    top,
    right: left + NODE_W,
    bottom: top + NODE_H,
    cx: left + NODE_W / 2,
    cy: top + NODE_H / 2,
  }
}

const NODE_RECTS = Object.fromEntries(NODES.map(n => [n.id, nodeRect(n)])) as Record<NodeId, ReturnType<typeof nodeRect>>

function activeStep(transition: TransitionInfo | null | undefined) {
  if (!transition?.step) return undefined
  const lane = transition.breaker ? 'protection' : 'handover'
  return NODES.find(node => node.lane === lane && node.step === transition.step)
}

function currentState(snapshot: StatusResponse | null, stale: boolean): NodeSpec | null {
  if (!snapshot || stale || snapshot.state === 'UNKNOWN') return null
  const stage = activeStep(snapshot.transition)
  if (stage) return stage
  if (snapshot.state === 'TRANSITION' || snapshot.transition?.step) return null
  if (snapshot.state === 'BREAKER') return NODES.find(n => n.id === 'protected')!
  const id = stateBySnapshot[snapshot.state]
  return NODES.find(node => node.id === id) ?? null
}

type HandoverOrigin = 'steady' | 'zero' | 'protected' | 'multi'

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

function classifyNode(
  node: NodeSpec,
  current: NodeSpec | null,
  transition?: TransitionInfo | null,
): NodeVisualState {
  if (!current) return 'dim'
  if (node.id === current.id) return 'active'

  if (current.lane === 'handover') {
    const origin = handoverOriginOf(transition)
    const idx = HANDOVER_ORDER.indexOf(current.id)
    const nodeIdx = HANDOVER_ORDER.indexOf(node.id)
    if (nodeIdx >= 0) return nodeIdx < idx ? 'done' : 'upcoming'
    if (node.id === origin) return 'origin'
    return 'dim'
  }

  if (current.lane === 'protection') {
    const idx = PROTECTION_ORDER.indexOf(current.id)
    const nodeIdx = PROTECTION_ORDER.indexOf(node.id)
    if (nodeIdx >= 0) return nodeIdx < idx ? 'done' : 'upcoming'
    if (current.id === 'protected' && node.id === 'qualify') return 'idle'
    if (node.id === 'steady') return 'origin'
    return 'dim'
  }

  if (current.id === 'steady') return node.id === 'qualify' || node.id === 'stop-all' ? 'idle' : 'dim'
  if (current.id === 'zero') return node.id === 'qualify' ? 'idle' : 'dim'
  if (current.id === 'multi') return node.id === 'qualify' ? 'idle' : 'dim'
  return 'dim'
}

function roundedOrthogonalPath(points: Point[], radius = 8): string {
  if (points.length < 2) return ''
  let d = `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`
  for (let i = 1; i < points.length - 1; i++) {
    const prev = points[i - 1]
    const curr = points[i]
    const next = points[i + 1]
    const dx1 = curr.x - prev.x
    const dy1 = curr.y - prev.y
    const dx2 = next.x - curr.x
    const dy2 = next.y - curr.y
    const len1 = Math.hypot(dx1, dy1)
    const len2 = Math.hypot(dx2, dy2)
    if (!len1 || !len2) continue
    const r = Math.min(radius, len1 / 2, len2 / 2)
    const p1x = curr.x - (dx1 / len1) * r
    const p1y = curr.y - (dy1 / len1) * r
    const p2x = curr.x + (dx2 / len2) * r
    const p2y = curr.y + (dy2 / len2) * r
    d += ` L ${p1x.toFixed(1)} ${p1y.toFixed(1)} Q ${curr.x.toFixed(1)} ${curr.y.toFixed(1)} ${p2x.toFixed(1)} ${p2y.toFixed(1)}`
  }
  const last = points[points.length - 1]
  d += ` L ${last.x.toFixed(1)} ${last.y.toFixed(1)}`
  return d
}

function edgeColorVar(state: EdgeVisual): string {
  if (state === 'done') return 'var(--sm-edge-done)'
  if (state === 'active') return 'var(--sm-edge-active)'
  if (state === 'danger') return 'var(--sm-edge-danger)'
  if (state === 'ready' || state === 'upcoming') return 'var(--sm-edge-ready)'
  return 'var(--sm-edge-dim)'
}

function edgeArrowColorVar(state: EdgeVisual): string {
  if (state === 'done') return 'var(--sm-edge-done)'
  if (state === 'active') return 'var(--sm-edge-pulse)'
  if (state === 'danger') return 'var(--sm-edge-danger)'
  if (state === 'ready' || state === 'upcoming') return 'var(--sm-arrow-ready)'
  return 'var(--sm-arrow-dim)'
}

type AvionicsNodeData = {
  spec: NodeSpec
  visual: NodeVisualState
  tone: NodeTone
  badgeText?: string
  badgeTone?: 'emerald' | 'rose' | 'default'
  badgeDot?: boolean
}

type SwimlaneNodeData = {
  label: string
  active: boolean
}

type LaneLabelNodeData = {
  label: string
  active: boolean
}

type CircuitEdgeData = {
  waypoints: Point[]
  state: EdgeVisual
  branch?: boolean
  label?: string
  labelAt?: Point
  animatePulse?: boolean
}

const AvionicsNode = memo(function AvionicsNode({ data }: NodeProps<Node<AvionicsNodeData, 'avionics'>>) {
  const { spec, visual, tone, badgeText, badgeTone, badgeDot } = data
  const { hoveredId, onEnter, onLeave } = useContext(HoverCtx)
  const Icon = spec.icon
  const hovered = hoveredId === spec.id
  const showBeam = visual === 'active' && spec.id !== 'protected'
  const beamTone = !showBeam ? undefined
    : badgeTone === 'rose' ? 'rose'
    : spec.id === 'steady' ? 'emerald'
    : tone ?? 'active'

  return (
    <div
      className="av-node"
      data-visual={visual}
      data-tone={tone}
      data-beam={beamTone}
      data-hovered={hovered ? 'true' : undefined}
      aria-current={visual === 'active' ? 'step' : undefined}
      onMouseEnter={event => onEnter(spec.id, event.currentTarget)}
      onMouseLeave={() => onLeave(spec.id)}
    >
      {showBeam && <span className="av-beam" aria-hidden="true" />}
      <div className="av-surface">
        <span className="av-rail" aria-hidden="true" />
        <div className="av-body">
          <div className="av-row-top">
            <span className="av-icon"><Icon size={12} strokeWidth={1.75} /></span>
            <span className="av-tag mono-meta">{spec.tag}</span>
            <div className="av-status-end">
              {visual === 'done' && <Check size={12} strokeWidth={2.1} className="av-check" aria-label="已完成" />}
              {visual === 'active' && badgeText && (
                <span className="av-pill mono-meta" data-tone={badgeTone ?? tone}>
                  {badgeDot && <i className="av-pill-dot" aria-hidden="true" />}
                  <span className="av-pill-text">{badgeText}</span>
                </span>
              )}
              {visual === 'active' && !badgeText && <i className="av-live-dot" data-tone={tone} aria-hidden="true" />}
            </div>
          </div>
          <div className="av-row-bottom">
            <span className="av-label">{spec.label}</span>
          </div>
        </div>
      </div>

      <Handle id="left" type="source" position={Position.Left} className="av-handle" isConnectable={false} />
      <Handle id="left-t" type="target" position={Position.Left} className="av-handle" isConnectable={false} />
      <Handle id="right" type="source" position={Position.Right} className="av-handle" isConnectable={false} />
      <Handle id="top" type="source" position={Position.Top} className="av-handle" isConnectable={false} />
      <Handle id="top-t" type="target" position={Position.Top} className="av-handle" isConnectable={false} />
      <Handle id="bottom" type="source" position={Position.Bottom} className="av-handle" isConnectable={false} />
      <Handle id="bottom-t" type="target" position={Position.Bottom} className="av-handle" isConnectable={false} />
    </div>
  )
})

const SwimlaneBandNode = memo(function SwimlaneBandNode() {
  return <div className="av-lane-divider" aria-hidden="true" />
})

const LaneLabelNode = memo(function LaneLabelNode({ data }: NodeProps<Node<LaneLabelNodeData, 'laneLabel'>>) {
  return (
    <div className="av-lane-gutter" data-active={data.active || undefined} aria-hidden="true">
      <span className="av-lane-pill" aria-hidden="true" />
      <span className="av-lane-label">{data.label}</span>
    </div>
  )
})

const BoundsAnchorNode = memo(function BoundsAnchorNode() {
  return <div className="av-bounds-anchor" aria-hidden="true" />
})

function trimEndPoint(points: Point[], trimPx: number): Point[] {
  if (points.length < 2) return points
  const next = points.map(p => ({ ...p }))
  const prev = next[next.length - 2]
  const last = next[next.length - 1]
  const dx = last.x - prev.x
  const dy = last.y - prev.y
  const len = Math.hypot(dx, dy)
  if (len > trimPx + 4) {
    last.x -= (dx / len) * trimPx
    last.y -= (dy / len) * trimPx
  }
  return next
}

const CircuitEdge = memo(function CircuitEdge({ id, source, target, data, markerEnd }: EdgeProps<Edge<CircuitEdgeData, 'circuit'>>) {
  const { hoveredId } = useContext(HoverCtx)
  if (!data?.waypoints?.length) return null
  const isHoverLinked = hoveredId != null && (source === hoveredId || target === hoveredId)
  const isOutgoingHover = hoveredId != null && source === hoveredId
  const path = roundedOrthogonalPath(data.waypoints, 8)
  const pulsePath = data.animatePulse ? roundedOrthogonalPath(trimEndPoint(data.waypoints, 8), 8) : ''
  const stroke = isHoverLinked && (data.state === 'dim' || data.state === 'ready' || data.state === 'upcoming')
    ? 'var(--sm-edge-hover)'
    : edgeColorVar(data.state)
  const strokeWidth = data.state === 'active' || data.state === 'danger' ? 1.5
    : isHoverLinked ? 1.35
    : data.state === 'done' ? 1.25
    : data.state === 'ready' || data.state === 'upcoming' ? 1.15
    : 1.05
  // Keep conditional branch transitions dashed even when traversed so legend `--- 条件转移` holds 100%
  const dash = data.branch ? '4 3.5' : undefined
  const flowDash = Boolean(data.branch && (data.state === 'active' || data.state === 'danger' || isOutgoingHover))
  const pulseFill = data.state === 'danger' ? 'var(--sm-edge-danger)' : 'var(--sm-edge-pulse)'

  return <>
    <BaseEdge
      id={id}
      path={path}
      markerEnd={markerEnd}
      className={flowDash ? 'av-edge-flow' : undefined}
      style={{
        stroke,
        strokeWidth,
        strokeDasharray: dash,
        strokeLinecap: 'round',
        strokeLinejoin: 'round',
      }}
    />
    {data.animatePulse && pulsePath && (
      <g className="av-edge-pulse" aria-hidden="true">
        <circle r="5.5" fill={pulseFill} opacity="0.24">
          <animateMotion dur="1.75s" repeatCount="indefinite" path={pulsePath} />
          <animate attributeName="opacity" values="0;0.28;0.28;0" keyTimes="0;0.18;0.74;1" dur="1.75s" repeatCount="indefinite" />
        </circle>
        <circle r="2.6" fill={pulseFill}>
          <animateMotion dur="1.75s" repeatCount="indefinite" path={pulsePath} />
          <animate attributeName="opacity" values="0;1;1;0" keyTimes="0;0.18;0.74;1" dur="1.75s" repeatCount="indefinite" />
        </circle>
      </g>
    )}
    {data.label && data.labelAt && (
      <EdgeLabelRenderer>
        <div
          className="av-edge-label nodrag nopan"
          data-edge-state={data.state}
          data-linked={isHoverLinked ? 'true' : undefined}
          style={{
            transform: `translate(-50%, -50%) translate(${data.labelAt.x}px, ${data.labelAt.y}px)`,
          }}
        >
          {data.label}
        </div>
      </EdgeLabelRenderer>
    )}
  </>
})

const NODE_TYPES = {
  avionics: AvionicsNode,
  swimlane: SwimlaneBandNode,
  laneLabel: LaneLabelNode,
  boundsAnchor: BoundsAnchorNode,
}

const EDGE_TYPES = {
  circuit: CircuitEdge,
}

function FitViewport({ containerRef }: { containerRef: React.RefObject<HTMLDivElement | null> }) {
  const { fitView } = useReactFlow()
  useEffect(() => {
    const run = () => {
      void fitView({ padding: 0.035, duration: 0 })
    }
    run()
    const raf = window.requestAnimationFrame(run)
    const el = containerRef.current
    if (!el) return () => window.cancelAnimationFrame(raf)
    const observer = new ResizeObserver(run)
    observer.observe(el)
    return () => {
      window.cancelAnimationFrame(raf)
      observer.disconnect()
    }
  }, [fitView, containerRef])
  return null
}

function buildFlowElements(
  current: NodeSpec | null,
  snapshot: StatusResponse | null,
  stale: boolean,
  probeOk: boolean | undefined,
): { nodes: Node[]; edges: Edge<CircuitEdgeData, 'circuit'>[] } {
  const dutyNode = snapshot?.accounts.find(a => a.key === snapshot.duty)
  const transition = snapshot?.transition

  const activeLane: LaneId | null = current?.lane ?? null
  const laneLabels: Node<LaneLabelNodeData, 'laneLabel'>[] = [
    { id: 'label-running', type: 'laneLabel', position: { x: 0, y: BAND_Y[1] }, data: { label: '稳态', active: activeLane === 'running' }, style: { width: 46, height: BAND_H }, zIndex: -5, draggable: false, selectable: false, focusable: false },
    { id: 'label-handover', type: 'laneLabel', position: { x: 0, y: BAND_Y[2] }, data: { label: '交接', active: activeLane === 'handover' }, style: { width: 46, height: BAND_H }, zIndex: -5, draggable: false, selectable: false, focusable: false },
    { id: 'label-protection', type: 'laneLabel', position: { x: 0, y: BAND_Y[3] }, data: { label: '保护', active: activeLane === 'protection' }, style: { width: 46, height: BAND_H }, zIndex: -5, draggable: false, selectable: false, focusable: false },
  ]
  const laneBands: Node<SwimlaneNodeData, 'swimlane'>[] = [
    { id: 'divider-12', type: 'swimlane', position: { x: 0, y: MID_12_Y }, data: { label: '', active: false }, style: { width: BAND_X + BAND_W, height: 1 }, zIndex: -10, draggable: false, selectable: false, focusable: false },
    { id: 'divider-23', type: 'swimlane', position: { x: 0, y: MID_23_Y }, data: { label: '', active: false }, style: { width: BAND_X + BAND_W, height: 1 }, zIndex: -10, draggable: false, selectable: false, focusable: false },
  ]

  const topAnchor: Node = {
    id: 'bounds-top',
    type: 'boundsAnchor',
    position: { x: (BAND_X + BAND_W) / 2, y: -12 },
    data: {},
    style: { width: 1, height: 1 },
    zIndex: -20,
    draggable: false,
    selectable: false,
    focusable: false,
  }

  const stateNodes: Node<AvionicsNodeData, 'avionics'>[] = NODES.map(spec => {
    const visual = classifyNode(spec, current, transition)
    // Universal active focus grammar: steady & handover active frame is always crisp white;
    // health/fault tone lives in semantic badges or protection/degraded states.
    const tone: NodeTone = visual !== 'active' ? undefined
      : spec.lane === 'protection' ? 'rose'
      : spec.id === 'zero' || spec.id === 'multi' ? 'amber'
      : 'active'

    let badgeText: string | undefined
    let badgeTone: 'emerald' | 'rose' | 'default' | undefined
    let badgeDot = false
    if (visual === 'active') {
      if (spec.id === 'steady' && !stale && dutyNode) {
        badgeText = probeOk === false ? '不可达' : '运行中'
        badgeTone = probeOk === false ? 'rose' : 'emerald'
        badgeDot = true
      } else if (spec.id === 'probe' && Number(transition?.probe_required) > 0) {
        badgeText = `TCP ${transition?.probe_ok ?? 0}/${transition?.probe_required}`
        badgeTone = 'default'
      } else if (spec.id === 'start' && Number(transition?.nostock_attempts) > 0) {
        badgeText = `重试 ${transition?.nostock_attempts}`
        badgeTone = 'default'
      }
    }

    const rect = NODE_RECTS[spec.id]
    return {
      id: spec.id,
      type: 'avionics',
      position: { x: rect.left, y: rect.top },
      data: { spec, visual, tone, badgeText, badgeTone, badgeDot },
      style: { width: NODE_W, height: NODE_H },
      zIndex: visual === 'active' ? 6 : 4,
      draggable: false,
      selectable: false,
      focusable: false,
    }
  })

  const r = NODE_RECTS
  const handoverIdx = current?.lane === 'handover' ? HANDOVER_ORDER.indexOf(current.id) : -1
  const handoverOrigin = handoverIdx >= 0 ? handoverOriginOf(transition) : null
  const protIdx = current?.lane === 'protection' ? PROTECTION_ORDER.indexOf(current.id) : -1

  const seqHandoverState = (idx: number): EdgeVisual => {
    if (handoverIdx < 0) return 'dim'
    if (idx + 1 < handoverIdx) return 'done'
    if (idx + 1 === handoverIdx) return 'active'
    return 'upcoming'
  }
  const seqProtState = (idx: number): EdgeVisual => {
    if (protIdx < 0) return 'dim'
    if (idx + 1 < protIdx) return 'done'
    if (idx + 1 === protIdx) return 'danger'
    return 'upcoming'
  }

  const makeEdge = (
    id: string,
    source: NodeId,
    target: NodeId,
    sourceHandle: string,
    targetHandle: string,
    waypoints: Point[],
    state: EdgeVisual,
    opts?: { branch?: boolean; label?: string; labelAt?: Point },
  ): Edge<CircuitEdgeData, 'circuit'> => {
    const arrowColor = edgeArrowColorVar(state)
    const animatePulse = state === 'active' || state === 'danger'
    return {
      id,
      type: 'circuit',
      source,
      target,
      sourceHandle,
      targetHandle,
      zIndex: state === 'active' || state === 'danger' ? 12 : state === 'done' ? 10 : 8,
      markerEnd: {
        type: MarkerType.ArrowClosed,
        width: 12,
        height: 12,
        color: arrowColor,
      },
      data: {
        waypoints,
        state,
        branch: opts?.branch,
        label: opts?.label,
        labelAt: opts?.labelAt,
        animatePulse,
      },
    }
  }

  const edges: Edge<CircuitEdgeData, 'circuit'>[] = []

  // Handover pipeline: T1 -> T2 -> T3 -> T4 -> T5
  for (let i = 0; i < HANDOVER_ORDER.length - 1; i++) {
    const src = HANDOVER_ORDER[i]
    const dst = HANDOVER_ORDER[i + 1]
    edges.push(makeEdge(
      `h-${i}`,
      src,
      dst,
      'right',
      'left-t',
      [{ x: r[src].right, y: r[src].cy }, { x: r[dst].left - END_GAP, y: r[dst].cy }],
      seqHandoverState(i),
    ))
  }

  // Protection pipeline: P1 -> P2 -> P3
  for (let i = 0; i < PROTECTION_ORDER.length - 1; i++) {
    const src = PROTECTION_ORDER[i]
    const dst = PROTECTION_ORDER[i + 1]
    edges.push(makeEdge(
      `p-${i}`,
      src,
      dst,
      'right',
      'left-t',
      [{ x: r[src].right, y: r[src].cy }, { x: r[dst].left - END_GAP, y: r[dst].cy }],
      seqProtState(i),
    ))
  }

  // S1 -> T1 (轮换): strictly centered vertical drop, 100% symmetric with S3 -> T4
  edges.push(makeEdge(
    'steady-qualify',
    'steady',
    'qualify',
    'bottom',
    'top-t',
    [{ x: r.steady.cx, y: r.steady.bottom }, { x: r.steady.cx, y: r.qualify.top - END_GAP }],
    handoverOrigin === 'steady'
      ? (handoverIdx === 0 ? 'active' : 'done')
      : current?.id === 'steady' ? 'ready' : 'dim',
    { branch: true, label: '轮换', labelAt: { x: r.steady.cx, y: MID_12_Y } },
  ))

  // S2 -> T1 (恢复): crisp orthogonal step entering top port of T1
  const zTargetX = r.qualify.left + 106
  edges.push(makeEdge(
    'zero-qualify',
    'zero',
    'qualify',
    'bottom',
    'top-t',
    [
      { x: r.zero.cx, y: r.zero.bottom },
      { x: r.zero.cx, y: MID_12_Y },
      { x: zTargetX, y: MID_12_Y },
      { x: zTargetX, y: r.qualify.top - END_GAP },
    ],
    handoverOrigin === 'zero'
      ? (handoverIdx === 0 ? 'active' : 'done')
      : current?.id === 'zero' ? 'ready' : 'dim',
    { branch: true, label: '恢复', labelAt: { x: (r.zero.cx + zTargetX) / 2, y: MID_12_Y } },
  ))

  // S3 -> T1 (收敛): zero-crossing lower corridor into right-side top port of T1 (cleanup_multi / quota_multi run full T1..T5)
  const mTargetX = r.qualify.left + 126
  const mRailY = MID_12_Y + 20
  edges.push(makeEdge(
    'multi-qualify',
    'multi',
    'qualify',
    'bottom',
    'top-t',
    [
      { x: r.multi.cx, y: r.multi.bottom },
      { x: r.multi.cx, y: mRailY },
      { x: mTargetX, y: mRailY },
      { x: mTargetX, y: r.qualify.top - END_GAP },
    ],
    handoverOrigin === 'multi'
      ? (handoverIdx === 0 ? 'active' : 'done')
      : current?.id === 'multi' ? 'ready' : 'dim',
    { branch: true, label: '收敛', labelAt: { x: r.multi.cx, y: MID_12_Y } },
  ))

  // T5 -> S1 (交接完成): top return bus
  edges.push(makeEdge(
    'handoff-steady',
    'handoff',
    'steady',
    'top',
    'top-t',
    [
      { x: r.handoff.cx, y: r.handoff.top },
      { x: r.handoff.cx, y: TOP_RAIL_Y },
      { x: r.steady.cx, y: TOP_RAIL_Y },
      { x: r.steady.cx, y: r.steady.top - END_GAP },
    ],
    handoverIdx >= 0 ? 'upcoming' : 'dim',
    { branch: true, label: '交接完成', labelAt: { x: (r.steady.cx + r.handoff.cx) / 2, y: TOP_RAIL_Y } },
  ))

  // S1 -> P1 (熔断): dedicated left bus rail, label placed in corridor between Handover & Protection
  edges.push(makeEdge(
    'steady-protect',
    'steady',
    'stop-all',
    'left',
    'left-t',
    [
      { x: r.steady.left, y: r.steady.cy },
      { x: LEFT_RAIL_X, y: r.steady.cy },
      { x: LEFT_RAIL_X, y: r['stop-all'].cy },
      { x: r['stop-all'].left - END_GAP, y: r['stop-all'].cy },
    ],
    protIdx === 0 ? 'danger' : protIdx > 0 ? 'done' : current?.id === 'steady' ? 'ready' : 'dim',
    { branch: true, label: '熔断', labelAt: { x: LEFT_RAIL_X, y: MID_23_Y } },
  ))

  // P3 -> T1 (解除恢复): inter-lane corridor 2-3
  edges.push(makeEdge(
    'protected-qualify',
    'protected',
    'qualify',
    'top',
    'bottom-t',
    [
      { x: r.protected.cx, y: r.protected.top },
      { x: r.protected.cx, y: MID_23_Y },
      { x: r.qualify.cx, y: MID_23_Y },
      { x: r.qualify.cx, y: r.qualify.bottom + END_GAP },
    ],
    handoverOrigin === 'protected'
      ? (handoverIdx === 0 ? 'active' : 'done')
      : current?.id === 'protected' ? 'ready' : 'dim',
    { branch: true, label: '解除恢复', labelAt: { x: (r.protected.cx + r.qualify.cx) / 2, y: MID_23_Y } },
  ))

  return { nodes: [topAnchor, ...laneLabels, ...laneBands, ...stateNodes], edges }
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

const VISUAL_STATUS_LABEL: Record<NodeVisualState, string> = {
  active: '当前阶段',
  done: '已完成',
  origin: '切换起点',
  upcoming: '后续阶段',
  idle: '可触发',
  dim: '未激活',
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

const HOVER_CARD_GAP = 12
const HOVER_CARD_PAD = 16

function SchedulerMap({ current, snapshot, stale, probeOk, now }: {
  current: NodeSpec | null; snapshot: StatusResponse | null; stale: boolean; probeOk?: boolean; now: number
}) {
  const wrapRef = useRef<HTMLDivElement>(null)
  const cardRef = useRef<HTMLDivElement>(null)
  const reduced = Boolean(useReducedMotion())
  const [hovered, setHovered] = useState<{
    id: NodeId
    x: number
    anchorTop: number
    anchorBottom: number
    above: boolean
    cardH: number
  } | null>(null)
  const { nodes, edges } = useMemo(
    () => buildFlowElements(current, snapshot, stale, probeOk),
    [current, snapshot, stale, probeOk],
  )

  const handleEnter = useCallback((id: NodeId, el: HTMLElement) => {
    if (typeof window === 'undefined') return
    if (!window.matchMedia('(hover: hover) and (pointer: fine)').matches) return
    const rect = el.getBoundingClientRect()
    const cardW = 308
    const rawX = rect.left + rect.width / 2 - cardW / 2
    const x = Math.max(HOVER_CARD_PAD, Math.min(Math.max(HOVER_CARD_PAD, window.innerWidth - cardW - HOVER_CARD_PAD), rawX))
    const spec = NODES.find(n => n.id === id)
    const spaceBelow = window.innerHeight - rect.bottom
    const spaceAbove = rect.top
    const above = spec?.row === 3 ? spaceAbove >= spaceBelow : spaceBelow < 260 && spaceAbove > spaceBelow
    setHovered({ id, x, anchorTop: rect.top, anchorBottom: rect.bottom, above, cardH: 0 })
  }, [])

  const repositionCard = useCallback((el: HTMLDivElement) => {
    const cardH = Math.ceil(el.getBoundingClientRect().height)
    if (!cardH) return
    setHovered(prev => {
      if (!prev) return prev
      const fitsBelow = prev.anchorBottom + HOVER_CARD_GAP + cardH + HOVER_CARD_PAD <= window.innerHeight
      const fitsAbove = prev.anchorTop - HOVER_CARD_GAP - cardH - HOVER_CARD_PAD >= 0
      const preferAbove = NODES.find(n => n.id === prev.id)?.row === 3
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

  const handleLeave = useCallback((id: NodeId) => {
    setHovered(prev => prev?.id === id ? null : prev)
  }, [])

  useEffect(() => {
    if (!hovered) return
    const dismiss = () => setHovered(null)
    window.addEventListener('scroll', dismiss, true)
    window.addEventListener('resize', dismiss)
    return () => {
      window.removeEventListener('scroll', dismiss, true)
      window.removeEventListener('resize', dismiss)
    }
  }, [hovered])

  const hoverCtxValue = useMemo<HoverContextValue>(
    () => ({ hoveredId: hovered?.id ?? null, onEnter: handleEnter, onLeave: handleLeave }),
    [hovered?.id, handleEnter, handleLeave],
  )

  const legendTone = !current ? 'slate'
    : current.lane === 'protection' ? 'rose'
    : current.id === 'zero' || current.id === 'multi' ? 'amber'
    : 'active'

  const transition = snapshot?.transition
  const showDoneLegend = Boolean(
    current && (
      (current.lane === 'handover' && HANDOVER_ORDER.indexOf(current.id) > 0) ||
      (current.lane === 'protection' && PROTECTION_ORDER.indexOf(current.id) > 0)
    ),
  )

  const hoveredSpec = hovered ? NODES.find(n => n.id === hovered.id) ?? null : null
  const hoveredVisual = hoveredSpec ? classifyNode(hoveredSpec, current, transition) : null
  const dutyNode = snapshot?.accounts.find(a => a.key === snapshot.duty)
  const accountNameOf = (key: string | null | undefined) => key ? nodeName(snapshot?.accounts.find(a => a.key === key), key) : '待定'
  const elapsed = transition && !stale ? formatClockElapsed(transition.started_at, now) : null

  return <LazyMotion features={domAnimation}>
    <ViewportFrame className="sm-canvas-shell">
      <div
        ref={wrapRef}
        className="sm-flow-wrap"
        role="img"
        aria-label="调度状态机电路图"
        onMouseLeave={() => setHovered(null)}
      >
        <HoverCtx.Provider value={hoverCtxValue}>
          <ReactFlowProvider>
            <ReactFlow
              nodes={nodes}
              edges={edges}
              nodeTypes={NODE_TYPES}
              edgeTypes={EDGE_TYPES}
              nodesDraggable={false}
              nodesConnectable={false}
              elementsSelectable={false}
              nodesFocusable={false}
              edgesFocusable={false}
              panOnDrag={false}
              zoomOnScroll={false}
              zoomOnPinch={false}
              zoomOnDoubleClick={false}
              preventScrolling={false}
              fitView
              fitViewOptions={{ padding: 0.035 }}
              minZoom={0.5}
              maxZoom={1.2}
              proOptions={{ hideAttribution: true }}
            >
              <Background variant={BackgroundVariant.Dots} gap={20} size={1} color="var(--sm-dot-color)" />
              <FitViewport containerRef={wrapRef} />
            </ReactFlow>
          </ReactFlowProvider>
        </HoverCtx.Provider>
      </div>

      <div className="sm-legend-bar" aria-hidden="true">
        <div className="sm-legend">
          <span><i className="sm-legend-frame" data-tone={legendTone} />当前阶段</span>
          {showDoneLegend && <span><Check size={12} strokeWidth={2.2} className="sm-legend-check" />已完成</span>}
          <span><i className="sm-legend-dash" />条件转移</span>
        </div>
      </div>

      {/* Compact mobile fallback */}
      <div className="sm-mobile-list" aria-label="调度状态阶段">
        {NODES.map(spec => {
          const visual = classifyNode(spec, current, transition)
          const tone: NodeTone = visual !== 'active' ? undefined
            : spec.lane === 'protection' ? 'rose'
            : spec.id === 'zero' || spec.id === 'multi' ? 'amber'
            : 'active'
          const Icon = spec.icon
          return <div key={spec.id} className="av-node av-node-mobile" data-visual={visual} data-tone={tone}>
            <div className="av-surface">
              <span className="av-rail" aria-hidden="true" />
              <div className="av-body">
                <div className="av-row-top">
                  <span className="av-icon"><Icon size={12} strokeWidth={1.75} /></span>
                  <span className="av-tag mono-meta">{spec.tag}</span>
                  <div className="av-status-end">
                    {visual === 'done' && <Check size={12} strokeWidth={2.1} className="av-check" />}
                    {visual === 'active' && <i className="av-live-dot" data-tone={tone} />}
                  </div>
                </div>
                <div className="av-row-bottom">
                  <span className="av-label">{spec.label}</span>
                </div>
              </div>
            </div>
          </div>
        })}
      </div>
    </ViewportFrame>

    {/* Magnetic Portal HoverCard (consistent with PoolQuotaBar) */}
    {typeof document !== 'undefined' && createPortal(
      <AnimatePresence>
        {hovered && hoveredSpec && hoveredVisual && (() => {
          const isSteadyDuty = hoveredSpec.id === 'steady' && !stale && Boolean(dutyNode)
          const isActiveTransition = Boolean(!stale && transition && hoveredVisual === 'active' && (hoveredSpec.lane === 'handover' || hoveredSpec.lane === 'protection'))
          const statusColor = hoveredVisual === 'active'
            ? (hoveredSpec.lane === 'protection' ? 'var(--destructive)'
              : hoveredSpec.id === 'steady' ? (probeOk === false ? 'var(--destructive)' : 'var(--success)')
              : hoveredSpec.id === 'zero' || hoveredSpec.id === 'multi' ? 'var(--warn)'
              : 'var(--foreground)')
            : hoveredVisual === 'done' ? 'var(--success)'
            : 'var(--muted-foreground)'
          const quota = isSteadyDuty && dutyNode ? dutyQuotaReading(dutyNode) : null
          const endpoint = isSteadyDuty && dutyNode?.eip
            ? dutyNode.eip + (dutyNode.service_port ? ':' + dutyNode.service_port : '')
            : null

          const cardH = hovered.cardH
          const rawTop = hovered.above
            ? hovered.anchorTop - HOVER_CARD_GAP - cardH
            : hovered.anchorBottom + HOVER_CARD_GAP
          const clampedTop = cardH > 0
            ? Math.max(HOVER_CARD_PAD, Math.min(Math.max(HOVER_CARD_PAD, window.innerHeight - cardH - HOVER_CARD_PAD), rawTop))
            : null

          return <m.div
            ref={cardRef}
            key="sm-hover-card"
            className="sm-hover-card"
            data-placement={hovered.above ? 'top' : 'bottom'}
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

            {isSteadyDuty && dutyNode && quota ? (
              <>
                <div className="sm-hc-duty-box">
                  <div className="sm-hc-duty-name">{nodeName(dutyNode)}</div>
                  {dutyNode.region && <div className="sm-hc-duty-sub mono-meta">{dutyNode.region}</div>}
                </div>
                <dl className="sm-hc-grid mono-meta">
                  {endpoint && <>
                    <dt>接入端点</dt>
                    <dd>{endpoint}</dd>
                  </>}
                  <dt>服务探测</dt>
                  <dd className={probeOk === false ? 'text-danger' : probeOk ? 'sm-hc-ok' : undefined}>
                    {probeOk === true ? 'TCP 端口可达' : probeOk === false ? 'TCP 端口不可达' : 'TCP 探测未知'}
                  </dd>
                  <dt>单机 CDT</dt>
                  <dd className={quota.cdtStale ? 'text-warn' : undefined}>
                    {quota.rawCdt != null
                      ? `${formatNumber(quota.rawCdt, 1)} / ${formatNumber(quota.threshold, 0)} GB${quota.cdtStale ? '（已过期）' : ''}`
                      : '本月暂无采样'}
                  </dd>
                  {quota.rt != null && <>
                    <dt>实时流量</dt>
                    <dd className={quota.rtStale ? 'text-warn sm-hc-wrap' : undefined}>
                      {formatNumber(quota.rt.gb, 1)} GB{quota.rt.provider ? ` (${quota.rt.provider})` : ''}
                      {quota.rtStale && <span className="sm-hc-subline">采样已过期，仍计入保护</span>}
                    </dd>
                  </>}
                  <dt>运行时长</dt>
                  <dd>{formatNumber(dutyNode.runtime_hours, 1)} / {formatNumber(dutyNode.runtime_limit_hours, 0)} h</dd>
                </dl>
              </>
            ) : isActiveTransition && transition ? (
              <>
                <p className="sm-hc-desc">{hoveredSpec.desc}</p>
                <dl className="sm-hc-grid mono-meta">
                  <dt>执行路径</dt>
                  <dd className="sm-hc-wrap">
                    {transition.breaker ? '全部受管节点 → 节省停机'
                      : `${accountNameOf(transition.from)} → ${accountNameOf(transition.to)}`}
                  </dd>
                  {elapsed && <>
                    <dt>已耗时</dt>
                    <dd>{elapsed}</dd>
                  </>}
                  {transition.step === 'T3' && Number(transition.probe_required) > 0 && <>
                    <dt>探测进度</dt>
                    <dd>TCP {transition.probe_ok ?? 0} / {transition.probe_required}</dd>
                  </>}
                  {transition.step === 'T2' && Number(transition.nostock_attempts) > 0 && <>
                    <dt>无库存重试</dt>
                    <dd>{transition.nostock_attempts} 次</dd>
                  </>}
                  {(transition.reason_label || transition.reason) && <>
                    <dt>触发原因</dt>
                    <dd className="sm-hc-wrap">{transition.reason_label || transition.reason}</dd>
                  </>}
                </dl>
              </>
            ) : (
              <>
                <p className="sm-hc-desc">{hoveredSpec.desc}</p>
                <div className="sm-hc-flow mono-meta">{hoveredSpec.flowHint}</div>
              </>
            )}
          </m.div>
        })()}
      </AnimatePresence>,
      document.body,
    )}
  </LazyMotion>
}

export function SchedulerStatus({ snapshot, now, stale, error, retry }: {
  snapshot: StatusResponse | null; now: number; stale: boolean; error: string; retry: () => void
}) {
  const isStale = stale || Boolean(error)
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
    : state.id === 'steady' ? 'emerald'
    : state.lane === 'protection' ? 'rose'
    : state.id === 'zero' || state.id === 'multi' ? 'amber'
    : state.lane === 'handover' ? 'active'
    : 'slate'

  const statusHeading = !state ? (!snapshot || isStale ? '等待新快照' : '等待状态确认') : state.title

  let footerItems: MetricStripItem[] | null = null
  if (!isStale && transition && state) {
    const targetAcc = accountOf(transition.to)
    const targetAddr = targetAcc?.eip ? targetAcc.eip + (targetAcc.service_port ? ':' + targetAcc.service_port : '') : ''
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
    const addr = duty.eip ? duty.eip + (duty.service_port ? ':' + duty.service_port : '') : ''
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
      { key: 'recover', label: '恢复方式', mono: false, value: '确认配额或账单后在总览恢复服务' },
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
      <SchedulerMap current={state} snapshot={snapshot} stale={isStale} probeOk={probe?.ok} now={now} />
      {footerItems && <div className="scheduler-details"><MetricStrip items={footerItems} columns={3} /></div>}
    </section>
  </>
}

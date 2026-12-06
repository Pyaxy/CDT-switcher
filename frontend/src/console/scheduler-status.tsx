import { useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { ArrowRight } from 'lucide-react'
import { Button } from '@/components/ui/button'
import type { StatusResponse, TransitionInfo } from '@/types/api'
import { formatDateTime } from '@/utils/format'
import { PageHeader } from './shared'
import { nodeName, probeOf } from './state'
import './scheduler-status.css'

const runningStates = [
  { id: 'uncertain', label: '待确认', title: '等待状态确认' },
  { id: 'multi', label: '多机在线', title: '多节点在线' },
  { id: 'zero', label: '无在线', title: '等待可用节点接管' },
  { id: 'steady', label: '当班中', title: '单节点当班' },
] as const

const handoverSteps = [
  { id: 'qualify', step: 'T1', label: '检查资格', title: '正在检查资格' },
  { id: 'start', step: 'T2', label: '启动节点', title: '正在启动节点' },
  { id: 'probe', step: 'T3', label: '探测服务', title: '正在探测服务' },
  { id: 'stop-previous', step: 'T4', label: '确认停机', title: '正在确认停机' },
  { id: 'handoff', step: 'T5', label: '确认交接', title: '正在确认交接' },
] as const

const protectionSteps = [
  { id: 'stop-all', step: 'T4', label: '停止全部节点', title: '正在确认各节点停机' },
  { id: 'verify-protection', step: 'T5', label: '确认保护', title: '正在确认保护状态' },
] as const

const protectedState = { id: 'protected', label: '保护停机', title: '全局保护停机' } as const
const stateLanes = [
  { label: '运行与观测', nodes: runningStates, sequential: false },
  { label: '轮换与恢复', nodes: handoverSteps, sequential: true },
  { label: '保护', nodes: [...protectionSteps, protectedState], sequential: true },
] as const

type Cursor = (typeof stateLanes)[number]['nodes'][number]['id']
type Position = { x: number; y: number }
type Positions = Partial<Record<Cursor, Position>>

const stateBySnapshot = {
  STEADY: 'steady',
  DEGRADED_MULTI: 'multi',
  DEGRADED_ZERO: 'zero',
} as const

function activeStep(transition: TransitionInfo | null | undefined) {
  return (transition?.breaker ? protectionSteps : handoverSteps).find(entry => entry.step === transition?.step)
}

function currentState(snapshot: StatusResponse | null, stale: boolean) {
  if (!snapshot || stale || snapshot.state === 'UNKNOWN') return runningStates[0]
  const stage = activeStep(snapshot.transition)
  if (stage) return stage
  if (snapshot.state === 'TRANSITION' || snapshot.transition?.step) return runningStates[0]
  if (snapshot.state === 'BREAKER') return protectedState
  const id = stateBySnapshot[snapshot.state as keyof typeof stateBySnapshot]
  return runningStates.find(node => node.id === id) ?? runningStates[0]
}

export function TransitionDetails({ snapshot }: { snapshot: StatusResponse }) {
  const transition = snapshot.transition
  if (!transition) return null
  const name = (key: string) => nodeName(snapshot.accounts.find(node => node.key === key), key)
  return <div className="state-transition-details">
    {transition.step === 'T3' && Number(transition.probe_required) > 0 &&
      <p>TCP 连续通过 <b>{transition.probe_ok ?? 0} / {transition.probe_required}</b></p>}
    {transition.step === 'T2' && Number(transition.nostock_attempts) > 0 &&
      <p>库存不足 · 已重试 {transition.nostock_attempts} 次</p>}
    {!transition.breaker && (transition.from || transition.to) &&
      <div className="state-transition-route" aria-label="接替路线">
        {transition.from && <><span>{name(transition.from)}</span><ArrowRight size={16} aria-hidden="true" /></>}
        <span>{transition.to ? name(transition.to) : '等待接替节点'}</span>
      </div>}
    {transition.reason_label && <p className="state-context">{transition.reason_label}</p>}
  </div>
}

export function TransitionSummary({ snapshot, stale, onStatus, onUsage }: {
  snapshot: StatusResponse; stale: boolean; onStatus: () => void; onUsage: () => void
}) {
  const state = currentState(snapshot, stale)
  return <section className="handover" aria-label="当前调度">
    <div className="handover-heading">
      <h2>{state.title}</h2>
      {state.id !== 'uncertain' && <TransitionDetails snapshot={snapshot} />}
    </div>
    <div className="duty-footer">
      <Button variant="ghost" size="sm" onClick={onStatus}>状态图 <ArrowRight size={15} /></Button>
      <Button variant="ghost" size="sm" onClick={onUsage}>用量 <ArrowRight size={15} /></Button>
    </div>
  </section>
}

function laneLinks(positions: Positions) {
  return stateLanes.flatMap(lane => lane.sequential ? lane.nodes.slice(1).flatMap((node, i) => {
    const from = positions[lane.nodes[i].id]
    const to = positions[node.id]
    return from && to ? [{ id: node.id, path: `M ${from.x + 9} ${from.y} H ${to.x - 10}`, branch: false }] : []
  }) : [])
}

function branchLinks(positions: Positions) {
  const { zero, qualify, handoff, steady, protected: stopped } = positions
  const stopAll = positions['stop-all']
  if (!zero || !qualify || !handoff || !steady || !stopped || !stopAll) return []
  const descent = (zero.y + qualify.y) / 2 + 7
  const ascent = (handoff.y + steady.y) / 2 + 4
  const recovery = (stopped.y + qualify.y) / 2 + 10
  const outside = Math.max(steady.x, handoff.x) + 19
  return [
    { id: 'rotate', path: `M ${steady.x - 8} ${steady.y + 29} V ${descent - 9} H ${qualify.x} V ${descent}`, branch: true },
    { id: 'restore', path: `M ${zero.x} ${zero.y + 29} V ${descent} H ${qualify.x} V ${qualify.y - 10}`, branch: true },
    { id: 'return', path: `M ${handoff.x} ${handoff.y - 9} V ${ascent} H ${steady.x + 8} V ${steady.y + 27}`, branch: true },
    { id: 'resume', path: `M ${stopped.x} ${stopped.y - 9} V ${recovery} H ${qualify.x} V ${qualify.y + 27}`, branch: true },
    { id: 'protect', path: `M ${steady.x + 9} ${steady.y} H ${outside} V ${recovery + 10} H ${stopAll.x} V ${stopAll.y - 10}`, branch: true },
  ]
}

function SchedulerMap({ current }: { current: Cursor }) {
  const map = useRef<HTMLDivElement>(null)
  const arrow = useId().replace(/[^a-zA-Z0-9_-]/g, '')
  const [positions, setPositions] = useState<Positions>({})
  useLayoutEffect(() => {
    const element = map.current
    if (!element) return
    const update = () => {
      const bounds = element.getBoundingClientRect()
      const next: Positions = {}
      for (const node of element.querySelectorAll<HTMLElement>('[data-state-point]')) {
        const box = node.getBoundingClientRect()
        const id = node.dataset.statePoint as Cursor
        next[id] = { x: box.left + box.width / 2 - bounds.left, y: box.top + box.height / 2 - bounds.top }
      }
      setPositions(next)
    }
    update()
    const observer = new ResizeObserver(update)
    observer.observe(element)
    return () => observer.disconnect()
  }, [])

  const cursor = positions[current]
  const links = [...laneLinks(positions), ...branchLinks(positions)]
  return <div ref={map} className="scheduler-map" aria-label="调度状态图">
    <svg className="scheduler-map-links" aria-hidden="true">
      <defs><marker id={arrow} viewBox="0 0 8 8" markerWidth="6" markerHeight="6" refX="6" refY="4" orient="auto">
        <path fill="none" stroke="var(--state-edge)" strokeWidth="1.2" d="M2 1 L6 4 L2 7" />
      </marker></defs>
      {links.map(link => <path key={link.id} data-branch={link.branch || undefined} d={link.path} markerEnd={`url(#${arrow})`} />)}
    </svg>
    {stateLanes.map(lane => <section key={lane.label} className="scheduler-lane" aria-label={lane.label}>
      <h3>{lane.label}</h3>
      <ul className="scheduler-nodes">
        {lane.nodes.map(node => <li key={node.id} data-state-node={node.id} aria-current={current === node.id ? 'step' : undefined}>
          <span data-state-point={node.id} className="scheduler-point" aria-hidden="true" />
          <span className="scheduler-label">{node.label}</span>
        </li>)}
      </ul>
    </section>)}
    {cursor && <span aria-hidden="true" className="scheduler-cursor"
      style={{ transform: `translate(${cursor.x}px, ${cursor.y}px)` }} />}
  </div>
}

export function SchedulerStatus({ snapshot, now, stale, error, retry }: {
  snapshot: StatusResponse | null; now: number; stale: boolean; error: string; retry: () => void
}) {
  const state = currentState(snapshot, stale || Boolean(error))
  const duty = snapshot?.accounts.find(node => node.key === snapshot.duty)
  const probe = probeOf(duty, now, snapshot?.stale_after_sec || 180, stale || Boolean(error))
  const lastStage = activeStep(snapshot?.transition)
  let detail: ReactNode
  if (state.id === 'uncertain') {
    detail = snapshot && lastStage
      ? <p className="state-context">上次记录 · {lastStage.label}</p>
      : null
  } else if (snapshot?.transition) {
    detail = <TransitionDetails snapshot={snapshot} />
  } else if (state.id === 'steady' && duty) {
    detail = <p className="state-context">{nodeName(duty)} · {probe ? probe.ok ? 'TCP 端口可达' : 'TCP 端口不可达' : 'TCP 探测未知'}</p>
  }

  return <>
    <PageHeader title="调度状态" />
    <section className="scheduler-board">
      <header className="scheduler-heading">
        <div role="status" aria-atomic="true">
          <h2>{state.id === 'uncertain' && (!snapshot || stale || error) ? '等待新快照' : state.title}</h2>
        </div>
        {snapshot?.generated_at && <time dateTime={snapshot.generated_at} title={formatDateTime(snapshot.generated_at)}>
          {formatDateTime(snapshot.generated_at).slice(11)} 更新
        </time>}
        {!snapshot && error && <Button variant="outline" size="sm" onClick={retry}>重试</Button>}
      </header>
      <SchedulerMap current={state.id} />
      {detail && <div className="scheduler-details">{detail}</div>}
    </section>
  </>
}

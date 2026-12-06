import { ArrowDownUp, ArrowRight, ChevronRight, ShieldAlert } from 'lucide-react'
import type { AccountStatus, StatusResponse } from '@/types/api'
import { Button } from '@/components/ui/button'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from '@/components/ui/dropdown-menu'
import { clampPct, formatCountdown, formatDateTime, formatGb, formatHours, formatNumber, getGlobalStateMeta, parseIsoMs } from '@/utils/format'
import { TransitionSummary } from './scheduler-status'
import { Empty, EventKind, EventTime, Notice, PageHeader } from './shared'
import { nextCandidates, nodeName, probeOf } from './state'

export type Operation = 'switch' | 'resume' | 'breaker'
export interface OperationRequest { kind: Operation; target?: string }

function CdtReading({ node, stale }: { node: AccountStatus; stale: boolean }) {
  const amount = node.traffic_current_month === false ? null : node.traffic_gb
  const limit = node.traffic_threshold_gb
  const fresh = !stale && !node.traffic_stale && amount != null
  const sampled = node.traffic_updated_at
  return <div className="duty-metric">
    <div className="data-label">本月 CDT</div>
    <div className="duty-measure"><strong>{formatNumber(amount, 1)}</strong><span>{limit > 0 ? '/ ' + formatNumber(limit, Number.isInteger(limit) ? 0 : 1) + ' GB' : 'GB'}</span></div>
    {fresh && limit > 0 && <progress className="quota-track" aria-label="当班节点 CDT 配额使用率" max={100} value={clampPct(amount, limit)} />}
    <div className="duty-sampling">
      {!stale && node.traffic_current_month === false ? <span>本月暂无采样</span>
        : node.traffic_stale ? <span className="text-warn">采样已过期</span>
        : fresh && limit > 0 ? <span>{amount < limit ? '余 ' + formatGb(limit - amount, 1) : '已达阈值'}</span> : null}
      {sampled && node.traffic_current_month !== false && <time dateTime={sampled} title={formatDateTime(sampled)}>
        {formatDateTime(sampled).slice(stale || node.traffic_stale ? 5 : 11, 16)} 采样
      </time>}
    </div>
  </div>
}

function deadlineLabel(until: string | null | undefined, now: number, stale: boolean) {
  if (stale) return formatDateTime(until)
  const remaining = formatCountdown(until, now)
  if (remaining) return remaining + ' 后'
  return '期限 ' + formatDateTime(until).slice(11)
}

export function QuotaDeadline({ node, now, stale }: { node: AccountStatus; now: number; stale: boolean }) {
  const deadline = parseIsoMs(node.quota_grace_until)
  if (deadline == null) return null
  const expired = deadline <= now
  return <Notice tone={expired && !stale ? 'rose' : 'amber'}>
    <strong>{stale ? '上次记录的超限停机期限' : expired ? '期限已到，待确认停机' : '超限停机期限'}</strong>
    <time dateTime={node.quota_grace_until ?? undefined} title={formatDateTime(node.quota_grace_until)}> {deadlineLabel(node.quota_grace_until, now, stale)}</time>
  </Notice>
}

function UsageButton({ onClick }: { onClick: () => void }) {
  return <Button variant="ghost" size="sm" onClick={onClick}>用量 <ArrowRight size={15} /></Button>
}

function Incident({ node, now, reachable, candidates, onNode, onNodes, onUsage }: {
  node: AccountStatus; now: number; reachable?: boolean; candidates: number
  onNode: (key: string) => void; onNodes: () => void; onUsage: () => void
}) {
  const until = node.quota_grace_until
  const deadline = parseIsoMs(until)
  const expired = deadline != null && deadline <= now
  const amount = node.traffic_current_month !== false && !node.traffic_stale ? node.traffic_gb : null
  const exceeded = amount != null && node.traffic_threshold_gb > 0 && amount > node.traffic_threshold_gb
  return <section className="incident-panel" data-tone={reachable === false || expired ? 'rose' : 'amber'} aria-labelledby="incident-title">
    <div className="incident-main">
      <div className="incident-copy">
        <h2 id="incident-title">{expired ? '待确认停机' : deadline != null ? '即将超限停机' : 'TCP 端口不可达'}</h2>
        {deadline != null && <time dateTime={until ?? undefined} title={formatDateTime(until)}>
          {expired ? '停机期限 ' + formatDateTime(until).slice(11) : '距停机 ' + formatCountdown(until, now)}
        </time>}
        <div className="incident-evidence">
          <button type="button" className="incident-node" onClick={() => onNode(node.key)}>{nodeName(node)}<ChevronRight size={15} aria-hidden="true" /></button>
          {deadline != null && <span className="incident-signal" data-tone={reachable === false ? 'rose' : reachable ? 'emerald' : 'slate'}>
            {reachable === false ? 'TCP 端口不可达' : reachable ? 'TCP 端口可达' : 'TCP 探测未知'}
          </span>}
          {candidates > 0 ? <button type="button" className="reserve-link" onClick={onNodes}>{candidates} 台可接管<ChevronRight size={15} /></button> : <span>无可接管节点</span>}
        </div>
      </div>
    </div>
    <div className="duty-footer incident-footer">
      {exceeded && <div className="incident-quota">CDT 超额 <strong>{formatGb(amount - node.traffic_threshold_gb, 1)}</strong>
        <span>{formatNumber(amount, 1)} / {formatNumber(node.traffic_threshold_gb, Number.isInteger(node.traffic_threshold_gb) ? 0 : 1)} GB</span></div>}
      <UsageButton onClick={onUsage} />
    </div>
  </section>
}

export function Overview({ snapshot, locked, stale, now, onAction, onNode, onStatus, onNodes, onUsage, onActivity }: {
  snapshot: StatusResponse; locked: boolean; stale: boolean; now: number
  onAction: (request: OperationRequest) => void; onNode: (key: string) => void; onStatus: () => void; onNodes: () => void
  onUsage: () => void; onActivity: () => void
}) {
  const duty = snapshot.accounts.find(node => node.key === snapshot.duty)
  const candidates = nextCandidates(snapshot)
  const moving = snapshot.state === 'TRANSITION' || Boolean(snapshot.transition?.step)
  const breaker = snapshot.state === 'BREAKER'
  const probe = probeOf(duty, now, snapshot.stale_after_sec || 180, stale)
  const meta = getGlobalStateMeta(snapshot.state)
  const deadlines = snapshot.accounts.filter(node => node.quota_grace_until && (node.key === duty?.key || node.key === snapshot.transition?.from))
  const dutyDeadline = deadlines.find(node => node.key === duty?.key)
  const incident = Boolean(duty && !stale && !breaker && (dutyDeadline || probe?.ok === false))
  const events = snapshot.events.filter(event => /轮换|切换|调度|保护|停机|熔断|抢占|恢复|观测异常/.test(event.kind)).slice(0, 3)
  const today = formatDateTime(new Date(now).toISOString()).slice(0, 10)

  return <>
    <PageHeader title="总览" controls={!moving && <>
      {(breaker || stale || candidates.length > 0) && <Button variant={breaker ? 'default' : 'outline'} disabled={locked}
        onClick={() => onAction({ kind: breaker ? 'resume' : 'switch' })}><ArrowDownUp size={16} />{breaker ? '恢复服务' : '触发轮换'}</Button>}
      {!breaker && <DropdownMenu>
        <DropdownMenuTrigger asChild><Button variant="ghost" aria-label="保护操作" disabled={locked}><ShieldAlert size={16} />保护</Button></DropdownMenuTrigger>
        <DropdownMenuContent align="end"><DropdownMenuItem variant="destructive" onSelect={() => onAction({ kind: 'breaker' })}>
          <ShieldAlert size={16} />全局保护停机
        </DropdownMenuItem></DropdownMenuContent>
      </DropdownMenu>}
    </>} />
    <div className="overview-flow">
      {moving && deadlines.map(node => <QuotaDeadline key={node.key} node={node} now={now} stale={stale} />)}
      {moving ? <TransitionSummary snapshot={snapshot} stale={stale} onStatus={onStatus} onUsage={onUsage} /> : duty && incident ?
        <Incident node={duty} now={now} reachable={probe?.ok} candidates={candidates.length} onNode={onNode} onNodes={onNodes} onUsage={onUsage} /> :
        <section className="duty-panel" aria-label="调度状态">
          {dutyDeadline && !breaker && <div className="duty-deadline"><QuotaDeadline node={dutyDeadline} now={now} stale={stale} /></div>}
          <div className="duty-main">
            <div className="data-label">{stale ? '上次当班' : '当前当班'}</div>
            {duty && !breaker ? <h2><button type="button" onClick={() => onNode(duty.key)}>
              <span>{nodeName(duty)}</span><ChevronRight size={20} aria-hidden="true" />
            </button></h2> : <h2>{breaker ? '全局保护停机' : '暂无当班节点'}</h2>}
            {duty && !breaker ? <div className="probe-summary" data-tone={probe?.ok ? 'emerald' : 'slate'}>
              <span className="signal-dot" aria-hidden="true" /><strong>{probe ? 'TCP 端口可达' : 'TCP 探测未知'}</strong>
              {probe && <time dateTime={probe.checked_at} title={formatDateTime(probe.checked_at)}>{formatDateTime(probe.checked_at).slice(11, 16)}</time>}
            </div> : !breaker && snapshot.state !== 'STEADY' && <p className="duty-context">{meta.label}</p>}
            {duty && !breaker && snapshot.state === 'DEGRADED_MULTI' && <p className="duty-context">{meta.label}</p>}
          </div>
          {duty && !breaker && <div className="duty-readings">
            <CdtReading node={duty} stale={stale} />
            <div className="duty-runtime"><span>本月运行</span><b>{formatHours(duty.runtime_hours)}</b>
              {duty.runtime_limit_hours > 0 && <span> / {formatNumber(duty.runtime_limit_hours, Number.isInteger(duty.runtime_limit_hours) ? 0 : 1)} h</span>}
            </div>
          </div>}
          <div className="duty-footer">
            <button type="button" className="reserve-link" onClick={onNodes}>
              {stale ? `上次可接管 ${candidates.length} 台` : candidates.length ? `${candidates.length} 台可接管` : '无可接管节点'}<ChevronRight size={16} />
            </button>
            <UsageButton onClick={onUsage} />
          </div>
        </section>}
      <section className="overview-events">
        <header><h2>近期调度</h2><Button variant="ghost" size="sm" onClick={onActivity}>全部活动 <ArrowRight size={15} /></Button></header>
        {events.length ? <ul className="overview-event-list">{events.map((event, index) =>
          <li key={event.id ?? index}><EventKind kind={event.kind} /><p>{event.message}</p><EventTime iso={event.ts} date={formatDateTime(event.ts).slice(0, 10) !== today} /></li>)}</ul>
          : <Empty text="暂无调度活动" />}
      </section>
    </div>
  </>
}

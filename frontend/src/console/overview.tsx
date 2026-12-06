import { ArrowLeftRight, ArrowRight, Play, ShieldAlert } from 'lucide-react'
import type { AccountStatus, AuthMeResponse, StatusResponse } from '@/types/api'
import { Button } from '@/components/ui/button'
import { clampPct, formatCountdown, formatDateTime, formatGb, formatNumber, formatUsd, getGlobalStateMeta, getObsStatusMeta, parseIsoMs, STRATEGY_LABELS } from '@/utils/format'
import { TransitionSummary } from './scheduler-status'
import { Empty, EventKind, EventTime, formatCompactStamp, NodeCdtMeter, Notice, PageHeader, Panel } from './shared'
import { eligibilityReason, nextCandidates, nodeName, probeOf } from './state'

export type Operation = 'switch' | 'resume' | 'breaker'
export interface OperationRequest { kind: Operation; target?: string }

function compactReason(node: AccountStatus, reason: string) {
  if (reason === '本月流量已达阈值') return '已达阈值'
  return eligibilityReason(node, reason)
}

function CdtReading({ node, stale }: { node: AccountStatus; stale: boolean }) {
  const amount = node.traffic_current_month === false ? null : node.traffic_gb
  const limit = node.traffic_threshold_gb
  const fresh = !stale && !node.traffic_stale && amount != null
  const pct = fresh && limit > 0 ? clampPct(amount, limit) : 0
  const exceeded = fresh && limit > 0 && amount >= limit
  const high = !exceeded && pct >= 85
  const sampled = node.traffic_updated_at
  return <div className="duty-metric">
    <div className="duty-metric-head">
      <span className="data-label">本月 CDT</span>
      {sampled && node.traffic_current_month !== false && <time className="mono-meta" dateTime={sampled} title={formatDateTime(sampled)}>
        {formatCompactStamp(sampled, !stale && !node.traffic_stale)} 采样
      </time>}
    </div>
    <div className="duty-measure">
      <strong className={exceeded ? 'text-danger' : high ? 'text-warn' : undefined}>{formatNumber(amount, 1)}</strong>
      <span>{limit > 0 ? '/ ' + formatNumber(limit, Number.isInteger(limit) ? 0 : 1) + ' GB' : 'GB'}</span>
      {fresh && limit > 0 && <span className="duty-remain">{amount < limit ? '余 ' + formatGb(limit - amount, 1) : '已达阈值'}</span>}
    </div>
    <div className="meter-track" role="progressbar" aria-label="当班节点 CDT 配额使用率" aria-valuenow={Math.round(pct)} aria-valuemin={0} aria-valuemax={100}>
      <span className="meter-fill" data-tone={exceeded ? 'rose' : high ? 'amber' : 'primary'} style={{ width: `${pct}%` }} />
    </div>
    {(!stale && node.traffic_current_month === false) && <div className="duty-sampling"><span>本月暂无采样</span></div>}
    {node.traffic_stale && <div className="duty-sampling"><span className="text-warn">采样已过期</span></div>}
  </div>
}

function DutySubmetrics({ node, billingEnabled }: { node: AccountStatus; billingEnabled: boolean }) {
  const limit = node.runtime_limit_hours
  const high = limit > 0 && node.runtime_hours >= limit
  const bill = node.billing
  const billLimit = bill?.threshold_usd
  const billLimitText = billLimit != null
    ? ' / ' + formatUsd(billLimit, bill?.currency ?? undefined).replace(/\.00$/, '')
    : ''
  const billHigh = billLimit != null && bill?.amount != null && bill.amount >= billLimit
  return <div className="duty-submetrics" data-single={!billingEnabled || undefined}>
    <div className="duty-submetric">
      <span className="data-label">本月运行</span>
      <span className="duty-inline-value">
        <b className={high ? 'text-danger' : undefined}>{formatNumber(node.runtime_hours, 1)}</b>
        {limit > 0 ? <span> / {formatNumber(limit, Number.isInteger(limit) ? 0 : 1)} h</span> : <span> h</span>}
      </span>
    </div>
    {billingEnabled && <div className="duty-submetric">
      <span className="data-label">本月账单</span>
      <span className="duty-inline-value">
        <b className={billHigh ? 'text-danger' : undefined}>{formatUsd(bill?.amount, bill?.currency ?? undefined)}</b>
        {billLimitText && <span>{billLimitText}</span>}
      </span>
    </div>}
  </div>
}

function deadlineLabel(until: string | null | undefined, now: number, stale: boolean) {
  if (stale) return formatCompactStamp(until)
  const remaining = formatCountdown(until, now)
  if (remaining) return remaining + ' 后'
  return '期限 ' + formatCompactStamp(until, true)
}

export function QuotaDeadline({ node, now, stale }: { node: AccountStatus; now: number; stale: boolean }) {
  const deadline = parseIsoMs(node.quota_grace_until)
  if (deadline == null) return null
  const expired = deadline <= now
  return <Notice tone={expired && !stale ? 'rose' : 'amber'}>
    <strong>{stale ? '上次记录的超限停机期限' : expired ? '期限已到，待确认停机' : '超限停机期限'}</strong>
    <time className="mono-meta" dateTime={node.quota_grace_until ?? undefined} title={formatDateTime(node.quota_grace_until)}> {deadlineLabel(node.quota_grace_until, now, stale)}</time>
  </Notice>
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
          {expired ? '停机期限 ' + formatCompactStamp(until, true) : '距停机 ' + formatCountdown(until, now)}
        </time>}
        <div className="incident-evidence">
          <button type="button" className="incident-node" onClick={() => onNode(node.key)}>{nodeName(node)}</button>
          {deadline != null && <span className="incident-signal" data-tone={reachable === false ? 'rose' : reachable ? 'emerald' : 'slate'}>
            {reachable === false ? 'TCP 端口不可达' : reachable ? 'TCP 端口可达' : 'TCP 探测未知'}
          </span>}
          {candidates > 0 ? <button type="button" className="reserve-link" onClick={onNodes}>{candidates} 节点可接管 <ArrowRight size={14} /></button> : <span>无可接管节点</span>}
        </div>
      </div>
    </div>
    <div className="duty-footer incident-footer">
      {exceeded && <div className="incident-quota">CDT 超额 <strong>{formatGb(amount - node.traffic_threshold_gb, 1)}</strong>
        <span>{formatNumber(amount, 1)} / {formatNumber(node.traffic_threshold_gb, Number.isInteger(node.traffic_threshold_gb) ? 0 : 1)} GB</span></div>}
      <Button variant="ghost" size="sm" onClick={onUsage}>用量 <ArrowRight size={14} /></Button>
    </div>
  </section>
}

export function Overview({ snapshot, auth, locked, stale, now, onAction, onNode, onStatus, onNodes, onUsage, onActivity }: {
  snapshot: StatusResponse; auth: AuthMeResponse; locked: boolean; stale: boolean; now: number
  onAction: (request: OperationRequest) => void; onNode: (key: string) => void; onStatus: () => void; onNodes: () => void
  onUsage: () => void; onActivity: () => void
}) {
  const duty = snapshot.accounts.find(node => node.key === snapshot.duty)
  const candidates = nextCandidates(snapshot)
  const moving = snapshot.state === 'TRANSITION' || Boolean(snapshot.transition?.step)
  const breaker = snapshot.state === 'BREAKER'
  const degradedZero = snapshot.state === 'DEGRADED_ZERO'
  const shouldResume = breaker || degradedZero
  const probe = probeOf(duty, now, snapshot.stale_after_sec || 180, stale)
  const meta = getGlobalStateMeta(snapshot.state)
  const deadlines = snapshot.accounts.filter(node => node.quota_grace_until && (node.key === duty?.key || node.key === snapshot.transition?.from))
  const dutyDeadline = deadlines.find(node => node.key === duty?.key)
  const incident = Boolean(duty && !stale && !breaker && (dutyDeadline || probe?.ok === false))
  const stoppedKmNodes = snapshot.accounts.filter(node => node.status === 'STOPPED_KM')
  const recyclingNodes = snapshot.accounts.filter(node => node.lock_recycling)
  const events = snapshot.events.slice(0, 4)
  const strategy = snapshot.scheduling_strategy ? STRATEGY_LABELS[snapshot.scheduling_strategy] || snapshot.scheduling_strategy : null

  const billingSummary = auth.billing_enabled ? (() => {
    const total = snapshot.summary?.total_billing_usd
    if (typeof total === 'number' && Number.isFinite(total)) return { amount: total, partial: Boolean(snapshot.summary?.billing_incomplete) }
    const values = snapshot.accounts.map(a => a.billing?.amount).filter((v): v is number => typeof v === 'number' && Number.isFinite(v))
    if (!values.length) return null
    return { amount: values.reduce((a, b) => a + b, 0), partial: values.length < snapshot.accounts.length }
  })() : null

  const fleet = [...snapshot.accounts].sort((a, b) =>
    Number(b.key === snapshot.duty) - Number(a.key === snapshot.duty) || (a.priority ?? 100) - (b.priority ?? 100))
  const totalFleetTraffic = fleet.reduce((sum, node) => sum + (node.traffic_current_month === false || node.traffic_gb == null ? 0 : node.traffic_gb), 0)

  return <>
    <PageHeader title="总览" controls={!moving && <>
      {!breaker && <Button variant="outline" className="action-danger-fuse" disabled={locked}
        onClick={() => onAction({ kind: 'breaker' })}>
        <ShieldAlert size={14} />保护停机
      </Button>}
      {(shouldResume || stale || candidates.length > 0) && <Button variant="default" className="action-primary" disabled={locked}
        onClick={() => onAction({ kind: shouldResume ? 'resume' : 'switch' })}>
        {shouldResume ? <Play size={14} /> : <ArrowLeftRight size={14} />}
        {shouldResume ? '恢复服务' : '触发轮换'}
      </Button>}
    </>} />

    <div className="overview-flow">
      {stoppedKmNodes.length > 0 && <Notice tone="rose" action={<Button size="sm" variant="ghost" onClick={onNodes}>排查 <ArrowRight size={14} /></Button>}>
        <strong>常规停机计费风险</strong> · {stoppedKmNodes.map(n => nodeName(n)).join('、')} 未进入节省停机
      </Notice>}
      {recyclingNodes.length > 0 && <Notice tone="amber" action={<Button size="sm" variant="ghost" onClick={() => onNode(recyclingNodes[0].key)}>详情 <ArrowRight size={14} /></Button>}>
        <strong>抢占式实例回收预警</strong> · {recyclingNodes.map(n => nodeName(n)).join('、')}
      </Notice>}

      {moving && deadlines.map(node => <QuotaDeadline key={node.key} node={node} now={now} stale={stale} />)}
      {moving ? <TransitionSummary snapshot={snapshot} stale={stale} now={now} onStatus={onStatus} onUsage={onUsage} /> : duty && incident ?
        <Incident node={duty} now={now} reachable={probe?.ok} candidates={candidates.length} onNode={onNode} onNodes={onNodes} onUsage={onUsage} /> :
        <section className="duty-panel" aria-label="当前当班节点">
          {dutyDeadline && !breaker && <div className="duty-deadline"><QuotaDeadline node={dutyDeadline} now={now} stale={stale} /></div>}
          <div className="duty-main">
            <div className="duty-top-meta">
              <span className="data-label">{stale ? '上次当班' : '当前当班'}</span>
            </div>
            {duty && !breaker ? <h2><button type="button" onClick={() => onNode(duty.key)}>
              <span>{nodeName(duty)}</span>
            </button></h2> : <h2>{breaker ? '全局保护停机' : '暂无当班节点'}</h2>}
            {duty && !breaker ? <div className="duty-signals-stack">
              <span className="probe-summary" data-tone={probe?.ok ? 'emerald' : 'slate'}>
                <span className="signal-dot" aria-hidden="true" />
                <strong>{probe ? 'TCP 端口可达' : 'TCP 探测未知'}</strong>
                {probe && <time className="mono-meta" dateTime={probe.checked_at} title={formatDateTime(probe.checked_at)}>· {formatCompactStamp(probe.checked_at, true)} 探测</time>}
              </span>
              {(duty.region || duty.eip) && <span className="duty-endpoint mono-meta">
                {[duty.region, duty.eip ? duty.eip + (duty.service_port ? ':' + duty.service_port : '') : ''].filter(Boolean).join(' · ')}
              </span>}
            </div> : !breaker && snapshot.state !== 'STEADY' && <p className="duty-context">{meta.label}</p>}
            {duty && !breaker && snapshot.state === 'DEGRADED_MULTI' && <p className="duty-context text-warn">{meta.label}</p>}
          </div>
          {duty && !breaker && <div className="duty-readings">
            <CdtReading node={duty} stale={stale} />
            <DutySubmetrics node={duty} billingEnabled={auth.billing_enabled} />
          </div>}
        </section>}

      <div className="overview-grid">
        <Panel className="overview-card">
          <div className="overview-card-head">
            <h2>节点池</h2>
            <Button variant="ghost" size="sm" onClick={onNodes}>全部节点 <ArrowRight size={13.5} /></Button>
          </div>
          {fleet.length ? <ul className="overview-fleet-list">
            {fleet.map(node => {
              const isDuty = !stale && snapshot.duty === node.key
              const obs = getObsStatusMeta(node.status)
              const amount = node.traffic_current_month === false ? null : node.traffic_gb
              const limit = node.traffic_threshold_gb
              const isStandby = node.status === 'STOPPED_SC'
              const reason = node.eligibility_reasons[0]
              const isBlocked = Boolean(reason && /阈值|超限|账单|欠费|停机/.test(reason))
              return <li key={node.key}>
                <button type="button" className="fleet-mini-row" onClick={() => onNode(node.key)}>
                  <div className="fleet-mini-id">
                    <span className="fleet-mini-name">{nodeName(node)}</span>
                    <span className="mono-meta fleet-mini-region">{node.region || node.key}</span>
                  </div>
                  <span className="node-state" data-tone={obs.tone} data-standby={isStandby || undefined}>
                    <i className="signal-dot" aria-hidden="true" />{isDuty && node.status === 'RUNNING' ? '当班' : obs.label}
                  </span>
                  <span className="fleet-mini-elig">
                    {isDuty ? <span className="quiet" aria-label="当前当班">—</span>
                      : stale ? '待确认'
                      : reason ? <span className={isBlocked ? 'node-capped' : 'node-restriction'}>{compactReason(node, reason)}</span>
                      : <span className="eligible">可接管</span>}
                  </span>
                  <div className="fleet-mini-cdt-col">
                    <NodeCdtMeter value={amount} limit={limit} standby={isStandby} />
                  </div>
                </button>
              </li>
            })}
          </ul> : <Empty text="暂无受管节点" />}
          <div className="overview-card-footer">
            <span className="overview-card-footer-meta mono-meta">
              <strong className="overview-footer-lead">{snapshot.accounts.length} 节点</strong>
              <span aria-hidden="true">·</span>
              <span className="overview-footer-elig">{stale ? `上次 ${candidates.length} 节点可接管` : `${candidates.length} 节点可接管`}</span>
              {strategy && <><span aria-hidden="true">·</span><span>{strategy}</span></>}
            </span>
            <span className="mono-meta">
              合计 <b>{formatNumber(totalFleetTraffic, 1)} GB</b>
              {billingSummary && <> · <b>{formatUsd(billingSummary.amount)}</b>{billingSummary.partial ? ' 部分' : ''}</>}
            </span>
          </div>
        </Panel>

        <Panel className="overview-card">
          <div className="overview-card-head">
            <h2>近期调度</h2>
            <Button variant="ghost" size="sm" onClick={onActivity}>全部活动 <ArrowRight size={13.5} /></Button>
          </div>
          {events.length ? <ul className="overview-event-list">{events.map((event, index) =>
            <li key={event.id ?? index}>
              <div className="overview-event-top">
                <EventKind kind={event.kind} />
                <EventTime iso={event.ts} date />
              </div>
              <p>{event.message}</p>
            </li>)}</ul>
            : <Empty text="暂无调度活动" />}
        </Panel>
      </div>
    </div>
  </>
}

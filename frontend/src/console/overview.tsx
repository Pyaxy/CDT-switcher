import { ArrowLeftRight, ArrowRight, Play, ShieldAlert } from 'lucide-react'
import type { AccountStatus, AuthMeResponse, StatusResponse } from '@/types/api'
import { Button } from '@/components/ui/button'
import { formatCountdown, formatDateTime, formatGb, formatNumber, formatUsd, getGlobalStateMeta, parseIsoMs } from '@/utils/format'
import { PoolQuotaBar } from './pool-quota-bar'
import { TransitionSummary } from './scheduler-status'
import { Empty, EventKind, EventTime, formatCompactStamp, Notice, PageHeader } from './shared'
import { ActivityFeed, MetricStrip, Section, SectionRule } from './primitives'
import type { MetricStripItem } from './primitives'
import { nextCandidates, nodeName, probeOf } from './state'

export type Operation = 'switch' | 'resume' | 'breaker'
export interface OperationRequest { kind: Operation; target?: string }

function DutyMetricsStrip({ node, stale, billingEnabled, publicMode = false }: { node: AccountStatus; stale: boolean; billingEnabled: boolean; publicMode?: boolean }) {
  const cdtAmount = node.traffic_current_month === false ? null : node.traffic_gb
  const limit = node.traffic_threshold_gb
  const rt = node.realtime_traffic
  const rtAmount = rt?.gb != null && (!rt.stale || (limit > 0 && rt.gb >= limit)) ? Math.max(0, rt.gb) : null
  const cdtFresh = !stale && !node.traffic_stale && cdtAmount != null
  const freshCdtAmount = cdtFresh ? Math.max(0, cdtAmount) : null
  const effectiveAmount = freshCdtAmount != null && rtAmount != null
    ? Math.max(freshCdtAmount, rtAmount)
    : (freshCdtAmount ?? rtAmount)
  const rtDominates = rtAmount != null && (freshCdtAmount == null || rtAmount > freshCdtAmount)
  const effectiveFresh = !stale && effectiveAmount != null
  const exceeded = effectiveFresh && limit > 0 && effectiveAmount != null && effectiveAmount >= limit
  const high = !exceeded && effectiveFresh && limit > 0 && effectiveAmount != null && (effectiveAmount / limit) * 100 >= 85

  const rtLimit = node.runtime_limit_hours
  const rtHigh = rtLimit > 0 && node.runtime_hours >= rtLimit

  const bill = node.billing
  const billLimit = bill?.threshold_usd
  const billLimitText = billLimit != null
    ? ' / ' + formatUsd(billLimit, bill?.currency ?? undefined).replace(/\.00$/, '')
    : ''
  const billHigh = billLimit != null && bill?.amount != null && bill.amount >= billLimit

  const cdtNote = rtDominates
    ? <span className={exceeded ? 'text-danger' : 'text-warn'}>
        {(!publicMode && rt?.provider) || '实时'} {formatGb(rtAmount, 1)}{cdtAmount == null ? '（CDT 暂无采样）' : ''}
      </span>
    : (!stale && node.traffic_current_month === false)
      ? '本月暂无采样'
      : node.traffic_stale ? <span className="text-warn">采样已过期</span> : undefined

  const items: MetricStripItem[] = [
    {
      key: 'cdt',
      label: '本月 CDT',
      value: formatNumber(cdtAmount, 1),
      suffix: limit > 0 ? '/ ' + formatNumber(limit, Number.isInteger(limit) ? 0 : 1) + ' GB' : 'GB',
      meta: effectiveFresh && limit > 0 && effectiveAmount != null
        ? '· ' + (effectiveAmount < limit ? '余 ' + formatGb(limit - effectiveAmount, 1) : '已达阈值')
        : undefined,
      note: cdtNote,
      tone: exceeded ? 'danger' : high ? 'warn' : 'default',
    },
    {
      key: 'runtime',
      label: '本月运行',
      value: formatNumber(node.runtime_hours, 1),
      suffix: rtLimit > 0 ? '/ ' + formatNumber(rtLimit, Number.isInteger(rtLimit) ? 0 : 1) + ' h' : 'h',
      tone: rtHigh ? 'danger' : 'default',
    },
    ...(billingEnabled ? [{
      key: 'billing',
      label: '本月账单',
      value: formatUsd(bill?.amount, bill?.currency ?? undefined),
      suffix: billLimitText || undefined,
      tone: (billHigh ? 'danger' : 'default') as MetricStripItem['tone'],
    }] : []),
  ]

  return <MetricStrip items={items} density="compact" />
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

function Incident({ node, now, reachable, candidates, publicMode, onNode, onNodes, onUsage }: {
  node: AccountStatus; now: number; reachable?: boolean; candidates: number; publicMode?: boolean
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
          {publicMode
            ? <span className="incident-node">{nodeName(node)}</span>
            : <button type="button" className="incident-node" onClick={() => onNode(node.key)}>{nodeName(node)}</button>}
          {deadline != null && <span className="incident-signal" data-tone={reachable === false ? 'rose' : reachable ? 'emerald' : 'slate'}>
            {reachable === false ? 'TCP 端口不可达' : reachable ? 'TCP 端口可达' : 'TCP 探测未知'}
          </span>}
          {candidates > 0
            ? publicMode
              ? <span>{candidates} 节点可接管</span>
              : <button type="button" className="reserve-link" onClick={onNodes}>{candidates} 节点可接管 <ArrowRight size={14} /></button>
            : <span>无可接管节点</span>}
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

export function Overview({ snapshot, auth, publicMode = false, locked, breakerLocked, stale, now, onAction, onNode, onStatus, onNodes, onUsage, onActivity }: {
  snapshot: StatusResponse; auth: AuthMeResponse; publicMode?: boolean; locked: boolean; breakerLocked: boolean; stale: boolean; now: number
  onAction: (request: OperationRequest) => void; onNode: (key: string) => void; onStatus: () => void; onNodes: () => void
  onUsage: () => void; onActivity: () => void
}) {
  const duty = snapshot.accounts.find(node => node.key === snapshot.duty)
  const candidates = nextCandidates(snapshot)
  const moving = snapshot.state === 'TRANSITION' || Boolean(snapshot.transition?.step)
  const breaking = Boolean(snapshot.transition?.breaker)
  const breaker = snapshot.state === 'BREAKER'
  const degradedZero = snapshot.state === 'DEGRADED_ZERO'
  const shouldResume = breaker || degradedZero
  const probe = probeOf(duty, now, snapshot.stale_after_sec || 180, stale)
  const meta = getGlobalStateMeta(snapshot.state)
  const deadlines = snapshot.accounts.filter(node => node.quota_grace_until && (node.key === duty?.key || node.key === snapshot.transition?.from))
  const dutyDeadline = deadlines.find(node => node.key === duty?.key)
  const incident = Boolean(duty && !stale && !breaker && (dutyDeadline || probe?.ok === false))
  const stoppedKmNodes = publicMode ? [] : snapshot.accounts.filter(node => node.status === 'STOPPED_KM')
  const recyclingNodes = publicMode ? [] : snapshot.accounts.filter(node => node.lock_recycling)
  const events = publicMode ? [] : snapshot.events.slice(0, 4)
  const billingEnabled = !publicMode && auth.billing_enabled

  const showBreakerBtn = !publicMode && !breaker && !breaking
  const showPrimaryBtn = !publicMode && !moving && (shouldResume || stale || candidates.length > 0)

  return <>
    <PageHeader title="总览" controls={(showBreakerBtn || showPrimaryBtn) && <>
      {showBreakerBtn && <Button variant="outline" className="action-danger-fuse" disabled={breakerLocked}
        onClick={() => onAction({ kind: 'breaker' })}>
        <ShieldAlert size={14} />保护停机
      </Button>}
      {showPrimaryBtn && <Button variant="default" className="action-primary" disabled={locked}
        onClick={() => onAction({ kind: shouldResume ? 'resume' : 'switch' })}>
        {shouldResume ? <Play size={14} /> : <ArrowLeftRight size={14} />}
        {shouldResume ? '恢复服务' : '触发轮换'}
      </Button>}
    </>} />

    <div className="overview-flow">
      {(stoppedKmNodes.length > 0 || recyclingNodes.length > 0) && <div className="section-banner" style={{ display: 'grid', gap: 10 }}>
        {stoppedKmNodes.length > 0 && <Notice tone="rose" action={<Button size="sm" variant="ghost" onClick={onNodes}>排查 <ArrowRight size={14} /></Button>}>
          <strong>常规停机计费风险</strong> · {stoppedKmNodes.map(n => nodeName(n)).join('、')} 未进入节省停机
        </Notice>}
        {recyclingNodes.length > 0 && <Notice tone="amber" action={<Button size="sm" variant="ghost" onClick={() => onNode(recyclingNodes[0].key)}>详情 <ArrowRight size={14} /></Button>}>
          <strong>抢占式实例回收预警</strong> · {recyclingNodes.map(n => nodeName(n)).join('、')}
        </Notice>}
      </div>}

      {/* Tier 1 (Top): Active Duty Horizontal Telemetry Strip (or Necessary Alert/Handover Banner) */}
      {moving && deadlines.map(node => <div key={node.key} className="section-banner"><QuotaDeadline node={node} now={now} stale={stale} /></div>)}
      {moving && <TransitionSummary snapshot={snapshot} stale={stale} now={now} onStatus={onStatus} onUsage={onUsage} />}
      {!moving && duty && incident && <Incident node={duty} now={now} reachable={probe?.ok} candidates={candidates.length} publicMode={publicMode} onNode={onNode} onNodes={onNodes} onUsage={onUsage} />}

      {!moving && !(duty && incident) && <section className="duty-strip" aria-label="当前当班节点">
        {dutyDeadline && !breaker && <div className="duty-deadline"><QuotaDeadline node={dutyDeadline} now={now} stale={stale} /></div>}
        <div className="duty-strip-identity">
          <div className="duty-strip-eyebrow">
            <span className="data-label">{stale ? '上次当班' : '当前当班'}</span>
            {duty && !breaker && <>
              <span aria-hidden="true">·</span>
              <span className="probe-summary" data-tone={probe?.ok ? 'emerald' : 'slate'}>
                <span className="signal-dot" aria-hidden="true" />
                <strong>{probe ? 'TCP 端口可达' : 'TCP 探测未知'}</strong>
                {probe && <time className="mono-meta" dateTime={probe.checked_at} title={formatDateTime(probe.checked_at)}>· {formatCompactStamp(probe.checked_at)} 探测</time>}
              </span>
            </>}
          </div>
          <div className="duty-strip-heading">
            {duty && !breaker
              ? publicMode
                ? <h2><span>{nodeName(duty)}</span></h2>
                : <h2><button type="button" onClick={() => onNode(duty.key)}>
                    <span>{nodeName(duty)}</span>
                  </button></h2>
              : <h2>{breaker ? '全局保护停机' : '暂无当班节点'}</h2>}
            {duty && !breaker && (duty.region || duty.eip) && <span className="duty-endpoint mono-meta">
              {[duty.region, duty.eip ? duty.eip + (!publicMode && duty.service_port ? ':' + duty.service_port : '') : ''].filter(Boolean).join(' · ')}
            </span>}
            {!breaker && !duty && snapshot.state !== 'STEADY' && <span className="duty-context">{meta.label}</span>}
            {duty && !breaker && snapshot.state === 'DEGRADED_MULTI' && <span className="duty-context text-warn">{meta.label}</span>}
          </div>
        </div>
        {duty && !breaker && <DutyMetricsStrip node={duty} stale={stale} billingEnabled={billingEnabled} publicMode={publicMode} />}
      </section>}

      <SectionRule />

      {/* Tier 2 (Middle): Full-Pool Seamless CDT Quota Bar (Cardless, Total Protection Ceiling, No Triangle Pointer) */}
      <PoolQuotaBar
        snapshot={snapshot}
        billingEnabled={billingEnabled}
        publicMode={publicMode}
        stale={stale}
        now={now}
        onNode={onNode}
        onNodes={onNodes}
      />

      {!publicMode && <>
        <SectionRule />

        {/* Tier 3 (Bottom): Borderless Recent Activity Feed */}
        <Section
          title="近期调度"
          headerRule="row"
          ariaLabel="近期调度"
          action={<Button variant="ghost" size="sm" onClick={onActivity}>全部活动 <ArrowRight size={13.5} /></Button>}
        >
          {events.length ? <ActivityFeed items={events.map((event, index) => ({
            key: event.id ?? index,
            kind: <EventKind kind={event.kind} />,
            timestamp: <EventTime iso={event.ts} date />,
            message: event.message,
          }))} /> : <Empty text="暂无调度活动" />}
        </Section>
      </>}
    </div>
  </>
}

import { useEffect, useRef, useState } from 'react'
import { ArrowLeftRight, ArrowRight, RefreshCw, Search } from 'lucide-react'
import { toast } from 'sonner'
import { api, ApiError } from '@/api/client'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { Table, TableBody, TableCell, TableFooter, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import type { AccountStatus, AuthMeResponse, StatusResponse } from '@/types/api'
import { formatGb, formatNumber, formatUsd, getObsStatusMeta } from '@/utils/format'
import { Empty, formatCompactStamp, NodeCdtMeter, Notice, PageHeader, Segmented } from './shared'
import { KeyValueGrid, Section } from './primitives'
import { eligibilityReason, messageOf, nodeName, probeOf } from './state'
import { useLastPresent } from './motion'
import { QuotaDeadline } from './overview'

function NodeState({ node, current }: { node: AccountStatus; current: boolean }) {
  const state = getObsStatusMeta(node.status)
  const isStandby = node.status === 'STOPPED_SC'
  return <span className="node-state" data-tone={state.tone} data-standby={isStandby || undefined}>
    <i className="signal-dot" aria-hidden="true" />{current && node.status === 'RUNNING' ? '当班' : state.label}
  </span>
}

function Eligibility({ node, stale, duty }: { node: AccountStatus; stale: boolean; duty: boolean }) {
  const reason = node.eligibility_reasons[0]
  if (stale) return <span className="quiet">待确认</span>
  if (duty) return <span className="quiet" aria-label="当前当班">—</span>
  if (!reason) return <span className="eligible">可接管</span>
  const label = reason === '本月流量已达阈值' ? '已达阈值' : eligibilityReason(node, reason)
  const isCapped = /阈值|超限|账单|欠费|停机/.test(reason)
  return <span className={isCapped ? 'node-capped' : 'node-restriction'}>{label}</span>
}

export function Nodes({ snapshot, auth, locked, stale, onDetail, onSwitch }: {
  snapshot: StatusResponse; auth: AuthMeResponse; locked: boolean; stale: boolean
  onDetail: (key: string, anchor: HTMLButtonElement) => void
  onSwitch: (key: string) => void
}) {
  const [filter, setFilter] = useState<'all' | 'eligible'>('all')
  const [search, setSearch] = useState('')
  const [searchOpen, setSearchOpen] = useState(false)
  const searchInput = useRef<HTMLInputElement>(null)
  const searchButton = useRef<HTMLButtonElement>(null)
  useEffect(() => { if (searchOpen) searchInput.current?.focus() }, [searchOpen])

  const needle = search.trim().toLowerCase()
  const multiple = snapshot.accounts.length > 1
  const showSearch = snapshot.accounts.length > 6
  const eligibleCount = snapshot.accounts.filter(node => !stale && node.key !== snapshot.duty && !node.eligibility_reasons.length).length
  const filterOptions = [
    ['all', `全部 ${snapshot.accounts.length}`],
    ['eligible', `可接管 ${eligibleCount}`],
  ] as const
  const breaker = snapshot.state === 'BREAKER'
  const showBilling = auth.billing_enabled
  const showActions = !auth.read_only
  const stoppedKmNodes = snapshot.accounts.filter(node => node.status === 'STOPPED_KM')

  const rows = [...snapshot.accounts].sort((a, b) =>
    Number(b.key === snapshot.duty) - Number(a.key === snapshot.duty) || (a.priority ?? 100) - (b.priority ?? 100)).filter(node => {
    if (multiple && filter === 'eligible' && (stale || node.key === snapshot.duty || node.eligibility_reasons.length)) return false
    return !needle || [node.key, node.name, node.region, node.eip, node.instance_id].some(value => value?.toLowerCase().includes(needle))
  })

  const showFooter = filter === 'all' && !needle && rows.length > 0
  const totalTraffic = rows.reduce((sum, node) => sum + (node.traffic_current_month === false || node.traffic_gb == null ? 0 : node.traffic_gb), 0)
  const totalTrafficLimit = rows.reduce((sum, node) => sum + (node.traffic_threshold_gb > 0 ? node.traffic_threshold_gb : 0), 0)
  const totalRuntime = rows.reduce((sum, node) => sum + (typeof node.runtime_hours === 'number' ? node.runtime_hours : 0), 0)
  const totalRuntimeLimit = rows.every(node => node.runtime_limit_hours > 0)
    ? rows.reduce((sum, node) => sum + node.runtime_limit_hours, 0)
    : 0
  const billAmounts = rows.map(node => node.billing?.amount).filter((v): v is number => typeof v === 'number' && Number.isFinite(v))
  const totalBill = billAmounts.length ? billAmounts.reduce((a, b) => a + b, 0) : null
  const billLimits = rows.map(node => node.billing?.threshold_usd).filter((v): v is number => typeof v === 'number' && Number.isFinite(v))
  const totalBillLimit = billLimits.length === rows.length && rows.length > 0 ? billLimits.reduce((a, b) => a + b, 0) : null

  return <>
    <PageHeader title="节点" />

    {stoppedKmNodes.length > 0 && <div className="section-banner"><Notice tone="rose">
      <strong>常规停机计费风险</strong> · {stoppedKmNodes.map(n => nodeName(n)).join('、')} 处于常规停机（KeepCharging），请立即核查
    </Notice></div>}

    <Section className="fleet-table">
      {multiple && <div className="table-tools">
        <Segmented value={filter} label="节点筛选" options={filterOptions} onChange={setFilter} />
        {showSearch && (searchOpen ? <label className="search-control"><Search size={15} aria-hidden="true" />
          <Input ref={searchInput} aria-label="搜索节点" placeholder="搜索节点或区域" value={search} onChange={event => setSearch(event.target.value)}
            onKeyDown={event => {
              if (event.key !== 'Escape') return
              setSearch('')
              setSearchOpen(false)
              requestAnimationFrame(() => searchButton.current?.focus())
            }} />
        </label> : <Button ref={searchButton} variant="outline" size="icon" className="nodes-search-btn" aria-label="搜索节点" title="搜索节点" onClick={() => setSearchOpen(true)}><Search size={15} /></Button>)}
      </div>}
      <Table role="table" aria-label="节点" className="nodes-grid-table">
        <colgroup>
          <col style={{ width: showBilling ? '23%' : '26%' }} />
          <col style={{ width: showBilling ? '12%' : '13%' }} />
          <col style={{ width: showBilling ? '13%' : '15%' }} />
          <col style={{ width: showBilling ? '19%' : '22%' }} />
          <col style={{ width: showBilling ? '13%' : '15%' }} />
          {showBilling && <col style={{ width: '12%' }} />}
          {showActions && <col style={{ width: showBilling ? '8%' : '9%' }} />}
        </colgroup>
        <TableHeader role="rowgroup"><TableRow role="row">
          <TableHead role="columnheader">节点</TableHead>
          <TableHead role="columnheader">实例状态</TableHead>
          <TableHead role="columnheader">接管资格</TableHead>
          <TableHead role="columnheader" className="col-num">本月 CDT</TableHead>
          <TableHead role="columnheader" className="col-num">本月运行</TableHead>
          {showBilling && <TableHead role="columnheader" className="col-num">本月账单</TableHead>}
          {showActions && <TableHead role="columnheader" className="col-num">操作</TableHead>}
        </TableRow></TableHeader>
        <TableBody role="rowgroup">{rows.map(node => {
          const isDuty = !stale && snapshot.duty === node.key
          const isStandby = node.status === 'STOPPED_SC'
          const canSwitch = !locked && !breaker && !isDuty && !stale && node.eligibility_reasons.length === 0
          const realtimeHint = auth.realtime_traffic_enabled && node.realtime_traffic?.gb != null
            ? `${node.realtime_traffic.provider || '实时'} ${formatGb(node.realtime_traffic.gb, 1)}`
            : undefined
          const billThreshold = node.billing?.threshold_usd
          const billLimitText = billThreshold != null
            ? ' / ' + formatUsd(billThreshold, node.billing?.currency ?? undefined).replace(/\.00$/, '')
            : ''
          const runtimeHigh = node.runtime_limit_hours > 0 && node.runtime_hours >= node.runtime_limit_hours
          const endpointMeta = [node.region, node.eip ? node.eip + (node.service_port ? ':' + node.service_port : '') : ''].filter(Boolean).join(' · ')
          return <TableRow key={node.key} role="row" data-duty={isDuty || undefined}>
            <TableCell role="cell" data-field="name">
              <button type="button" className="fleet-node" onClick={event => onDetail(node.key, event.currentTarget)}>
                <span>{nodeName(node)}</span>
              </button>
              {endpointMeta && <small className="mono-meta">{endpointMeta}</small>}
            </TableCell>
            <TableCell role="cell" data-field="state">
              <NodeState node={node} current={isDuty} />
              {node.lock_recycling && <small className="text-warn">回收预警</small>}
            </TableCell>
            <TableCell role="cell" data-field="eligible">
              <span className="mobile-cell-label" aria-hidden="true">接管资格</span>
              <Eligibility node={node} stale={stale} duty={snapshot.duty === node.key} />
            </TableCell>
            <TableCell role="cell" data-field="traffic" className="col-num">
              <span className="mobile-cell-label" aria-hidden="true">CDT 流量</span>
              <NodeCdtMeter value={node.traffic_current_month === false ? null : node.traffic_gb} limit={node.traffic_threshold_gb} standby={isStandby} title={realtimeHint} />
              {node.traffic_current_month === false ? <small>本月暂无采样</small>
                : node.traffic_stale ? <small className="text-warn">采样已过期</small> : null}
            </TableCell>
            <TableCell role="cell" data-field="runtime" className="col-num">
              <span className="mobile-cell-label" aria-hidden="true">运行时长</span>
              <span className="table-reading">
                <strong className={runtimeHigh ? 'text-danger' : undefined}>{formatNumber(node.runtime_hours, 1)}</strong>
                <span> {node.runtime_limit_hours > 0 ? '/ ' + formatNumber(node.runtime_limit_hours, 0) + ' ' : ''}h</span>
              </span>
            </TableCell>
            {showBilling && <TableCell role="cell" data-field="billing" className="col-num">
              <span className="mobile-cell-label" aria-hidden="true">本月账单</span>
              <span className="table-reading">
                <strong>{formatUsd(node.billing?.amount, node.billing?.currency ?? undefined)}</strong>
                {billLimitText && <span>{billLimitText}</span>}
              </span>
            </TableCell>}
            {showActions && <TableCell role="cell" data-field="action" className="col-num">
              {canSwitch ? <Button variant="outline" size="sm" className="action-row-inline" onClick={() => onSwitch(node.key)}>切换</Button>
                : <span className="quiet" aria-label={isDuty ? '当前当班' : '不可切换'}>—</span>}
            </TableCell>}
          </TableRow>
        })}</TableBody>
        {showFooter && <TableFooter className="fleet-summary-footer">
          <TableRow role="row">
            <TableCell role="cell">
              <span className="fleet-summary-label">集群合计</span>
              <span className="fleet-summary-count mono-meta">· {rows.length} 节点</span>
            </TableCell>
            <TableCell role="cell" />
            <TableCell role="cell">
              <span className={eligibleCount > 0 && !stale ? 'eligible' : 'quiet'}>
                {stale ? '待确认' : `${eligibleCount} 节点可接管`}
              </span>
            </TableCell>
            <TableCell role="cell" className="col-num">
              <span className="table-reading">
                <strong>{formatNumber(totalTraffic, 1)}</strong>
                {totalTrafficLimit > 0 && <span> / {formatNumber(totalTrafficLimit, 0)} GB</span>}
              </span>
            </TableCell>
            <TableCell role="cell" className="col-num">
              <span className="table-reading">
                <strong>{formatNumber(totalRuntime, 1)}</strong>
                <span>{totalRuntimeLimit > 0 ? ' / ' + formatNumber(totalRuntimeLimit, 0) + ' h' : ' h'}</span>
              </span>
            </TableCell>
            {showBilling && <TableCell role="cell" className="col-num">
              <span className="table-reading">
                <strong>{formatUsd(totalBill)}</strong>
                {totalBillLimit != null && <span>{' / ' + formatUsd(totalBillLimit).replace(/\.00$/, '')}</span>}
              </span>
            </TableCell>}
            {showActions && <TableCell role="cell" className="col-num" />}
          </TableRow>
        </TableFooter>}
      </Table>
      {!rows.length && <Empty text={snapshot.accounts.length ? '没有符合条件的节点' : '暂无节点'} />}
    </Section>
  </>
}

function normalizeProducts(raw: NonNullable<AccountStatus['billing']>['products']): { rows: Array<{ label: string; value: string }>; rawText?: string } {
  if (!raw) return { rows: [] }
  let parsed: unknown = raw
  if (typeof raw === 'string') {
    const trimmed = raw.trim()
    if (!trimmed) return { rows: [] }
    if (trimmed.startsWith('[') || trimmed.startsWith('{')) {
      try { parsed = JSON.parse(trimmed) } catch { return { rows: [], rawText: trimmed } }
    } else {
      return { rows: [], rawText: trimmed }
    }
  }
  if (Array.isArray(parsed)) {
    return {
      rows: parsed.map((item, idx) => {
        if (item && typeof item === 'object') {
          const rec = item as Record<string, unknown>
          const label = String(rec.product ?? rec.ProductName ?? rec.name ?? rec.code ?? `项目 #${idx + 1}`)
          const amt = rec.amount ?? rec.PretaxAmount ?? rec.cost ?? rec.usd ?? rec.value
          const value = amt != null ? (typeof amt === 'number' ? formatUsd(amt) : String(amt)) : JSON.stringify(rec)
          return { label, value }
        }
        return { label: `项目 #${idx + 1}`, value: String(item) }
      }),
    }
  }
  if (parsed && typeof parsed === 'object') {
    return {
      rows: Object.entries(parsed as Record<string, unknown>).map(([label, val]) => ({
        label,
        value: typeof val === 'number' ? formatUsd(val) : String(val ?? '—'),
      })),
    }
  }
  return { rows: [], rawText: String(parsed) }
}

function BillingProducts({ products }: { products: NonNullable<AccountStatus['billing']>['products'] }) {
  const { rows, rawText } = normalizeProducts(products)
  if (!rows.length && !rawText) return null
  if (rawText) return <pre className="bill-products">{rawText}</pre>
  return <KeyValueGrid
    columns={1}
    compact
    className="bill-products"
    items={rows.map((row, index) => ({ key: row.label + index, label: row.label, value: row.value }))}
  />
}

function Fact({ name, value, mono = false }: { name: string; value: string | number | null | undefined; mono?: boolean }) {
  return <div><dt>{name}</dt><dd className={mono ? 'mono-meta' : undefined}>{value ?? '—'}</dd></div>
}

function NodeDetails({ node, current, auth, locked, breaker, stale, maxAge, now, refresh, onSwitch, onUsage }: {
  node: AccountStatus; current: boolean; auth: AuthMeResponse; locked: boolean; breaker: boolean; stale: boolean
  maxAge: number; now: number; refresh: () => void; onSwitch: (key: string) => void; onUsage: (key: string) => void
}) {
  const [refreshing, setRefreshing] = useState(false)
  const bill = node.billing
  const realtime = node.realtime_traffic
  const reasons = node.eligibility_reasons
  const probe = probeOf(node, now, maxAge, stale)
  async function billRefresh() {
    if (refreshing || locked) return
    setRefreshing(true)
    try {
      const result = await api.actionRefreshBilling(node.key)
      if (!result.ok) throw new Error(result.error || result.message || '账单刷新失败')
      toast.success('账单查询已提交')
      refresh()
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 401)) toast.error(messageOf(error))
    }
    finally { setRefreshing(false) }
  }

  return <div className="detail-content node-inspector">
    {(node.quota_grace_until || node.status === 'STOPPED_KM' || node.lock_recycling) && <section className="inspector-deadline">
      {node.status === 'STOPPED_KM' && <Notice tone="rose"><strong>常规停机计费风险</strong> · 实例未进入节省停机，可能持续产生计算费用</Notice>}
      {node.lock_recycling && <Notice tone="amber"><strong>抢占式回收预警</strong> · 已收到阿里云 LockReason=Recycling 通知</Notice>}
      {node.quota_grace_until && <QuotaDeadline node={node} now={now} stale={stale} />}
    </section>}
    <section>
      <h3>连接与接管</h3>
      <dl className="detail-facts">
        <Fact name="实例观测" value={formatCompactStamp(node.observed_at)} mono />
        <div>
          <dt>TCP 探测</dt>
          <dd>
            <span className="probe-summary" data-tone={probe?.ok ? 'emerald' : probe?.ok === false ? 'rose' : 'slate'}>
              <span className="signal-dot" aria-hidden="true" />
              <span>{probe ? (probe.ok ? '端口可达' : '端口不可达') : '未知'}</span>
              {probe && <time className="mono-meta" dateTime={probe.checked_at}>· {formatCompactStamp(probe.checked_at)}</time>}
            </span>
          </dd>
        </div>
        {node.eip && <Fact name="公网地址" value={node.eip + (node.service_port ? ':' + node.service_port : '')} mono />}
        {node.eip_bound != null && <Fact name="公网 IP" value={node.eip_bound ? '已绑定' : '未绑定'} />}
        {node.duty_on != null && <Fact name="ECS 当班标签" value={node.duty_on ? 'duty=on' : '未标记'} mono />}
        <Fact name="接管资格" value={stale ? '待确认' : current ? '当前当班' : reasons.length ? '不可接管' : '可接管'} />
      </dl>
      {!!reasons.length && <ul className="reason-list">{reasons.map(reason => <li key={reason}>{eligibilityReason(node, reason)}</li>)}</ul>}
    </section>
    <section>
      <div className="detail-section-head"><h3>本月用量</h3><Button variant="ghost" size="sm" onClick={() => onUsage(node.key)}>用量曲线 <ArrowRight size={14} /></Button></div>
      <dl className="detail-facts">
        <Fact name="CDT 流量" value={node.traffic_current_month === false ? '本月暂无采样' : formatNumber(node.traffic_gb, 1) +
          (node.traffic_threshold_gb > 0 ? ' / ' + formatNumber(node.traffic_threshold_gb, Number.isInteger(node.traffic_threshold_gb) ? 0 : 1) : '') + ' GB'} mono />
        <Fact name="CDT 采样" value={formatCompactStamp(node.traffic_updated_at) + (node.traffic_stale ? ' · 已过期' : '')} mono />
        {auth.realtime_traffic_enabled && <>
          <Fact name={`实时流量${realtime?.provider ? '（' + realtime.provider + '）' : ''}`} value={formatGb(realtime?.gb, 1)} mono />
          <Fact name="实时流量采样" value={formatCompactStamp(realtime?.updated_at) + (realtime?.stale ? ' · 已过期' : '')} mono />
        </>}
        <Fact name="运行时长" value={formatNumber(node.runtime_hours, 1) + (node.runtime_limit_hours > 0 ? ' / ' + formatNumber(node.runtime_limit_hours, Number.isInteger(node.runtime_limit_hours) ? 0 : 1) : '') + ' h'} mono />
      </dl>
      {node.traffic_error && <Notice tone="amber">{node.traffic_error}</Notice>}
      {auth.realtime_traffic_enabled && realtime?.error && <Notice tone="amber">{realtime.error}</Notice>}
    </section>
    {auth.billing_enabled && <section>
      <div className="detail-section-head"><h3>月度账单</h3><Button variant="outline" size="sm" className="action-secondary" disabled={locked || refreshing} onClick={billRefresh}><RefreshCw size={13} />刷新账单</Button></div>
      <dl className="detail-facts">
        <Fact name="当前账单" value={formatUsd(bill?.amount, bill?.currency ?? undefined) + (bill?.threshold_usd != null ? ' / ' + formatUsd(bill.threshold_usd).replace(/\.00$/, '') : '')} mono />
        <Fact name="最近查询" value={formatCompactStamp(bill?.queried_at)} mono />
        {bill?.highwater != null && bill.highwater !== bill.amount && <Fact name="已观测峰值" value={formatUsd(bill.highwater, bill.currency ?? undefined)} mono />}
      </dl>
      {bill?.summary && <p className="bill-summary">{bill.summary}</p>}
      {bill?.error && <Notice tone="amber">{bill.error}</Notice>}
      <BillingProducts products={bill?.products} />
    </section>}
    <section><h3>实例</h3><dl className="detail-facts">
      <Fact name="实例 ID" value={node.instance_id} mono /><Fact name="接管优先级" value={node.priority} mono />
    </dl></section>
    {!current && !stale && !auth.read_only && <div className="detail-footer">
      <Button variant="default" className="action-primary" disabled={locked || breaker || reasons.length > 0} onClick={() => onSwitch(node.key)}><ArrowLeftRight size={14} />切换到此节点</Button>
      {breaker && <span>全局保护停机中</span>}
    </div>}
  </div>
}

export function NodeSheet({ node, current, onClose, focusBack, ...props }: {
  node: AccountStatus | undefined; current: boolean; onClose: () => void; focusBack: () => void; auth: AuthMeResponse
  locked: boolean; breaker: boolean; stale: boolean; maxAge: number; now: number; refresh: () => void
  onSwitch: (key: string) => void; onUsage: (key: string) => void
}) {
  const display = useLastPresent(node ? { node, current } : undefined)
  return <Sheet open={Boolean(node)} onOpenChange={open => { if (!open) onClose() }}>
    <SheetContent side="right" className="node-sheet" onCloseAutoFocus={event => { event.preventDefault(); focusBack() }}>
      {display && <><SheetHeader className="detail-header">
        <SheetTitle>{nodeName(display.node)}</SheetTitle>
        <SheetDescription className="mono-meta">{[display.node.region, display.node.name !== display.node.key ? display.node.key : ''].filter(Boolean).join(' · ') || '节点详情'}</SheetDescription>
        <NodeState node={display.node} current={display.current} />
      </SheetHeader><NodeDetails key={display.node.key} node={display.node} current={display.current} {...props} /></>}
    </SheetContent>
  </Sheet>
}

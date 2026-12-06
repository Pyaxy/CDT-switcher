import { useEffect, useRef, useState } from 'react'
import { ArrowDownUp, ArrowRight, ArrowUpRight, RefreshCw, Search } from 'lucide-react'
import { toast } from 'sonner'
import { api } from '@/api/client'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import type { AccountStatus, AuthMeResponse, StatusResponse } from '@/types/api'
import { formatDateTime, formatGb, formatHours, formatNumber, formatUsd, getObsStatusMeta } from '@/utils/format'
import { Empty, Notice, PageHeader } from './shared'
import { eligibilityReason, messageOf, nodeName, probeOf } from './state'
import { useLastPresent } from './motion'
import { QuotaDeadline } from './overview'

function NodeState({ node, current }: { node: AccountStatus; current: boolean }) {
  const state = getObsStatusMeta(node.status)
  return <span className="node-state" data-tone={state.tone}>
    <i className="signal-dot" aria-hidden="true" />{current && node.status === 'RUNNING' ? '当班' : state.label}
  </span>
}

function Reading({ value, limit, unit }: { value: number | null; limit: number; unit: string }) {
  return <span className="table-reading">
    <strong>{formatNumber(value, 1)}</strong> <span>{limit > 0 ? '/ ' + formatNumber(limit, Number.isInteger(limit) ? 0 : 1) + ' ' : ''}{unit}</span>
  </span>
}

function Eligibility({ node, stale, duty }: { node: AccountStatus; stale: boolean; duty: boolean }) {
  const reason = node.eligibility_reasons[0]
  if (stale) return <span className="quiet">待确认</span>
  if (duty) return <span className="quiet" aria-label="当前当班，接管资格不适用">—</span>
  return reason ? <span className="node-restriction">{eligibilityReason(node, reason)}</span> : <span className="eligible"><span className="signal-dot" aria-hidden="true" />可接管</span>
}

export function Nodes({ snapshot, stale, onDetail }: {
  snapshot: StatusResponse; stale: boolean; onDetail: (key: string, anchor: HTMLButtonElement) => void
}) {
  const [eligibleOnly, setEligibleOnly] = useState(false)
  const [search, setSearch] = useState('')
  const [searchOpen, setSearchOpen] = useState(false)
  const searchInput = useRef<HTMLInputElement>(null)
  const searchButton = useRef<HTMLButtonElement>(null)
  useEffect(() => { if (searchOpen) searchInput.current?.focus() }, [searchOpen])
  const needle = search.trim().toLowerCase()
  const multiple = snapshot.accounts.length > 1
  const rows = [...snapshot.accounts].sort((a, b) =>
    Number(b.key === snapshot.duty) - Number(a.key === snapshot.duty) || (a.priority ?? 100) - (b.priority ?? 100)).filter(node => {
    if (multiple && eligibleOnly && (stale || node.key === snapshot.duty || node.eligibility_reasons.length)) return false
    return !needle || [node.key, node.name, node.region, node.eip, node.instance_id].some(value => value?.toLowerCase().includes(needle))
  })
  return <>
    <PageHeader title="节点" controls={multiple && <div className="node-tools">
      <label className="inline-check"><input type="checkbox" checked={eligibleOnly} onChange={event => setEligibleOnly(event.target.checked)} />仅可接管</label>
      {snapshot.accounts.length > 6 || searchOpen ? <label className="search-control"><Search size={16} aria-hidden="true" />
        <Input ref={searchInput} aria-label="搜索节点" placeholder="搜索节点" value={search} onChange={event => setSearch(event.target.value)}
          onKeyDown={event => {
            if (event.key !== 'Escape') return
            setSearch('')
            setSearchOpen(false)
            requestAnimationFrame(() => searchButton.current?.focus())
          }} />
      </label> : <Button ref={searchButton} variant="ghost" size="icon" aria-label="搜索节点" title="搜索节点" onClick={() => setSearchOpen(true)}><Search size={17} /></Button>}
    </div>} />
    <div className="fleet-table">
      <Table role="table" aria-label="节点">
        <colgroup><col className="fleet-col-name" /><col className="fleet-col-eligible" /><col className="fleet-col-state" /><col className="fleet-col-usage" /><col className="fleet-col-usage" /></colgroup>
        <TableHeader role="rowgroup"><TableRow role="row">
          <TableHead role="columnheader">节点</TableHead><TableHead role="columnheader">接管资格</TableHead><TableHead role="columnheader">实例状态</TableHead>
          <TableHead role="columnheader" className="text-right">本月 CDT</TableHead><TableHead role="columnheader" className="text-right">本月运行</TableHead>
        </TableRow></TableHeader>
        <TableBody role="rowgroup">{rows.map(node => <TableRow key={node.key} role="row">
          <TableCell role="cell" data-field="name"><button type="button" className="fleet-node" onClick={event => onDetail(node.key, event.currentTarget)}>
            <span>{nodeName(node)}</span><ArrowUpRight size={15} aria-hidden="true" />
          </button>{node.region && <small>{node.region}</small>}</TableCell>
          <TableCell role="cell" data-field="eligible"><span className="mobile-cell-label" aria-hidden="true">接管资格</span><Eligibility node={node} stale={stale} duty={snapshot.duty === node.key} /></TableCell>
          <TableCell role="cell" data-field="state"><NodeState node={node} current={!stale && snapshot.duty === node.key} /></TableCell>
          <TableCell role="cell" data-field="traffic" className="text-right"><span className="mobile-cell-label" aria-hidden="true">CDT 流量</span>
            <Reading value={node.traffic_current_month === false ? null : node.traffic_gb} limit={node.traffic_threshold_gb} unit="GB" />
            {node.traffic_current_month === false ? <small>本月暂无采样</small> : node.traffic_stale && <small className="text-warn">采样已过期</small>}
          </TableCell>
          <TableCell role="cell" data-field="runtime" className="text-right"><span className="mobile-cell-label" aria-hidden="true">运行时长</span>
            <Reading value={node.runtime_hours} limit={node.runtime_limit_hours} unit="h" /></TableCell>
        </TableRow>)}</TableBody>
      </Table>
      {!rows.length && <Empty text={snapshot.accounts.length ? '没有符合条件的节点' : '暂无节点'} />}
    </div>
  </>
}

function BillingProducts({ products }: { products: NonNullable<AccountStatus['billing']>['products'] }) {
  if (!products) return null
  if (typeof products === 'string') return <pre className="bill-products">{products}</pre>
  const entries = (Array.isArray(products) ? products : [products]).flatMap(row => Object.entries(row))
  return <dl className="bill-products">{entries.map(([name, value], index) => <div key={name + index}><dt>{name}</dt><dd>{typeof value === 'object' && value != null ? JSON.stringify(value) : String(value ?? '—')}</dd></div>)}</dl>
}

function Fact({ name, value }: { name: string; value: string | number | null | undefined }) {
  return <div><dt>{name}</dt><dd>{value ?? '—'}</dd></div>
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
    } catch (error) { toast.error(messageOf(error)) }
    finally { setRefreshing(false) }
  }

  return <div className="detail-content node-inspector">
    {node.quota_grace_until && <section className="inspector-deadline"><QuotaDeadline node={node} now={now} stale={stale} /></section>}
    <section>
      <h3>连接与接管</h3>
      <dl className="detail-facts">
        <Fact name="实例观测" value={formatDateTime(node.observed_at)} />
        <Fact name="TCP 探测" value={probe ? (probe.ok ? '端口可达' : '端口不可达') + ' · ' + formatDateTime(probe.checked_at) : '未知'} />
        {node.eip && <Fact name="公网地址" value={node.eip + (node.service_port ? ':' + node.service_port : '')} />}
        {node.eip_bound != null && <Fact name="公网 IP" value={node.eip_bound ? '已绑定' : '未绑定'} />}
        <Fact name="接管资格" value={stale ? '待确认' : current ? '当班' : reasons.length ? '不可接管' : '可接管'} />
      </dl>
      {!!reasons.length && <ul className="reason-list">{reasons.map(reason => <li key={reason}>{eligibilityReason(node, reason)}</li>)}</ul>}
    </section>
    <section>
      <div className="detail-section-head"><h3>本月用量</h3><Button variant="ghost" size="sm" onClick={() => onUsage(node.key)}>用量曲线 <ArrowRight size={15} /></Button></div>
      <dl className="detail-facts">
        <Fact name="CDT 流量" value={(node.traffic_current_month === false ? '本月暂无采样' : formatGb(node.traffic_gb, 1)) +
          (node.traffic_threshold_gb > 0 ? ' / ' + formatGb(node.traffic_threshold_gb, 0) : '')} />
        <Fact name="CDT 采样" value={formatDateTime(node.traffic_updated_at) + (node.traffic_stale ? ' · 已过期' : '')} />
        <Fact name="运行时长" value={formatHours(node.runtime_hours) + (node.runtime_limit_hours > 0 ? ' / ' + formatHours(node.runtime_limit_hours) : '')} />
        {auth.realtime_traffic_enabled && <>
          <Fact name={realtime?.provider || '实时流量'} value={formatGb(realtime?.gb, 1)} />
          <Fact name="实时流量采样" value={formatDateTime(realtime?.updated_at) + (realtime?.stale ? ' · 已过期' : '')} />
        </>}
      </dl>
      {node.traffic_error && <Notice tone="amber">{node.traffic_error}</Notice>}
      {auth.realtime_traffic_enabled && realtime?.error && <Notice tone="amber">{realtime.error}</Notice>}
    </section>
    {auth.billing_enabled && <section>
      <div className="detail-section-head"><h3>月度账单</h3><Button variant="outline" size="sm" disabled={locked || refreshing} onClick={billRefresh}><RefreshCw size={14} />刷新账单</Button></div>
      <dl className="detail-facts">
        <Fact name="账单金额" value={formatUsd(bill?.amount, bill?.currency ?? undefined)} />
        {bill?.highwater != null && bill.highwater !== bill.amount && <Fact name="已观测峰值" value={formatUsd(bill.highwater, bill.currency ?? undefined)} />}
        {bill?.threshold_usd != null && <Fact name="账单护栏" value={formatUsd(bill.threshold_usd)} />}
        <Fact name="最近查询" value={formatDateTime(bill?.queried_at)} />
      </dl>
      {bill?.error && <Notice tone="amber">{bill.error}</Notice>}
      <BillingProducts products={bill?.products} />
    </section>}
    <section><h3>实例</h3><dl className="detail-facts">
      <Fact name="实例 ID" value={node.instance_id} /><Fact name="接管优先级" value={node.priority} />
    </dl></section>
    {!current && !stale && <div className="detail-footer">
      <Button disabled={locked || breaker || reasons.length > 0} onClick={() => onSwitch(node.key)}><ArrowDownUp size={16} />切换到此节点</Button>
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
        <SheetDescription>{[display.node.region, display.node.name !== display.node.key ? display.node.key : ''].filter(Boolean).join(' · ') || '节点详情'}</SheetDescription>
        <NodeState node={display.node} current={display.current} />
      </SheetHeader><NodeDetails key={display.node.key} node={display.node} current={display.current} {...props} /></>}
    </SheetContent>
  </Sheet>
}

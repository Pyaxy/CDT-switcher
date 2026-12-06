import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { ArrowLeft, CloudDownload } from 'lucide-react'
import { Area, AreaChart, CartesianGrid, ReferenceArea, ReferenceLine, XAxis, YAxis, usePlotArea, useXAxisScale, useYAxisScale, type LabelProps } from 'recharts'
import { toast } from 'sonner'
import { api } from '@/api/client'
import { Button } from '@/components/ui/button'
import { ChartContainer, ChartTooltip, type ChartConfig } from '@/components/ui/chart'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import type { MonthlyAnalyticsResponse, StatusResponse, TrafficAnalyticsResponse, TrafficSeries } from '@/types/api'
import { formatGb, formatHours, formatUsd } from '@/utils/format'
import { ChoiceMenu } from './choice-menu'
import { useLastPresent } from './motion'
import { Empty, PageHeader, Panel, Pending, Segmented } from './shared'
import { colorFor, messageOf, useRequest } from './state'
import './usage.css'

const zone = 'Asia/Shanghai'
const dateShort = new Intl.DateTimeFormat('zh-CN', { month: '2-digit', day: '2-digit', timeZone: zone })
const timeShort = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', timeZone: zone, hourCycle: 'h23' })
const dateFull = new Intl.DateTimeFormat('zh-CN', {
  month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: zone, hourCycle: 'h23',
})
const monthKey = new Intl.DateTimeFormat('en-CA', { year: 'numeric', month: '2-digit', timeZone: zone })
const numberAxis = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 })
const numberReading = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 1, maximumFractionDigits: 2 })
const hour = 60 * 60 * 1000
const day = 24 * hour
const shanghaiOffset = 8 * hour
const lineStyles = [undefined, '6 4', '2 4', '9 4 2 4', '3 2']
const axisText = { fill: 'var(--muted-foreground)', fontSize: 11 }

type TrafficRange = '7d' | 'month'
const ranges = [['month', '本月'], ['7d', '近 7 天']] as const

type Sample = { time: number; gb: number }
type Interval = { from: number; to: number }
type ChartRow = { time: number; [series: string]: number | null }
type ChartSeries = {
  id: string
  key: string
  name: string
  color: string
  dash?: string
  samples: Sample[]
  segments: Sample[][]
}

function collectionGaps(series: TrafficSeries, samples: Sample[]): Interval[] {
  if (series.gaps) {
    return series.gaps.map(gap => ({ from: Date.parse(gap.from), to: Date.parse(gap.to) }))
      .filter(gap => Number.isFinite(gap.from) && Number.isFinite(gap.to) && gap.to > gap.from)
      .sort((a, b) => a.from - b.from)
  }
  // Legacy API responses contain only downsampled points. Allow for bucket jitter.
  const intervals = samples.slice(1).map((point, i) => point.time - samples[i].time).sort((a, b) => a - b)
  const median = intervals[Math.floor((intervals.length - 1) / 2)]
  return intervals.length < 3 ? [] : samples.slice(1).flatMap((point, i) =>
    point.time - samples[i].time > median * 3.5 ? [{ from: samples[i].time, to: point.time }] : [])
}

function makeChartData(series: TrafficSeries[], order: readonly string[]) {
  const palette = order.length ? order : series.map(entry => entry.account)
  const timestampSet = new Set<number>()
  const resets = new Set<number>()
  const readings = new Map<number, Array<{ series: ChartSeries; sample: Sample }>>()
  const parsed: ChartSeries[] = series.map((item, index) => {
    const samplesByTime = new Map<number, number>()
    for (const point of item.points) {
      const time = Date.parse(point.ts)
      if (Number.isFinite(time) && Number.isFinite(point.gb) && point.gb >= 0) samplesByTime.set(time, point.gb)
    }
    const samples = Array.from(samplesByTime, ([time, gb]) => ({ time, gb })).sort((a, b) => a.time - b.time)
    const gaps = collectionGaps(item, samples)
    const segments: Sample[][] = []
    let segment: Sample[] = []
    let gapIndex = 0
    for (const [i, sample] of samples.entries()) {
      timestampSet.add(sample.time)
      const previous = samples[i - 1]
      if (previous) {
        const month = monthKey.format(sample.time)
        const monthChanged = month !== monthKey.format(previous.time)
        while (gaps[gapIndex] && gaps[gapIndex].to <= previous.time) gapIndex += 1
        const gap = gaps[gapIndex]
        if (monthChanged || (gap && gap.from < sample.time)) {
          segments.push(segment)
          segment = []
          timestampSet.add((previous.time + sample.time) / 2)
        }
        if (monthChanged) {
          const reset = Date.parse(month + '-01T00:00:00+08:00')
          if (Number.isFinite(reset)) resets.add(reset)
        }
      }
      segment.push(sample)
    }
    if (segment.length) segments.push(segment)
    const identityIndex = palette.indexOf(item.account)
    const chartSeries = {
      id: 's' + index,
      key: item.account,
      name: item.name || item.account,
      color: series.length === 1 ? 'var(--chart-primary)' : colorFor(item.account, palette),
      dash: series.length === 1 ? undefined : lineStyles[(identityIndex >= 0 ? identityIndex : index) % lineStyles.length],
      samples,
      segments,
    }
    for (const sample of samples) {
      const entries = readings.get(sample.time) ?? []
      entries.push({ series: chartSeries, sample })
      readings.set(sample.time, entries)
    }
    return chartSeries
  })

  const rows: ChartRow[] = Array.from(timestampSet).sort((a, b) => a - b).map(time => ({ time }))
  for (const item of parsed) {
    let segmentIndex = 0
    let sampleIndex = 0
    for (const row of rows) {
      while (item.segments[segmentIndex] && row.time > item.segments[segmentIndex].at(-1)!.time) {
        segmentIndex += 1
        sampleIndex = 0
      }
      const segment = item.segments[segmentIndex]
      row[item.id] = null
      if (!segment || row.time < segment[0].time) continue
      while (segment[sampleIndex + 1] && segment[sampleIndex + 1].time <= row.time) sampleIndex += 1
      const actual = segment[sampleIndex]
      const next = segment[sampleIndex + 1]
      if (actual.time === row.time) row[item.id] = actual.gb
      // Recharts needs aligned rows; fill only inside segments, and never present these positions as readings.
      else if (next) row[item.id] = actual.gb + (next.gb - actual.gb) * (row.time - actual.time) / (next.time - actual.time)
    }
  }
  return { rows, parsed, readings, resets: Array.from(resets).sort((a, b) => a - b) }
}

function Swatch({ series }: { series: Pick<ChartSeries, 'color' | 'dash'> }) {
  return <svg width="22" height="8" aria-hidden="true"><path d="M1 4h20" fill="none" stroke={series.color} strokeWidth="2" strokeDasharray={series.dash} /></svg>
}

function annotate({ viewBox }: LabelProps, label: string, kind: 'threshold' | 'reset', alignRight: boolean) {
  if (!viewBox || !('x' in viewBox) || !('y' in viewBox)) return null
  const x = viewBox.x + (kind === 'threshold' && 'width' in viewBox ? viewBox.width : 0)
  return <text x={x + (alignRight ? -5 : 6)} y={viewBox.y - 7} textAnchor={alignRight ? 'end' : 'start'} className="chart-annotation">{label}</text>
}

function xTicks(left: number, right: number) {
  const span = right - left
  const cadences = [hour / 4, hour / 2, hour, 2 * hour, 3 * hour, 6 * hour, 12 * hour, day]
  const step = span < day * 4
    ? cadences.find(value => span / value <= 6) ?? day
    : Math.ceil(span / day / 6) * day
  const start = Math.ceil((left + shanghaiOffset) / step) * step - shanghaiOffset
  const ticks: number[] = []
  for (let time = start; time <= right; time += step) ticks.push(time)
  return ticks
}

function yTicks(max: number) {
  const magnitude = Math.pow(10, Math.floor(Math.log10(max / 4)))
  const step = ([1, 2, 2.5, 5, 10].find(value => value * magnitude >= max / 4) ?? 10) * magnitude
  return Array.from({ length: Math.ceil(max / step) + 1 }, (_, index) => index * step)
}

function EndReadings({ series }: { series: ChartSeries[] }) {
  const plot = usePlotArea()
  const xScale = useXAxisScale()
  const yScale = useYAxisScale()
  if (!plot || !xScale || !yScale) return null
  const rail = plot.x + plot.width
  const top = plot.y + 5
  const bottom = plot.y + plot.height - 14
  const spacing = series.length > 4 ? 30 : 36
  const labels = series.flatMap(item => {
    const point = item.samples.at(-1)
    if (!point) return []
    const x = xScale(point.time)
    const y = yScale(point.gb)
    return x == null || y == null ? [] : [{ item, point, x, y, labelY: y }]
  }).sort((a, b) => a.y - b.y)
  labels.forEach((label, i) => {
    const min = i ? labels[i - 1].labelY + spacing : top
    label.labelY = Math.max(min, Math.min(label.y, bottom - (labels.length - 1 - i) * spacing))
  })
  return <g className="end-readings" aria-hidden="true">
    {labels.map(({ item, point, x, y, labelY }) => <g key={item.key}><title>{item.name} · {dateFull.format(point.time)}</title>
      {x > rail - 13 && <path d={`M ${x} ${y} L ${rail + 9} ${labelY}`} fill="none" stroke={item.color} strokeOpacity=".48" />}
      <circle cx={x} cy={y} r="2.7" fill={item.color} />
      <text x={rail + 15} y={labelY}>
        <tspan className="end-name">{item.name.length > 11 ? item.name.slice(0, 10) + '…' : item.name}</tspan>
        <tspan x={rail + 15} dy="15" className="end-value">{numberReading.format(point.gb)} GB</tspan>
      </text>
    </g>)}
  </g>
}

const TrafficPlot = memo(function TrafficPlot({ series, threshold, order, endLabels, reveal }: {
  series: TrafficSeries[]; threshold: number | null; order: readonly string[]; endLabels: boolean; reveal: number
}) {
  const { rows, parsed, readings, resets } = useMemo(() => makeChartData(series, order), [series, order])
  const plot = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    if (!reveal || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return
    const surface = plot.current
    if (!surface) return
    const animations: Animation[] = []
    const frame = window.requestAnimationFrame(() => {
      const easing = getComputedStyle(surface).getPropertyValue('--overlay-ease').trim()
      for (const curve of surface.querySelectorAll('.recharts-area-curve')) {
        animations.push(curve.animate(
          [{ clipPath: 'inset(0 34% 0 0) view-box', opacity: 0.64 }, { clipPath: 'inset(0 0 0 0) view-box', opacity: 1 }],
          { duration: 260, easing },
        ))
      }
    })
    return () => {
      window.cancelAnimationFrame(frame)
      animations.forEach(animation => animation.cancel())
    }
  }, [reveal])
  const visible = parsed.filter(item => item.samples.length)
  if (!visible.length) return <Empty text="此时间范围内暂无 CDT 记录" />

  const config: ChartConfig = Object.fromEntries(visible.map(item => [item.id, { label: item.name, color: item.color }]))
  const left = rows[0].time
  const right = rows.at(-1)!.time
  const xBounds: [number, number] = left === right ? [left - hour / 2, right + hour / 2] : [left, right]
  const quota = threshold != null && Number.isFinite(threshold) && threshold > 0 ? threshold : 0
  const upper = Math.max(1, quota, ...visible.map(item => item.samples.reduce((max, sample) => Math.max(max, sample.gb), 0)))
  const valueTicks = yTicks(upper)
  const compare = parsed.length > 1
  const latest = compare ? undefined : visible[0].samples.at(-1)
  const lastSampleTime = Math.max(...visible.map(item => item.samples.at(-1)!.time))
  const displayReset = resets.at(-1)
  const rightMargin = endLabels && visible.length > 1 ? 148 : 14
  const showHours = right - left < day && monthKey.format(left) === monthKey.format(right) && dateShort.format(left) === dateShort.format(right)

  return <div className="usage-visual">
    <div className="usage-readout">{latest ? <div className="usage-reading">
      <div className="usage-value">{numberReading.format(latest.gb)} <span>GB</span></div>
      <time title="最后一次 CDT 采样，北京时间" dateTime={new Date(latest.time).toISOString()}>{dateFull.format(latest.time)}采样</time>
    </div> : endLabels ? <div className="usage-reading">
      <time dateTime={new Date(lastSampleTime).toISOString()} title="各节点中的最后一次 CDT 采样，北京时间">最近采样 {dateFull.format(lastSampleTime)}</time>
    </div> : <ul className="usage-legend" aria-label="各节点最新 CDT 采样">
      {parsed.map(item => <li key={item.key}>
        <Swatch series={item} /><span>{item.name}</span><strong>{formatGb(item.samples.at(-1)?.gb, 1)}</strong>
      </li>)}
    </ul>}</div>
    <ChartContainer ref={plot} config={config} className="usage-plot" role="group"
      aria-label="CDT 累计流量时序图，单位 GB。断线表示月初重置或采样缺口。">
      <AreaChart data={rows} margin={{ top: 19, right: rightMargin, left: 0, bottom: 0 }} accessibilityLayer>
        {displayReset && displayReset > left &&
          <ReferenceArea x1={left} x2={displayReset} fill="var(--muted)" fillOpacity={0.48} stroke="none" />}
        <CartesianGrid vertical={false} stroke="var(--border)" strokeOpacity={0.7} />
        <XAxis dataKey="time" type="number" domain={xBounds} tick={axisText} tickLine={false} axisLine={false} tickMargin={11}
          minTickGap={24} ticks={xTicks(...xBounds)} tickFormatter={value => (showHours ? timeShort : dateShort).format(value)} />
        <YAxis width={46} tick={axisText} tickLine={false} axisLine={false} tickMargin={9} ticks={valueTicks}
          tickFormatter={value => numberAxis.format(value)} domain={[0, valueTicks.at(-1)!]} />
        {quota > 0 && <ReferenceLine y={quota} stroke="var(--muted-foreground)" strokeOpacity={0.48}
          label={{ content: props => annotate(props, (compare ? '每节点阈值 ' : '阈值 ') + numberAxis.format(quota) + ' GB', 'threshold', true) }} />}
        {resets.map(time => <ReferenceLine key={time} x={time} stroke="var(--muted-foreground)" strokeDasharray="2 4"
          label={time === displayReset ? { content: props => annotate(props, '月初重置', 'reset', time > left + (right - left) * .6) } : undefined} />)}
        <ChartTooltip isAnimationActive={false} cursor={{ stroke: 'var(--muted-foreground)', strokeDasharray: '3 3' }}
          content={({ active, label }) => {
            const entries = readings.get(Number(label))
            if (!active || !entries?.length) return null
            return <div className="chart-tip"><strong>{dateFull.format(Number(label))}</strong>{entries.map(({ series: item, sample }) =>
              <div key={item.key}><Swatch series={item} /><span>{item.name}</span><b>{formatGb(sample.gb)}</b></div>)}</div>
          }} />
        {visible.map(item => {
          const isolated = new Set(item.segments.filter(segment => segment.length === 1).map(segment => segment[0].time))
          return <Area key={item.id} dataKey={item.id} name={item.name} type="linear"
            stroke={item.color} strokeWidth={2} strokeDasharray={item.dash}
            fill={item.color} fillOpacity={compare ? 0 : 0.06} connectNulls={false} isAnimationActive={false}
            dot={isolated.size > 0 ? ({ cx, cy, payload }) => isolated.has(payload.time) && cx != null && cy != null
              ? <circle key={payload.time} cx={cx} cy={cy} r={3} fill={item.color} /> : null : false}
            activeDot={{ r: 3, strokeWidth: 1 }} />
        })}
        {endLabels && visible.length > 1 && <EndReadings series={visible} />}
      </AreaChart>
    </ChartContainer>
  </div>
})

function useTraffic(range: TrafficRange) {
  return useRequest<TrafficAnalyticsResponse>('traffic-' + range, () => api.getTrafficAnalytics(range))
}

function MonthlyTable({ data, billing }: { data: MonthlyAnalyticsResponse; billing: boolean }) {
  if (!data.months.length || !data.accounts.length) return <Empty text="暂无月度记录" />
  const months = data.months.slice(-3).reverse()
  return <Table className="usage-months" aria-label={billing ? '近三个月各节点运行时长和账单' : '近三个月各节点运行时长'}>
    <TableHeader><TableRow><TableHead scope="col">节点</TableHead>
      {months.map(month => <TableHead className="text-right" scope="col" key={month}>{month}</TableHead>)}
    </TableRow></TableHeader>
    <TableBody>{data.accounts.map(account => <TableRow key={account.key}>
      <th scope="row" className="usage-month-node">{account.name}</th>
      {months.map(month => {
        const record = data.data[month]?.[account.key]
        const runtime = record?.runtime_sampled === false ? null : record?.runtime_hours
        return <TableCell className="text-right" key={month}>
          <span className="usage-month-hours" aria-label={runtime == null ? '暂无运行记录' : undefined}>{formatHours(runtime)}</span>
          {billing && <span className="usage-month-bill" aria-label={record?.billing_usd == null ? '暂无账单' : undefined}>{formatUsd(record?.billing_usd)}</span>}
        </TableCell>
      })}
    </TableRow>)}</TableBody>
  </Table>
}

export function Analytics({ order, billing, snapshot, initialAccount, locked, onRefresh, onBack, backLabel }: {
  order: readonly string[]; billing: boolean; snapshot?: StatusResponse | null; initialAccount?: string
  locked: boolean; onRefresh: () => void; onBack: () => void; backLabel: string
}) {
  const [range, setRange] = useState<TrafficRange>('month')
  const [selection, setSelection] = useState<string>()
  const [requesting, setRequesting] = useState(false)
  const [filterMotion, setFilterMotion] = useState({ sequence: 0, range: 'month' as TrafficRange, animate: false })
  const traffic = useTraffic(range)
  const shownTraffic = useLastPresent(traffic.data)
  const shownRange = ranges.find(([value]) => value === shownTraffic?.range)?.[1]
  const switchingRange = shownTraffic != null && shownTraffic.range !== range
  const monthly = useRequest('monthly-3', () => api.getMonthlyAnalytics(3))
  const options = snapshot?.accounts.length
    ? snapshot.accounts.map(node => ({ account: node.key, name: node.name || node.key }))
    : shownTraffic?.series ?? []
  const requested = selection ?? initialAccount ?? snapshot?.duty
  const selectedAccount = requested && options.some(node => node.account === requested) ? requested : ''
  const plotted = useMemo(
    () => (shownTraffic?.series ?? []).filter(node => !selectedAccount || node.account === selectedAccount),
    [shownTraffic, selectedAccount],
  )
  const usagePanel = useRef<HTMLDivElement>(null)
  const [wide, setWide] = useState(false)
  useEffect(() => {
    const target = usagePanel.current
    if (!target) return
    const observer = new ResizeObserver(([entry]) => setWide(entry.contentRect.width >= 680))
    observer.observe(target)
    return () => observer.disconnect()
  }, [])
  const endLabels = !selectedAccount && wide && plotted.length <= 5 && plotted.filter(item => item.points.length).length > 1
  const chartOrder = order.length ? order : options.map(node => node.account)
  const sampleKey = snapshot?.accounts.map(node => [node.key, node.traffic_updated_at]).join('|')
  const previousSample = useRef(sampleKey)

  useEffect(() => {
    if (sampleKey && previousSample.current && previousSample.current !== sampleKey) traffic.reload()
    previousSample.current = sampleKey
  }, [sampleKey, traffic.reload])

  function markFilterChange(nextRange: TrafficRange) {
    const animate = document.documentElement.dataset.input === 'pointer'
    setFilterMotion(previous => ({ sequence: previous.sequence + 1, range: nextRange, animate }))
  }

  async function requestCollection() {
    if (locked || requesting) return
    setRequesting(true)
    try {
      const response = await api.actionRefreshTraffic()
      if (!response.ok) throw new Error(response.error || response.message || '提交失败')
      toast.success('已提交 CDT 采集请求')
      onRefresh()
    } catch (error) {
      toast.error(messageOf(error))
    } finally {
      setRequesting(false)
    }
  }

  return <>
    <Button className="usage-back" size="sm" variant="ghost" onClick={onBack}><ArrowLeft size={15} />{backLabel}</Button>
    <PageHeader title="用量" controls={
      <Button variant="outline" onClick={requestCollection} disabled={locked || requesting}>
        <CloudDownload size={16} />{requesting ? '提交中…' : '采集 CDT'}
      </Button>
    } />
    <div className="usage-stack">
      <div ref={usagePanel} className="usage-measure"><Panel className="usage-panel">
        <div className="usage-panel-head">
          <h2>CDT 累计流量</h2>
          <div className="usage-filters">
            {options.length > 1 && <ChoiceMenu label="流量节点" value={selectedAccount} className="usage-node-choice"
              choices={[{ value: '', label: '全部节点' }, ...options.map(node => ({ value: node.account, label: node.name }))]}
              onChange={next => { markFilterChange(range); setSelection(next) }} />}
            <Segmented value={range} options={ranges} onChange={next => { markFilterChange(next); setRange(next) }} label="流量时间范围" />
          </div>
        </div>
        <div className="usage-chart-stage" aria-busy={traffic.busy || undefined} data-displayed-range={shownTraffic?.range}>
          {shownTraffic ? <TrafficPlot reveal={filterMotion.animate && filterMotion.range === shownTraffic.range ? filterMotion.sequence : 0}
            series={plotted} threshold={shownTraffic.threshold_gb} order={chartOrder} endLabels={endLabels} />
            : traffic.error ? <Empty text={traffic.error} retry={traffic.reload} /> : <Pending />}
          {shownTraffic && switchingRange && !traffic.error &&
            <span className="usage-switch-progress" role="status">加载中 · 当前显示{shownRange}</span>}
        </div>
        {shownTraffic && traffic.error && <div className="usage-load-error" role="status">
          <span>{traffic.error}{shownRange && ' · 当前显示' + shownRange}</span><Button size="sm" variant="ghost" onClick={traffic.reload}>重试</Button>
        </div>}
      </Panel></div>
      <section className="usage-history" aria-labelledby="usage-history-title">
        <h2 id="usage-history-title">{billing ? '月度运行时长与账单' : '月度运行时长'}</h2>
        <div className="usage-history-table">
          {monthly.error ? <Empty text={monthly.error} retry={monthly.reload} />
            : monthly.data ? <MonthlyTable data={monthly.data} billing={billing} /> : <Pending />}
        </div>
      </section>
    </div>
  </>
}

import { memo, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { CloudDownload } from 'lucide-react'
import { Area, AreaChart, CartesianGrid, ReferenceArea, ReferenceLine, XAxis, YAxis, usePlotArea, useXAxisScale, useYAxisScale, type LabelProps } from 'recharts'
import { toast } from 'sonner'
import { api, ApiError } from '@/api/client'
import { Button } from '@/components/ui/button'
import { ChartContainer, ChartTooltip, type ChartConfig } from '@/components/ui/chart'
import { Table, TableBody, TableCell, TableFooter, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import type { MonthlyAnalyticsResponse, StatusResponse, TrafficAnalyticsResponse, TrafficSeries } from '@/types/api'
import { formatGb, formatHours, formatUsd } from '@/utils/format'
import { ChoiceMenu } from './choice-menu'
import { useLastPresent } from './motion'
import { Empty, PageHeader, Pending, Segmented } from './shared'
import { Section } from './primitives'
import { colorFor, messageOf, useRequest } from './state'
import './usage.css'

const zone = 'Asia/Shanghai'
const dateShort = new Intl.DateTimeFormat('en-US', { month: '2-digit', day: '2-digit', timeZone: zone })
const timeShort = new Intl.DateTimeFormat('en-US', { hour: '2-digit', minute: '2-digit', timeZone: zone, hourCycle: 'h23' })
const monthKey = new Intl.DateTimeFormat('en-CA', { year: 'numeric', month: '2-digit', timeZone: zone })
const numberAxis = new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 })
const numberReading = new Intl.NumberFormat('en-US', { minimumFractionDigits: 1, maximumFractionDigits: 2 })
const hour = 60 * 60 * 1000
const day = 24 * hour
const shanghaiOffset = 8 * hour
const lineStyles = [undefined, '6 4', '2 4', '9 4 2 4', '3 2']
const axisText = { fill: 'var(--muted-foreground)', fontSize: 11, fontFamily: 'var(--font-mono)' }

type TrafficRange = 'month' | '7d' | '30d'
const ranges = [['month', '本月'], ['7d', '近 7 天'], ['30d', '近 30 天']] as const

type MonthlyMetricMode = 'runtime' | 'peak'
const monthCounts = [
  { value: '3', label: '近 3 个月' },
  { value: '6', label: '近 6 个月' },
  { value: '12', label: '近 12 个月' },
] as const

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

function formatAxisDate(ms: number, showHours: boolean) {
  if (showHours) return timeShort.format(ms)
  return dateShort.format(ms).replace('/', '-')
}

function formatStampMs(ms: number) {
  return `${dateShort.format(ms).replace('/', '-')} ${timeShort.format(ms)}`
}

function collectionGaps(series: TrafficSeries, samples: Sample[]): Interval[] {
  if (series.gaps) {
    return series.gaps.map(gap => ({ from: Date.parse(gap.from), to: Date.parse(gap.to) }))
      .filter(gap => Number.isFinite(gap.from) && Number.isFinite(gap.to) && gap.to > gap.from)
      .sort((a, b) => a.from - b.from)
  }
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
      else if (next) row[item.id] = actual.gb + (next.gb - actual.gb) * (row.time - actual.time) / (next.time - actual.time)
    }
  }
  return { rows, parsed, readings, resets: Array.from(resets).sort((a, b) => a - b) }
}

function Swatch({ series }: { series: Pick<ChartSeries, 'color' | 'dash'> }) {
  return <svg width="20" height="8" aria-hidden="true"><path d="M1 4h18" fill="none" stroke={series.color} strokeWidth="2" strokeDasharray={series.dash} /></svg>
}

function ThresholdLabel({ viewBox, label }: LabelProps & { label: string }) {
  if (!viewBox || !('x' in viewBox) || !('y' in viewBox)) return null
  const x = viewBox.x + 8
  const y = viewBox.y + 13
  return <text x={x} y={y} textAnchor="start" className="chart-threshold-text">{label}</text>
}

function ResetLabel({ viewBox, alignRight }: LabelProps & { alignRight: boolean }) {
  if (!viewBox || !('x' in viewBox) || !('y' in viewBox)) return null
  return <text x={viewBox.x + (alignRight ? -6 : 6)} y={viewBox.y + 12} textAnchor={alignRight ? 'end' : 'start'} className="chart-annotation">月初重置</text>
}

function xTicks(left: number, right: number) {
  const span = right - left
  if (span <= 0) return [left]
  const cadences = [hour, 3 * hour, 6 * hour, 12 * hour, day]
  const step = span < day * 4
    ? cadences.find(value => span / value <= 6) ?? day
    : Math.max(day, Math.ceil(span / day / 6) * day)
  const start = Math.ceil((left + shanghaiOffset) / step) * step - shanghaiOffset
  const ticks: number[] = []
  for (let time = start; time <= right; time += step) ticks.push(time)
  // Keep strictly linear time spacing (never stretch the last interval by snapping to `right`).
  if (!ticks.length) ticks.push(left)
  return ticks
}

function yScaleTicks(max: number, quota: number) {
  // Clean human-intuitive steps (0, 50, 100, 150, 200)
  const ceiling = Math.max(1, max * 1.05, quota)
  const steps = [5, 10, 20, 25, 50, 100, 200, 250, 500]
  const step = steps.find(s => Math.ceil(ceiling / s) <= 4) ?? Math.ceil(ceiling / 4 / 50) * 50
  const count = Math.max(3, Math.ceil(ceiling / step))
  return Array.from({ length: count + 1 }, (_, i) => i * step)
}

function EndAnchors({ series, endLabels }: { series: ChartSeries[]; endLabels: boolean }) {
  const plot = usePlotArea()
  const xScale = useXAxisScale()
  const yScale = useYAxisScale()
  if (!plot || !xScale || !yScale) return null
  const rail = plot.x + plot.width
  const top = plot.y + 6
  const bottom = plot.y + plot.height - 14
  const spacing = series.length > 4 ? 30 : 36
  const labels = series.flatMap(item => {
    const point = item.samples.at(-1)
    if (!point) return []
    const x = xScale(point.time)
    const y = yScale(point.gb)
    return x == null || y == null ? [] : [{ item, point, x, y, labelY: y }]
  }).sort((a, b) => a.y - b.y)

  if (endLabels && labels.length > 1) {
    labels.forEach((label, i) => {
      const min = i ? labels[i - 1].labelY + spacing : top
      label.labelY = Math.max(min, Math.min(label.y, bottom - (labels.length - 1 - i) * spacing))
    })
  }

  return <g className="end-readings" aria-hidden="true">
    {labels.map(({ item, point, x, y, labelY }) => <g key={item.key}>
      <circle cx={x} cy={y} r="4.8" fill={item.color} fillOpacity="0.16" />
      <circle cx={x} cy={y} r="2.7" fill={item.color} stroke="var(--card)" strokeWidth="1.5" />
      {endLabels && labels.length > 1 && <>
        {x > rail - 13 && <path d={`M ${x + 4} ${y} L ${rail + 9} ${labelY}`} fill="none" stroke={item.color} strokeOpacity=".42" />}
        <text x={rail + 15} y={labelY}>
          <tspan className="end-name">{item.name.length > 11 ? item.name.slice(0, 10) + '…' : item.name}</tspan>
          <tspan x={rail + 15} dy="15" className="end-value">{numberReading.format(point.gb)} GB</tspan>
        </text>
      </>}
    </g>)}
  </g>
}

const TrafficPlot = memo(function TrafficPlot({ series, threshold, order, endLabels, reveal }: {
  series: TrafficSeries[]; threshold: number | null; order: readonly string[]; endLabels: boolean; reveal: number
}) {
  const gradId = useId().replace(/[^a-zA-Z0-9_-]/g, '')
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
          { duration: 240, easing },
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
  const dayStart = Math.floor((left + shanghaiOffset) / day) * day - shanghaiOffset
  const domainLeft = right - left >= day && left - dayStart < day * 0.5 ? dayStart : left
  const xBounds: [number, number] = left === right ? [left - hour / 2, right + hour / 2] : [domainLeft, right]
  const quota = threshold != null && Number.isFinite(threshold) && threshold > 0 ? threshold : 0
  const maxData = Math.max(...visible.map(item => item.samples.reduce((max, sample) => Math.max(max, sample.gb), 0)), 1)
  const valueTicks = yScaleTicks(maxData, quota)
  const topTick = valueTicks.at(-1)!
  const topDomain = Math.max(topTick + 10, Math.ceil((Math.max(maxData, quota) + 10) / 10) * 10)
  const compare = parsed.length > 1
  const latest = compare ? undefined : visible[0].samples.at(-1)
  const lastSampleTime = Math.max(...visible.map(item => item.samples.at(-1)!.time))
  const displayReset = resets.at(-1)
  const rightMargin = endLabels && visible.length > 1 ? 148 : 16
  const showHours = right - left < day && monthKey.format(left) === monthKey.format(right) && dateShort.format(left) === dateShort.format(right)
  const ticksX = xTicks(...xBounds)
  const latestPct = latest && quota > 0 ? Math.min(999, (latest.gb / quota) * 100) : null

  return <div className="usage-visual">
    <div className="usage-readout">{latest ? <div className="usage-reading">
      <div className="usage-reading-primary">
        <div className="usage-value">{numberReading.format(latest.gb)} <span>GB</span></div>
        <span className="usage-scope-tag">{visible[0].name}</span>
        {latestPct != null && <div className="usage-reading-meta mono-meta">
          <span className="meta-sep" aria-hidden="true">·</span>
          <span>{latestPct.toFixed(1)}% · {latest.gb < quota ? '余 ' + formatGb(quota - latest.gb, 1) : '已达阈值'}</span>
        </div>}
      </div>
      <time className="usage-reading-stamp mono-meta" title="最后一次 CDT 采样，北京时间" dateTime={new Date(latest.time).toISOString()}>
        {formatStampMs(latest.time)} 采样
      </time>
    </div> : endLabels ? <div className="usage-reading">
      <span className="usage-reading-primary" />
      <time className="usage-reading-stamp mono-meta" dateTime={new Date(lastSampleTime).toISOString()} title="各节点中的最后一次 CDT 采样，北京时间">
        最近采样 {formatStampMs(lastSampleTime)}
      </time>
    </div> : <ul className="usage-legend" aria-label="各节点最新 CDT 采样">
      {parsed.map(item => <li key={item.key}>
        <Swatch series={item} /><span>{item.name}</span><strong className="mono-meta">{formatGb(item.samples.at(-1)?.gb, 1)}</strong>
      </li>)}
    </ul>}</div>
    <ChartContainer ref={plot} config={config} className="usage-plot" role="group"
      aria-label="CDT 累计流量时序图，单位 GB。断线表示月初重置或采样缺口。">
      <AreaChart data={rows} margin={{ top: 20, right: rightMargin, left: 4, bottom: 2 }} accessibilityLayer>
        <defs>
          <linearGradient id={`${gradId}-fill`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="var(--chart-primary)" stopOpacity={0.035} />
            <stop offset="100%" stopColor="var(--chart-primary)" stopOpacity={0.0} />
          </linearGradient>
        </defs>
        {displayReset && displayReset > left &&
          <ReferenceArea x1={left} x2={displayReset} fill="var(--muted)" fillOpacity={0.35} stroke="none" />}
        <CartesianGrid vertical={false} stroke="var(--chart-grid)" strokeOpacity={1} />
        <XAxis dataKey="time" type="number" domain={xBounds} tick={axisText} tickLine={false} axisLine={false} tickMargin={10}
          height={26} padding={{ left: 16, right: 16 }} ticks={ticksX} tickFormatter={value => formatAxisDate(Number(value), showHours)} />
        <YAxis width={38} tick={{ ...axisText, textAnchor: 'end' }} tickLine={false} axisLine={false} tickMargin={8} ticks={valueTicks}
          tickFormatter={value => numberAxis.format(Number(value))} domain={[0, topDomain]} />
        {quota > 0 && <ReferenceLine y={quota} stroke="var(--warn)" strokeOpacity={0.78} strokeDasharray="4 4" strokeWidth={1.25}
          label={{ content: props => <ThresholdLabel {...props} label={(compare ? '单节点阈值 ' : '阈值 ') + numberAxis.format(quota) + ' GB'} /> }} />}
        {resets.map(time => <ReferenceLine key={time} x={time} stroke="var(--muted-foreground)" strokeDasharray="2 4"
          label={time === displayReset ? { content: props => <ResetLabel {...props} alignRight={time > left + (right - left) * .6} /> } : undefined} />)}
        <ChartTooltip isAnimationActive={false} cursor={{ stroke: 'var(--muted-foreground)', strokeDasharray: '3 3' }}
          content={({ active, label }) => {
            const entries = readings.get(Number(label))
            if (!active || !entries?.length) return null
            return <div className="chart-tip"><strong className="mono-meta">{formatStampMs(Number(label))}</strong>{entries.map(({ series: item, sample }) =>
              <div key={item.key}><Swatch series={item} /><span>{item.name}</span><b className="mono-meta">{formatGb(sample.gb)}</b></div>)}</div>
          }} />
        {visible.map(item => {
          const isolated = new Set(item.segments.filter(segment => segment.length === 1).map(segment => segment[0].time))
          return <Area key={item.id} dataKey={item.id} name={item.name} type="monotone"
            stroke={item.color} strokeWidth={1.85} strokeDasharray={item.dash}
            fill={compare ? 'none' : `url(#${gradId}-fill)`} fillOpacity={1} connectNulls={false} isAnimationActive={false}
            dot={isolated.size > 0 ? ({ cx, cy, payload }) => isolated.has(payload.time) && cx != null && cy != null
              ? <circle key={payload.time} cx={cx} cy={cy} r={3} fill={item.color} /> : null : false}
            activeDot={{ r: 3.5, strokeWidth: 1.5, stroke: 'var(--card)' }} />
        })}
        <EndAnchors series={visible} endLabels={endLabels} />
      </AreaChart>
    </ChartContainer>
  </div>
})

function useTraffic(range: TrafficRange, publicMode: boolean) {
  return useRequest<TrafficAnalyticsResponse>(
    (publicMode ? 'public-traffic-' : 'traffic-') + range,
    signal => (publicMode ? api.getPublicTrafficAnalytics(range, { signal }) : api.getTrafficAnalytics(range, { signal })),
  )
}

function MonthlyTable({ data, billing, metric, regions }: {
  data: MonthlyAnalyticsResponse; billing: boolean; metric: MonthlyMetricMode; regions: Map<string, string>
}) {
  if (!data.months.length || !data.accounts.length) return <Empty text="暂无月度记录" />
  const months = [...data.months]
  const currentMonthStr = monthKey.format(Date.now())
  const latestMonth = months[months.length - 1]
  const totalCols = months.length + 1
  const colWidth = `${(79 / totalCols).toFixed(2)}%`

  const rowSums = new Map<string, { runtime: number | null; bill: number | null; peak: number | null }>()
  for (const acc of data.accounts) {
    let runtime = 0, rc = 0, bill = 0, bc = 0, peak = 0, pc = 0
    for (const month of months) {
      const rec = data.data[month]?.[acc.key]
      if (rec?.runtime_sampled !== false && typeof rec?.runtime_hours === 'number') { runtime += rec.runtime_hours; rc += 1 }
      if (typeof rec?.billing_usd === 'number') { bill += rec.billing_usd; bc += 1 }
      if (typeof rec?.peak_traffic_gb === 'number') { peak += rec.peak_traffic_gb; pc += 1 }
    }
    rowSums.set(acc.key, {
      runtime: rc ? runtime : null,
      bill: bc ? bill : null,
      peak: pc ? peak : null,
    })
  }

  const totals = months.map(month => {
    let runtime = 0, rc = 0, bill = 0, bc = 0, peak = 0, pc = 0
    for (const acc of data.accounts) {
      const rec = data.data[month]?.[acc.key]
      if (rec?.runtime_sampled !== false && typeof rec?.runtime_hours === 'number') { runtime += rec.runtime_hours; rc += 1 }
      if (typeof rec?.billing_usd === 'number') { bill += rec.billing_usd; bc += 1 }
      if (typeof rec?.peak_traffic_gb === 'number') { peak += rec.peak_traffic_gb; pc += 1 }
    }
    return {
      month,
      runtime: rc ? runtime : null,
      bill: bc ? bill : null,
      peak: pc ? peak : null,
    }
  })

  const grandTotal = {
    runtime: totals.some(t => t.runtime != null) ? totals.reduce((s, t) => s + (t.runtime ?? 0), 0) : null,
    bill: totals.some(t => t.bill != null) ? totals.reduce((s, t) => s + (t.bill ?? 0), 0) : null,
    peak: totals.some(t => t.peak != null) ? totals.reduce((s, t) => s + (t.peak ?? 0), 0) : null,
  }

  return <Table className="usage-months" aria-label={metric === 'peak' ? '月度各节点峰值 CDT 流量' : billing ? '月度各节点运行时长与账单' : '月度各节点运行时长'}>
    <colgroup>
      <col style={{ width: '21%' }} />
      {months.map(m => <col key={m} style={{ width: colWidth }} />)}
      <col style={{ width: colWidth }} />
    </colgroup>
    <TableHeader><TableRow>
      <TableHead scope="col">节点</TableHead>
      {months.map(month => <TableHead className={month === latestMonth ? 'text-right mono-meta usage-col-latest' : 'text-right mono-meta'} scope="col" key={month}>
        {month === currentMonthStr && <span className="month-mtd-tag">本月</span>}{month}
      </TableHead>)}
      <TableHead scope="col" className="text-right usage-col-sum">近 {months.length} 个月累计</TableHead>
    </TableRow></TableHeader>
    <TableBody>{data.accounts.map(account => {
      const sum = rowSums.get(account.key)
      return <TableRow key={account.key}>
        <TableCell className="usage-month-node">
          <span>{account.name}</span>
          {regions.get(account.key) && <small className="mono-meta">{regions.get(account.key)}</small>}
        </TableCell>
        {months.map(month => {
          const record = data.data[month]?.[account.key]
          const latest = month === latestMonth
          if (metric === 'peak') {
            return <TableCell className={latest ? 'text-right mono-meta usage-cell-latest' : 'text-right mono-meta'} key={month}>
              <span className="usage-month-hours">{formatGb(record?.peak_traffic_gb, 1)}</span>
            </TableCell>
          }
          const runtime = record?.runtime_sampled === false ? null : record?.runtime_hours
          return <TableCell className={latest ? 'text-right mono-meta usage-cell-latest' : 'text-right mono-meta'} key={month}>
            <span className="usage-month-hours" aria-label={runtime == null ? '暂无运行记录' : undefined}>{formatHours(runtime)}</span>
            {billing && <span className="usage-month-bill" aria-label={record?.billing_usd == null ? '暂无账单' : undefined}>{formatUsd(record?.billing_usd)}</span>}
          </TableCell>
        })}
        <TableCell className="text-right mono-meta usage-cell-sum">
          {metric === 'peak'
            ? <span className="usage-month-hours">{formatGb(sum?.peak, 1)}</span>
            : <>
                <span className="usage-month-hours">{formatHours(sum?.runtime)}</span>
                {billing && <span className="usage-month-bill">{formatUsd(sum?.bill)}</span>}
              </>}
        </TableCell>
      </TableRow>
    })}</TableBody>
    <TableFooter>
      <TableRow className="usage-total-row">
        <TableCell className="usage-month-node">集群合计 <small className="mono-meta inline-count">· {data.accounts.length} 节点</small></TableCell>
        {totals.map(item => <TableCell className={item.month === latestMonth ? 'text-right mono-meta usage-cell-latest' : 'text-right mono-meta'} key={item.month}>
          {metric === 'peak'
            ? <span className="usage-month-hours">{formatGb(item.peak, 1)}</span>
            : <>
                <span className="usage-month-hours">{formatHours(item.runtime)}</span>
                {billing && <span className="usage-month-bill">{formatUsd(item.bill)}</span>}
              </>}
        </TableCell>)}
        <TableCell className="text-right mono-meta usage-cell-sum">
          {metric === 'peak'
            ? <span className="usage-month-hours">{formatGb(grandTotal.peak, 1)}</span>
            : <>
                <span className="usage-month-hours">{formatHours(grandTotal.runtime)}</span>
                {billing && <span className="usage-month-bill">{formatUsd(grandTotal.bill)}</span>}
              </>}
        </TableCell>
      </TableRow>
    </TableFooter>
  </Table>
}

export function Analytics({ order, billing, publicMode = false, snapshot, initialAccount, locked, onRefresh }: {
  order: readonly string[]; billing: boolean; publicMode?: boolean; snapshot?: StatusResponse | null; initialAccount?: string
  locked: boolean; onRefresh: () => void
}) {
  const effectiveBilling = !publicMode && billing
  const [range, setRange] = useState<TrafficRange>('month')
  const [selection, setSelection] = useState<string>()
  const [monthsCount, setMonthsCount] = useState<'3' | '6' | '12'>('3')
  const [metric, setMetric] = useState<MonthlyMetricMode>('runtime')
  const [requesting, setRequesting] = useState(false)
  const [filterMotion, setFilterMotion] = useState({ sequence: 0, range: 'month' as TrafficRange, animate: false })
  const traffic = useTraffic(range, publicMode)
  const shownTraffic = useLastPresent(traffic.data)
  const shownRange = ranges.find(([value]) => value === shownTraffic?.range)?.[1]
  const switchingRange = shownTraffic != null && shownTraffic.range !== range
  const monthly = useRequest(
    (publicMode ? 'public-monthly-' : 'monthly-') + monthsCount,
    signal => (publicMode ? api.getPublicMonthlyAnalytics(Number(monthsCount), { signal }) : api.getMonthlyAnalytics(Number(monthsCount), { signal })),
  )
  const options = snapshot?.accounts.length
    ? snapshot.accounts.map(node => ({ account: node.key, name: node.name || node.key }))
    : shownTraffic?.series ?? []
  const regions = useMemo(() => new Map((snapshot?.accounts ?? []).filter(a => a.region).map(a => [a.key, a.region!])), [snapshot])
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
      if (!(error instanceof ApiError && error.status === 401)) toast.error(messageOf(error))
    } finally {
      setRequesting(false)
    }
  }

  const metricOptions = [
    ['runtime', effectiveBilling ? '时长与账单' : '运行时长'],
    ['peak', '峰值流量'],
  ] as const

  return <>
    <PageHeader title="用量" controls={!publicMode && (
      <Button variant="outline" className="action-secondary" onClick={requestCollection} disabled={locked || requesting}>
        <CloudDownload size={14} />{requesting ? '提交中…' : '采集 CDT'}
      </Button>
    )} />
    <div className="usage-stack">
      <div ref={usagePanel} className="usage-measure"><Section
        title="CDT 累计流量"
        className="usage-panel"
        action={<div className="usage-filters">
          {options.length > 1 && <ChoiceMenu label="流量节点" value={selectedAccount} className="usage-node-choice"
            choices={[{ value: '', label: '全部节点' }, ...options.map(node => ({ value: node.account, label: node.name }))]}
            onChange={next => { markFilterChange(range); setSelection(next) }} />}
          <Segmented value={range} options={ranges} onChange={next => { markFilterChange(range); setRange(next) }} label="流量时间范围" />
        </div>}
      >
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
      </Section></div>

      <Section
        title="月度统计"
        borderedTop
        className="usage-history-panel"
        action={<div className="usage-filters">
          <ChoiceMenu label="月度范围" value={monthsCount} choices={monthCounts} onChange={setMonthsCount} className="usage-month-choice" />
          <Segmented value={metric} options={metricOptions} onChange={setMetric} label="月度指标" />
        </div>}
      >
        <div className="usage-history-table">
          {monthly.error ? <Empty text={monthly.error} retry={monthly.reload} />
            : monthly.data ? <MonthlyTable data={monthly.data} billing={effectiveBilling} metric={metric} regions={regions} /> : <Pending />}
        </div>
      </Section>
    </div>
  </>
}

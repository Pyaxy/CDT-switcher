import type { CSSProperties, ReactNode } from 'react'
import { AlertCircle, AlertTriangle, ArrowLeftRight, RotateCcw, ShieldAlert, SquareTerminal } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { cn } from '@/utils/classes'
import { useSelectionMarker } from './motion'
import { clampPct, formatDateTime, formatNumber } from '@/utils/format'

export const Brand = () => (
  <div className="brand">
    <span className="brand-mark" aria-hidden="true">
      <svg width="15" height="15" viewBox="0 0 16 16" fill="none">
        <rect x="2" y="2.5" width="4.5" height="4.5" rx="1.2" stroke="currentColor" strokeWidth="1.4" />
        <rect x="9.5" y="9" width="4.5" height="4.5" rx="1.2" fill="currentColor" />
        <path d="M6.5 4.75H10.5C11.19 4.75 11.75 5.31 11.75 6V9M4.25 7V10C4.25 10.69 4.81 11.25 5.5 11.25H9.5" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" />
      </svg>
    </span>
    <span className="brand-wordmark">CDT-switcher</span>
  </div>
)

export function PageHeader({ title, controls }: { title: string; controls?: ReactNode }) {
  return <header className="page-heading"><h1>{title}</h1>{controls && <div className="page-actions">{controls}</div>}</header>
}

/**
 * @deprecated Cardless-by-default architecture ("非必要不卡片").
 * Prefer `<Section>` from `./primitives` for all new views.
 */
export function Panel({ children, className, id }: { children: ReactNode; className?: string; id?: string }) {
  return <Card id={id} className={cn('panel', className)}>{children}</Card>
}

/**
 * @deprecated Prefer `<Section title="..." level="major|sub">` from `./primitives`.
 */
export function PanelHead({ title, children, detail }: { title: string; children?: ReactNode; detail?: string }) {
  return <div className="panel-head"><div><h2>{title}</h2>{detail && <p>{detail}</p>}</div>{children}</div>
}

export function StatusBadge({ tone = 'slate', children, dot = true }: { tone?: string; children: ReactNode; dot?: boolean }) {
  return <Badge variant="outline" data-tone={tone} className="status-badge">{dot && <i aria-hidden="true" />}{children}</Badge>
}

export function NodeMark({ color, children }: { color: string; children: ReactNode }) {
  return <span className="node-mark" style={{ '--node-color': color } as CSSProperties}><i aria-hidden="true" />{children}</span>
}

export function Notice({ children, tone = 'slate', action }: { children: ReactNode; tone?: string; action?: ReactNode }) {
  return <div className="notice" data-tone={tone} role={tone === 'rose' ? 'alert' : 'status'}>
    <AlertCircle size={16} />
    <div className="notice-body">{children}</div>
    {action && <div className="notice-action">{action}</div>}
  </div>
}

export function Pending({ text = '正在加载…' }: { text?: string }) {
  return <div className="empty" role="status"><span className="loader" />{text}</div>
}

export function Empty({ text, retry }: { text: string; retry?: () => void }) {
  return <div className="empty" role="status">{text}{retry && <Button size="sm" variant="outline" onClick={retry}>重试</Button>}</div>
}

export function Segmented<T extends string>({ value, label, options, onChange, variant = 'segmented' }: {
  value: T; label: string; options: readonly (readonly [T, string])[]; onChange: (value: T) => void; variant?: 'segmented' | 'underlined'
}) {
  const { track, marker } = useSelectionMarker<HTMLDivElement>(value, variant === 'underlined' ? 'underline' : 'pill')
  return <Tabs value={value} onValueChange={next => onChange(next as T)} className="segments-root">
    <TabsList ref={track} aria-label={label} className={variant}>
      <span ref={marker} className="selection-marker" aria-hidden="true" />
      {options.map(([key, name]) => <TabsTrigger key={key} value={key} className="segment">{name}</TabsTrigger>)}
    </TabsList>
  </Tabs>
}

export function EventKind({ kind }: { kind: string }) {
  const isDanger = /熔断|保护停机/.test(kind)
  const isQuota = /超限停机/.test(kind)
  const isWarning = /预警|异常|失败/.test(kind)
  const isRecover = /恢复/.test(kind)
  const isSwitch = /切换|轮换|调度/.test(kind)
  const Icon = isDanger ? ShieldAlert
    : isQuota ? AlertTriangle
    : isWarning ? AlertCircle
    : isRecover ? RotateCcw
    : isSwitch ? ArrowLeftRight
    : null
  const tone = isDanger || isQuota ? 'rose' : isWarning ? 'amber' : isRecover ? 'emerald' : 'slate'
  return <span className="event-kind" data-tone={tone}>
    {Icon && <Icon size={13.5} strokeWidth={1.85} className="event-kind-icon" aria-hidden="true" />}
    <span className="event-kind-label">{kind}</span>
  </span>
}

/** Unified timestamp formatter: always MM-DD HH:mm (with optional time-only HH:mm). */
export function formatCompactStamp(iso: string | null | undefined, timeOnly = false): string {
  const formatted = formatDateTime(iso)
  if (!formatted || formatted === '—') return '—'
  return timeOnly ? formatted.slice(11, 16) : formatted.slice(5, 16)
}

export function EventTime({ iso, date = true, seconds = false }: { iso: string; date?: boolean; seconds?: boolean }) {
  const formatted = formatDateTime(iso)
  const label = !formatted || formatted === '—'
    ? '—'
    : seconds
      ? (date ? formatted.slice(5, 19) : formatted.slice(11, 19))
      : formatCompactStamp(iso, !date)
  return <time className="event-time" dateTime={iso} title={formatted}>{label}</time>
}

export function NodeCdtMeter({ value, limit, standby, title }: {
  value: number | null; limit: number; standby: boolean; title?: string
}) {
  const pct = value != null && limit > 0 ? clampPct(value, limit) : 0
  const exceeded = value != null && limit > 0 && value >= limit
  const liveDanger = exceeded && !standby
  const high = !exceeded && pct >= 85
  return <div className="table-meter-cell" title={title}>
    <span className="table-reading">
      <strong className={liveDanger ? 'text-danger' : exceeded ? 'text-muted-strong' : undefined}>{formatNumber(value, 1)}</strong>
      <span> {limit > 0 ? '/ ' + formatNumber(limit, Number.isInteger(limit) ? 0 : 1) + ' ' : ''}GB</span>
    </span>
    {limit > 0 && <span className="meter-track meter-thin">
      <span className="meter-fill" data-tone={liveDanger ? 'rose' : exceeded ? 'capped' : high ? 'amber' : 'primary'} style={{ width: `${pct}%` }} />
    </span>}
  </div>
}

export const LogEmpty = () => <div className="empty"><SquareTerminal size={20} />当前条件下没有日志</div>

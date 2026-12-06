import type { CSSProperties, ReactNode } from 'react'
import { AlertCircle, ArrowDownUp, Check, Network, ShieldAlert, SquareTerminal } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { cn } from '@/utils/classes'
import { useSelectionMarker } from './motion'
import { formatDateTime } from '@/utils/format'

export const Brand = () => <div className="brand"><span className="brand-mark"><Network size={19} strokeWidth={2.25} /></span><span>CDT<span className="brand-dash">–</span>switcher</span></div>
export function PageHeader({ title, controls }: { title: string; controls?: ReactNode }) {
  return <header className="page-heading"><h1>{title}</h1>{controls && <div className="page-actions">{controls}</div>}</header>
}
export function Panel({ children, className, id }: { children: ReactNode; className?: string; id?: string }) {
  return <Card id={id} className={cn('panel', className)}>{children}</Card>
}
export function PanelHead({ title, children, detail }: { title: string; children?: ReactNode; detail?: string }) {
  return <div className="panel-head"><div><h2>{title}</h2>{detail && <p>{detail}</p>}</div>{children}</div>
}
export function StatusBadge({ tone = 'slate', children, dot = true }: { tone?: string; children: ReactNode; dot?: boolean }) {
  return <Badge variant="outline" data-tone={tone} className="status-badge">{dot && <i aria-hidden="true" />}{children}</Badge>
}
export function NodeMark({ color, children }: { color: string; children: ReactNode }) {
  return <span className="node-mark" style={{ '--node-color': color } as CSSProperties}><i aria-hidden="true" />{children}</span>
}
export function Notice({ children, tone = 'slate' }: { children: ReactNode; tone?: string }) {
  return <div className="notice" data-tone={tone} role={tone === 'rose' ? 'alert' : 'status'}><AlertCircle size={17} /><div>{children}</div></div>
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
  const { track, marker } = useSelectionMarker<HTMLDivElement>(value)
  return <Tabs value={value} onValueChange={next => onChange(next as T)} className="segments-root">
    <TabsList ref={track} aria-label={label} className={variant}>
      <span ref={marker} className="selection-marker" aria-hidden="true" />
      {options.map(([key, name]) => <TabsTrigger key={key} value={key} className="segment">{name}</TabsTrigger>)}
    </TabsList>
  </Tabs>
}
export function EventKind({ kind }: { kind: string }) {
  const error = /熔断|超限停机/.test(kind)
  const warning = /预警|异常/.test(kind)
  const Icon = error ? ShieldAlert : warning ? AlertCircle : /切换|轮换|调度/.test(kind) ? ArrowDownUp : /恢复/.test(kind) ? Check : null
  return <span className="event-kind" data-tone={error ? 'rose' : warning ? 'amber' : 'slate'}>{Icon && <Icon size={14} aria-hidden="true" />}{kind}</span>
}
export function EventTime({ iso, date = true }: { iso: string; date?: boolean }) {
  const formatted = formatDateTime(iso)
  return <time className="event-time" dateTime={iso} title={formatted}>{date ? formatted.slice(5) : formatted.slice(11)}</time>
}
export const LogEmpty = () => <div className="empty"><SquareTerminal size={20} />当前条件下没有日志</div>

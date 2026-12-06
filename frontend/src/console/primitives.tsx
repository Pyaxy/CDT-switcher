import type { ReactNode } from 'react'
import { cn } from '@/utils/classes'
import './primitives.css'

/**
 * Primary horizontal chapter rule separating top-level page sections.
 * Part of the project-wide "非必要不卡片" (cardless-by-default) layout grammar.
 */
export function SectionRule({ className }: { className?: string }) {
  return <div className={cn('ui-section-rule', className)} aria-hidden="true" />
}

export interface SectionProps {
  title?: ReactNode
  /** 'major' = 16px H2 chapter title; 'sub' = 13.5px H3 sub-group title */
  level?: 'major' | 'sub'
  detail?: ReactNode
  action?: ReactNode
  /** Optional header bottom hairline: 'section' (12%), 'row' (6.5%), or 'none' */
  headerRule?: 'section' | 'row' | 'none'
  /** Adds a top chapter rule + breathing room above this section */
  borderedTop?: boolean
  id?: string
  ariaLabel?: string
  className?: string
  children: ReactNode
}

/**
 * Cardless structural section container. Never renders a card border or grey fill;
 * hierarchy is established strictly via heading scale, whitespace, and hairline rules.
 */
export function Section({
  title,
  level = 'major',
  detail,
  action,
  headerRule,
  borderedTop = false,
  id,
  ariaLabel,
  className,
  children,
}: SectionProps) {
  const resolvedRule = headerRule ?? (level === 'sub' ? 'row' : 'none')
  const Heading = level === 'sub' ? 'h3' : 'h2'
  return <section
    id={id}
    aria-label={ariaLabel}
    className={cn('ui-section', borderedTop && 'ui-section-bordered-top', className)}
  >
    {(title || action) && <div className={cn('ui-section-head', `ui-section-head-${level}`)} data-rule={resolvedRule}>
      <div className="ui-section-title-group">
        {title && <Heading>{title}</Heading>}
        {detail && <p>{detail}</p>}
      </div>
      {action && <div className="ui-section-action">{action}</div>}
    </div>}
    {children}
  </section>
}

export interface MetricStripItem {
  key?: string
  label: ReactNode
  value: ReactNode
  suffix?: ReactNode
  meta?: ReactNode
  note?: ReactNode
  tone?: 'default' | 'warn' | 'danger' | 'success'
  mono?: boolean
}

/**
 * Cardless horizontal telemetry strip separated by subtle vertical column hairlines.
 * Used for active duty metrics, state-machine telemetry footers, and environment facts.
 */
export function MetricStrip({
  items,
  columns = 'auto',
  density = 'default',
  className,
}: {
  items: readonly MetricStripItem[]
  columns?: 'auto' | 2 | 3 | 4
  density?: 'default' | 'compact'
  className?: string
}) {
  return <dl
    className={cn('ui-metric-strip', className)}
    data-cols={columns}
    data-density={density}
  >
    {items.map((item, idx) => {
      const toneClass = item.tone === 'danger' ? 'text-danger'
        : item.tone === 'warn' ? 'text-warn'
        : undefined
      return <div key={item.key ?? idx} className="ui-metric-item">
        <dt className="ui-metric-label">{item.label}</dt>
        <dd className={cn('ui-metric-val', item.mono !== false && 'mono-meta')}>
          <strong className={toneClass}>{item.value}</strong>
          {item.suffix && <span className="ui-metric-suffix">{item.suffix}</span>}
          {item.meta && <span className="ui-metric-meta">{item.meta}</span>}
        </dd>
        {item.note && <div className="ui-metric-note">{item.note}</div>}
      </div>
    })}
  </dl>
}

export interface KeyValueItem {
  key: string
  label: ReactNode
  value: ReactNode
  badge?: ReactNode
  mono?: boolean
}

/**
 * Cardless key-value hairline grid (1 or 2 balanced columns, zero outer box).
 * Used for effective configuration parameters, integration facts, and billing breakdowns.
 */
export function KeyValueGrid({
  items,
  columns = 2,
  compact = false,
  className,
}: {
  items: readonly KeyValueItem[]
  columns?: 1 | 2
  compact?: boolean
  className?: string
}) {
  return <dl
    className={cn('ui-kv-grid', compact && 'ui-kv-compact', className)}
    data-cols={columns}
  >
    {items.map(item => <div key={item.key} className="ui-kv-row">
      <dt>{item.label}{item.badge}</dt>
      <dd className={item.mono !== false ? 'mono-meta' : undefined}>{item.value}</dd>
    </div>)}
  </dl>
}

export interface ActivityFeedItem {
  key: string | number
  kind: ReactNode
  timestamp: ReactNode
  message: ReactNode
}

/**
 * Cardless vertical feed separated strictly by whisper-thin row hairlines with soft row hover.
 */
export function ActivityFeed({
  items,
  className,
}: {
  items: readonly ActivityFeedItem[]
  className?: string
}) {
  return <ul className={cn('ui-activity-feed', className)}>
    {items.map(item => <li key={item.key}>
      <div className="ui-activity-top">
        {item.kind}
        {item.timestamp}
      </div>
      <p>{item.message}</p>
    </li>)}
  </ul>
}

/**
 * Explicit framed canvas viewport ("必要边界"): reserved ONLY for spatial diagrams
 * (such as the avionics state machine schematic) that require a crisp 1px drawing boundary.
 * Do NOT use as a generic content card.
 */
export function ViewportFrame({
  children,
  className,
  ariaLabel,
}: {
  children: ReactNode
  className?: string
  ariaLabel?: string
}) {
  return <div className={cn('ui-viewport-frame', className)} aria-label={ariaLabel}>
    {children}
  </div>
}

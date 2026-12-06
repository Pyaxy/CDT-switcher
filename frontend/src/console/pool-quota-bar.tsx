import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ArrowRight } from 'lucide-react'
import { AnimatePresence, domAnimation, LazyMotion, m, useReducedMotion } from 'motion/react'
import NumberFlow from '@number-flow/react'
import { Button } from '@/components/ui/button'
import type { AccountStatus, StatusResponse } from '@/types/api'
import { formatDateTime, formatNumber, formatUsd, getObsStatusMeta, STRATEGY_LABELS } from '@/utils/format'
import { formatCompactStamp, Segmented } from './shared'
import { eligibilityReason, nextCandidates, nodeName, probeOf } from './state'
import './pool-quota-bar.css'

function compactReason(node: AccountStatus, reason: string) {
  if (reason === '本月流量已达阈值') return '已达阈值'
  return eligibilityReason(node, reason)
}

type QuotaMode = 'used' | 'remain'
const MODE_OPTIONS = [['used', '已用'], ['remain', '剩余']] as const
const SPRING_FILL = { type: 'spring', stiffness: 185, damping: 26, mass: 0.9 } as const
const SPRING_CARD = { type: 'spring', stiffness: 360, damping: 34, mass: 0.7 } as const

interface Particle {
  x: number
  y: number
  r: number
  vx: number
  phase: number
  alpha: number
}

function SlotParticles({
  active,
  duty,
  fillFraction,
  reduced,
}: {
  active: boolean
  duty: boolean
  fillFraction: number
  reduced: boolean
}) {
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const fracRef = useRef(fillFraction)
  fracRef.current = fillFraction

  const particlesRef = useRef<Particle[] | null>(null)
  if (!particlesRef.current) {
    const count = duty ? 20 : 12
    particlesRef.current = Array.from({ length: count }, () => ({
      x: Math.random(),
      y: 0.16 + Math.random() * 0.68,
      r: duty ? 0.65 + Math.random() * 0.52 : 0.55 + Math.random() * 0.48,
      vx: (duty ? 0.15 : 0.085) * (0.65 + Math.random() * 0.8),
      phase: Math.random() * Math.PI * 2,
      alpha: duty ? 0.18 + Math.random() * 0.28 : 0.16 + Math.random() * 0.26,
    }))
  }

  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    if (!active || reduced) {
      ctx.clearRect(0, 0, canvas.width, canvas.height)
      return
    }

    let raf = 0
    let last = performance.now()
    const syncSize = () => {
      const rect = canvas.getBoundingClientRect()
      const dpr = Math.min(2, window.devicePixelRatio || 1)
      if (rect.width > 0 && rect.height > 0) {
        canvas.width = Math.round(rect.width * dpr)
        canvas.height = Math.round(rect.height * dpr)
      }
    }
    syncSize()
    const ro = new ResizeObserver(syncSize)
    ro.observe(canvas)

    const tick = (now: number) => {
      const dt = Math.min(0.032, (now - last) / 1000)
      last = now
      const dpr = Math.min(2, window.devicePixelRatio || 1)
      const w = canvas.width
      const h = canvas.height
      if (w > 0 && h > 0) {
        ctx.clearRect(0, 0, w, h)
        const fillW = w * Math.max(0, Math.min(1, fracRef.current))
        if (fillW >= 4) {
          const cs = getComputedStyle(document.documentElement)
          const bg = cs.getPropertyValue('--background').trim() || '#09090b'
          const fg = cs.getPropertyValue('--foreground').trim() || '#f4f4f5'
          ctx.save()
          ctx.beginPath()
          ctx.rect(0, 0, fillW, h)
          ctx.clip()
          ctx.fillStyle = duty ? bg : fg
          const pool = particlesRef.current!
          const nowSec = now / 1000
          for (let i = 0; i < pool.length; i++) {
            const p = pool[i]
            p.x += p.vx * dt
            if (p.x > 1.04) {
              p.x = -0.04
              p.y = 0.16 + Math.random() * 0.68
            }
            const px = p.x * fillW
            const py = (p.y + Math.sin(nowSec * 2.1 + p.phase) * 0.05) * h
            const edgeFade = Math.min(1, p.x * 5, (1 - p.x) * 5)
            ctx.globalAlpha = Math.max(0, p.alpha * edgeFade)
            ctx.beginPath()
            ctx.arc(px, py, p.r * dpr, 0, Math.PI * 2)
            ctx.fill()
          }
          ctx.restore()
        }
      }
      raf = window.requestAnimationFrame(tick)
    }
    raf = window.requestAnimationFrame(tick)
    return () => {
      window.cancelAnimationFrame(raf)
      ro.disconnect()
    }
  }, [active, duty, reduced])

  return <canvas ref={canvasRef} className="pool-seg-canvas" aria-hidden="true" />
}

function slotCapOf(node: AccountStatus): number {
  const threshold = node.traffic_threshold_gb > 0 ? node.traffic_threshold_gb : 190
  // Preserve 5% overflow headroom past the 190 GB protection pin so breached nodes show the red breach sliver
  return threshold <= 200 ? 200 : threshold
}

export function PoolQuotaBar({
  snapshot,
  billingEnabled,
  stale,
  now,
  onNode,
  onNodes,
}: {
  snapshot: StatusResponse
  billingEnabled: boolean
  stale: boolean
  now: number
  onNode: (key: string) => void
  onNodes: () => void
}) {
  const reduced = Boolean(useReducedMotion())
  const [mode, setMode] = useState<QuotaMode>('used')
  const [booted, setBooted] = useState(false)
  const [hoveredKey, setHoveredKey] = useState<string | null>(null)
  const [cardPos, setCardPos] = useState({ x: 0, y: 0 })
  const segRefs = useRef<Map<string, HTMLButtonElement>>(new Map())

  useEffect(() => {
    const t = window.setTimeout(() => setBooted(true), 520)
    return () => window.clearTimeout(t)
  }, [])

  const fleet = useMemo(() => {
    return [...snapshot.accounts].sort((a, b) =>
      Number(b.key === snapshot.duty) - Number(a.key === snapshot.duty) || (a.priority ?? 100) - (b.priority ?? 100))
  }, [snapshot.accounts, snapshot.duty])

  const candidates = useMemo(() => nextCandidates(snapshot), [snapshot])
  const strategy = snapshot.scheduling_strategy ? STRATEGY_LABELS[snapshot.scheduling_strategy] || snapshot.scheduling_strategy : null

  const billingSummary = useMemo(() => {
    if (!billingEnabled) return null
    const total = snapshot.summary?.total_billing_usd
    if (typeof total === 'number' && Number.isFinite(total)) {
      return { amount: total, partial: Boolean(snapshot.summary?.billing_incomplete) }
    }
    const vals = snapshot.accounts.map(a => a.billing?.amount).filter((v): v is number => typeof v === 'number' && Number.isFinite(v))
    if (!vals.length) return null
    return { amount: vals.reduce((a, b) => a + b, 0), partial: vals.length < snapshot.accounts.length }
  }, [billingEnabled, snapshot.accounts, snapshot.summary])

  const metrics = useMemo(() => {
    let totalBudget = 0
    let totalUsed = 0
    let totalRemain = 0
    let latestSample: string | null = null
    const items = fleet.map((node, idx) => {
      const cap = slotCapOf(node)
      const threshold = node.traffic_threshold_gb > 0 ? node.traffic_threshold_gb : 190
      const used = node.traffic_current_month === false || node.traffic_gb == null ? 0 : Math.max(0, node.traffic_gb)
      const remain = Math.max(0, threshold - used)
      totalBudget += threshold
      totalUsed += used
      totalRemain += remain
      if (node.traffic_updated_at && (!latestSample || node.traffic_updated_at > latestSample)) {
        latestSample = node.traffic_updated_at
      }
      const isDuty = !stale && snapshot.duty === node.key
      const breached = used >= threshold
      const restricted = !isDuty && !breached && node.eligibility_reasons.length > 0
      const protectPct = Math.min(97, (threshold / cap) * 100)
      const warnPct = Math.max(10, Math.min(protectPct - 10, (threshold * 0.85 / cap) * 100))
      const tier = isDuty ? 'duty' : breached ? 'capped' : idx % 2 === 1 ? 'standby-a' : 'standby-b'
      const swatch = isDuty
        ? 'var(--success)'
        : breached
          ? 'var(--destructive)'
          : restricted
            ? 'var(--warn)'
            : idx % 2 === 1
              ? 'color-mix(in srgb, var(--foreground) 52%, var(--background))'
              : 'color-mix(in srgb, var(--foreground) 38%, var(--background))'
      return { node, cap, threshold, used, remain, isDuty, breached, protectPct, warnPct, tier, swatch }
    })
    const displayTotal = mode === 'used' ? totalUsed : totalRemain
    const displayPct = totalBudget > 0 ? Math.min(100, (displayTotal / totalBudget) * 100) : 0
    return { items, totalBudget, totalUsed, totalRemain, displayTotal, displayPct, latestSample }
  }, [fleet, mode, snapshot.duty, stale])

  const hoveredItem = hoveredKey ? metrics.items.find(item => item.node.key === hoveredKey) ?? null : null

  function focusNode(key: string | null) {
    setHoveredKey(key)
    if (!key) return
    const seg = segRefs.current.get(key)
    if (!seg) return
    const segRect = seg.getBoundingClientRect()
    const cardW = 288
    const pad = 16
    const rawX = segRect.left + segRect.width / 2 - cardW / 2
    const x = Math.max(pad, Math.min(Math.max(pad, window.innerWidth - cardW - pad), rawX))
    const y = segRect.bottom + 18
    setCardPos({ x, y })
  }

  return <LazyMotion features={domAnimation}>
    <section className="pool-hero" aria-label="全池 CDT 保护配额">
      <div className="pool-hero-top">
        <div className="pool-hero-lead">
          <div className="pool-hero-kicker">
            <strong>{mode === 'used' ? '全池 CDT 已用流量' : '全池 CDT 保护余量'}</strong>
            <span aria-hidden="true">·</span>
            <span>{metrics.items.length} 节点</span>
            <span aria-hidden="true">·</span>
            <span>{stale ? `上次 ${candidates.length} 节点可接管` : `${candidates.length} 节点可接管`}</span>
          </div>
          <div className="pool-hero-readout">
            <span className="pool-hero-number">
              {reduced
                ? formatNumber(metrics.displayTotal, 1)
                : <NumberFlow
                    value={Number(metrics.displayTotal.toFixed(1))}
                    format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
                    transformTiming={{ duration: 300, easing: 'cubic-bezier(0.22, 1, 0.36, 1)' }}
                    spinTiming={{ duration: 300, easing: 'cubic-bezier(0.22, 1, 0.36, 1)' }}
                  />}
            </span>
            <span className="pool-hero-cap">/ {formatNumber(metrics.totalBudget, 0)} GB</span>
            <span className="pool-hero-pct">
              · {reduced
                ? `${metrics.displayPct.toFixed(1)}%`
                : <NumberFlow
                    value={Number(metrics.displayPct.toFixed(1))}
                    format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
                    suffix="%"
                    transformTiming={{ duration: 300, easing: 'cubic-bezier(0.22, 1, 0.36, 1)' }}
                    spinTiming={{ duration: 300, easing: 'cubic-bezier(0.22, 1, 0.36, 1)' }}
                  />}
            </span>
          </div>
        </div>

        <div className="pool-hero-controls">
          <Segmented value={mode} label="全池流量口径" options={MODE_OPTIONS} onChange={setMode} />
          <Button variant="ghost" size="sm" onClick={onNodes}>全部节点 <ArrowRight size={13.5} /></Button>
        </div>
      </div>

      {/* Exact v5 Seamless 28px Unified Bar (Zero Outer Card, Zero Triangle Pointer) */}
      <div className="pool-bar-stage" onMouseLeave={() => focusNode(null)}>
        <div className="pool-bar-wrapper">
          <div className="pool-unified-bar" role="group" aria-label="各节点 CDT 流量分布">
            {metrics.items.map((item, idx) => {
              const value = mode === 'used' ? item.used : item.remain
              const fillFrac = mode === 'used'
                ? Math.max(0, Math.min(1, item.used / item.cap))
                : Math.max(0, Math.min(1, item.remain / item.threshold))
              const isHovered = hoveredKey === item.node.key
              const isDimmed = hoveredKey != null && !isHovered
              const overflowPct = mode === 'used' && item.used > item.threshold
                ? Math.min(100 - item.protectPct, ((item.used - item.threshold) / item.cap) * 100)
                : 0
              return <button
                key={item.node.key}
                ref={el => {
                  if (el) segRefs.current.set(item.node.key, el)
                  else segRefs.current.delete(item.node.key)
                }}
                type="button"
                className="pool-node-seg"
                data-hovered={isHovered || undefined}
                data-dimmed={isDimmed || undefined}
                aria-label={`${nodeName(item.node)}：${mode === 'used' ? '已用' : '保护余量'} ${formatNumber(value, 1)} / ${formatNumber(item.threshold, 0)} GB`}
                onMouseEnter={() => focusNode(item.node.key)}
                onFocus={() => focusNode(item.node.key)}
                onBlur={() => focusNode(null)}
                onClick={() => onNode(item.node.key)}
              >
                <div className="pool-seg-surface">
                  <m.div
                    className="pool-seg-fill"
                    data-tier={item.tier}
                    initial={reduced ? false : { scaleX: 0, opacity: fillFrac > 0.004 ? 1 : 0 }}
                    animate={{ scaleX: fillFrac, opacity: fillFrac > 0.004 ? 1 : 0 }}
                    transition={reduced ? { duration: 0 } : {
                      scaleX: { ...SPRING_FILL, delay: booted ? 0 : 0.14 + idx * 0.05 },
                      opacity: { duration: 0.14 },
                    }}
                  />
                  {overflowPct > 0 && <div
                    className="pool-seg-overflow"
                    style={{ left: `${item.protectPct}%`, width: `${overflowPct}%` }}
                  />}
                  <SlotParticles
                    active={item.isDuty && mode === 'used'}
                    duty={item.isDuty}
                    fillFraction={fillFrac}
                    reduced={reduced}
                  />
                  <m.span
                    className="pool-warn-line"
                    style={{ left: `${item.warnPct}%` }}
                    initial={reduced ? false : { scaleY: 0, opacity: 0 }}
                    animate={{ scaleY: mode === 'used' ? 1 : 0.35, opacity: mode === 'used' ? 1 : 0 }}
                    transition={reduced ? { duration: 0 } : { duration: 0.18, delay: booted ? 0 : 0.12 + idx * 0.045 }}
                  />
                </div>

                {/* 1. Node Cutout Seam Divider */}
                {idx < metrics.items.length - 1 && <span className="pool-seam-divider" aria-hidden="true" />}

                {/* 3. AlDente Protruding ±5px Protection Pin (smoothly retracts in Remain mode) */}
                <m.span
                  className="pool-protect-pin"
                  data-breached={item.breached || undefined}
                  style={{ left: `${item.protectPct}%` }}
                  initial={reduced ? false : { scaleY: 0, opacity: 0 }}
                  animate={{ scaleY: mode === 'used' ? 1 : 0.35, opacity: mode === 'used' ? 1 : 0 }}
                  transition={reduced ? { duration: 0 } : { duration: 0.2, delay: booted ? 0 : 0.16 + idx * 0.045 }}
                />
              </button>
            })}
          </div>
        </div>
      </div>

      {/* Bidirectional Per-Node Legend (Flush on Canvas) */}
      <div className="pool-legend-grid" style={{ ['--pool-cols' as string]: Math.max(1, Math.min(4, metrics.items.length)) }} onMouseLeave={() => focusNode(null)}>
        {metrics.items.map(item => {
          const val = mode === 'used' ? item.used : item.remain
          const isDimmed = hoveredKey != null && hoveredKey !== item.node.key
          return <button
            key={item.node.key}
            type="button"
            className="pool-legend-btn"
            data-dimmed={isDimmed || undefined}
            onMouseEnter={() => focusNode(item.node.key)}
            onClick={() => onNode(item.node.key)}
          >
            <span className="pool-legend-id">
              <span className="pool-legend-swatch" style={{ background: item.swatch }} />
              <span className="pool-legend-name">{nodeName(item.node)}</span>
            </span>
            <span className="pool-legend-val mono-meta">{formatNumber(val, 1)} GB</span>
          </button>
        })}
      </div>

      {/* Quiet Cardless Meta Row: Line Grammar Legend + Cluster Billing & Sample Stamp */}
      <div className="pool-hero-meta">
        <div className="pool-line-legend" aria-hidden="true">
          {mode === 'used' ? <>
            <span><i className="pool-lg-seam" />节点分界</span>
            <span><i className="pool-lg-warn" />85% 预警</span>
            <span><i className="pool-lg-pin" />保护阈值</span>
            <span><i className="pool-lg-pin" data-breached="true" />已超限</span>
          </> : <span>按单机保护阈值计算可用余量</span>}
        </div>
        <div className="pool-footer-meta mono-meta">
          {billingSummary && <>
            <span>集群账单 <strong>{formatUsd(billingSummary.amount)}</strong>{billingSummary.partial ? ' 部分' : ''}</span>
            <span aria-hidden="true">·</span>
          </>}
          {strategy && <span>{strategy}</span>}
          {strategy && metrics.latestSample && <span aria-hidden="true">·</span>}
          {metrics.latestSample && <time dateTime={metrics.latestSample} title={formatDateTime(metrics.latestSample)}>
            {formatCompactStamp(metrics.latestSample)} 采样
          </time>}
        </div>
      </div>
    </section>

    {/* Magnetic Gliding HoverCard rendered via document.body Portal */}
    {typeof document !== 'undefined' && createPortal(
      <AnimatePresence>
        {hoveredItem && (() => {
          const { node, threshold, used, remain, isDuty, breached, swatch } = hoveredItem
          const obs = getObsStatusMeta(node.status)
          const probe = isDuty ? probeOf(node, now, snapshot.stale_after_sec || 180, stale) : null
          const reason = node.eligibility_reasons[0]
          const statusText = isDuty && node.status === 'RUNNING' ? '当班' : obs.label
          const eligText = isDuty
            ? (probe ? (probe.ok ? 'TCP 端口可达' : 'TCP 端口不可达') : '当前当班')
            : stale ? '待确认'
            : reason ? compactReason(node, reason)
            : '可接管'
          const eligClass = isDuty
            ? (probe?.ok === false ? 'text-danger' : undefined)
            : breached ? 'text-danger' : reason ? 'text-warn' : undefined
          return <m.div
            key="pool-hover-card"
            className="pool-hover-card"
            style={{ top: cardPos.y, left: 0 }}
            initial={reduced ? { opacity: 1, x: cardPos.x } : { opacity: 0, y: -4, x: cardPos.x }}
            animate={{ opacity: 1, y: 0, x: cardPos.x }}
            exit={reduced ? { opacity: 0 } : { opacity: 0, y: -3 }}
            transition={reduced ? { duration: 0 } : { x: SPRING_CARD, opacity: { duration: 0.12 }, y: { duration: 0.14 } }}
          >
            <div className="pool-hc-head">
              <div className="pool-hc-id">
                <span className="pool-hc-title">
                  <span className="pool-hc-dot" style={{ background: swatch }} />
                  <span className="pool-hc-name">{nodeName(node)}</span>
                </span>
                <span className="pool-hc-region mono-meta">{node.region || node.key}</span>
              </div>
              <span className="pool-hc-status" style={{ color: isDuty ? 'var(--success)' : 'var(--muted-foreground)' }}>
                {statusText}
              </span>
            </div>
            <dl className="pool-hc-grid mono-meta">
              <dt>单机 CDT</dt>
              <dd>{formatNumber(used, 1)} / {formatNumber(threshold, 0)} GB</dd>
              <dt>保护余量</dt>
              <dd>{used < threshold ? `余 ${formatNumber(remain, 1)} GB` : `已超 ${formatNumber(used - threshold, 1)} GB`}</dd>
              <dt>{isDuty ? '服务探测' : '接管资格'}</dt>
              <dd className={eligClass}>{eligText}</dd>
              <dt>运行{billingEnabled ? ' · 账单' : ''}</dt>
              <dd>
                {formatNumber(node.runtime_hours, 1)} h
                {billingEnabled && node.billing?.amount != null ? ` · ${formatUsd(node.billing.amount)}` : ''}
              </dd>
            </dl>
          </m.div>
        })()}
      </AnimatePresence>,
      document.body,
    )}
  </LazyMotion>
}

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
  publicMode = false,
  stale,
  now,
  onNode,
  onNodes,
}: {
  snapshot: StatusResponse
  billingEnabled: boolean
  publicMode?: boolean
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
    let sampledBudget = 0
    let totalUsed = 0
    let totalRemain = 0
    let sampledCount = 0
    let staleOnlyCount = 0
    let missingOnlyCount = 0
    let anyRealtimeDominates = false
    let latestSample: string | null = null

    const items = fleet.map((node, idx) => {
      const cap = slotCapOf(node)
      const threshold = node.traffic_threshold_gb > 0 ? node.traffic_threshold_gb : 190
      // Preserve historical current-month CDT reading for traceability,
      // but exclude stale CDT snapshots from trusted protection usage & remaining totals.
      const rawCdtUsed = node.traffic_current_month === false || node.traffic_gb == null
        ? null
        : Math.max(0, node.traffic_gb)
      const cdtStale = rawCdtUsed != null && Boolean(node.traffic_stale)
      const freshCdtUsed = rawCdtUsed != null && !node.traffic_stale ? rawCdtUsed : null
      const rt = node.realtime_traffic
      // Match scheduler: fresh realtime sample counts toward effective usage;
      // a breached realtime reading also triggers protection regardless of staleness.
      const rtUsed = rt?.gb != null && (!rt.stale || rt.gb >= threshold)
        ? Math.max(0, rt.gb)
        : null
      const used: number | null = freshCdtUsed != null && rtUsed != null
        ? Math.max(freshCdtUsed, rtUsed)
        : (freshCdtUsed ?? rtUsed)
      const sampled = used != null
      const staleOnly = !sampled && cdtStale
      const realtimeDominates = rtUsed != null && (freshCdtUsed == null || rtUsed > freshCdtUsed)
      const remain: number | null = used != null ? Math.max(0, threshold - used) : null

      totalBudget += threshold
      if (sampled) {
        sampledCount += 1
        sampledBudget += threshold
        totalUsed += used
        totalRemain += remain!
        const nodeSampleStamp = realtimeDominates
          ? (rt?.updated_at || node.traffic_updated_at)
          : (node.traffic_updated_at || rt?.updated_at)
        if (nodeSampleStamp && (!latestSample || nodeSampleStamp > latestSample)) {
          latestSample = nodeSampleStamp
        }
      } else if (staleOnly) {
        staleOnlyCount += 1
      } else {
        missingOnlyCount += 1
      }
      if (realtimeDominates) anyRealtimeDominates = true

      const isDuty = !stale && snapshot.duty === node.key
      const breached = used != null && used >= threshold
      const restricted = !isDuty && !breached && (staleOnly || node.eligibility_reasons.length > 0)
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
      return {
        node, cap, threshold, rawCdtUsed, cdtStale, rtUsed, used, remain, sampled, staleOnly, realtimeDominates,
        isDuty, breached, protectPct, warnPct, tier, swatch,
      }
    })

    const missingCount = Math.max(0, items.length - sampledCount)
    const incomplete = missingCount > 0
    const displayBudget = sampledCount > 0 ? sampledBudget : totalBudget
    const displayTotal: number | null = sampledCount > 0 ? (mode === 'used' ? totalUsed : totalRemain) : null
    const displayPct: number | null = displayTotal != null && displayBudget > 0
      ? Math.min(100, (displayTotal / displayBudget) * 100)
      : null
    const coverageParts: string[] = []
    if (staleOnlyCount > 0) coverageParts.push(`${staleOnlyCount} 过期`)
    if (missingOnlyCount > 0) coverageParts.push(`${missingOnlyCount} 待采样`)
    const coverageNote = sampledCount === 0
      ? (staleOnlyCount > 0 && missingOnlyCount === 0 ? '采样均已过期' : '本月暂无有效采样')
      : `已采样 ${sampledCount}/${items.length} 节点${coverageParts.length ? `（${coverageParts.join(' · ')}）` : ''}`
    return {
      items, totalBudget, sampledBudget, displayBudget, totalUsed, totalRemain,
      sampledCount, missingCount, staleOnlyCount, missingOnlyCount, incomplete, coverageNote, anyRealtimeDominates,
      displayTotal, displayPct, latestSample,
    }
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
            {metrics.incomplete && <>
              <span aria-hidden="true">·</span>
              <span className="text-warn">{metrics.coverageNote}</span>
            </>}
          </div>
          <div className="pool-hero-readout">
            <span className="pool-hero-number">
              {metrics.displayTotal == null
                ? '—'
                : reduced
                  ? formatNumber(metrics.displayTotal, 1)
                  : <NumberFlow
                      value={Number(metrics.displayTotal.toFixed(1))}
                      format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
                      transformTiming={{ duration: 300, easing: 'cubic-bezier(0.22, 1, 0.36, 1)' }}
                      spinTiming={{ duration: 300, easing: 'cubic-bezier(0.22, 1, 0.36, 1)' }}
                    />}
            </span>
            <span className="pool-hero-cap">/ {formatNumber(metrics.displayBudget, 0)} GB</span>
            {metrics.displayPct != null && <span className="pool-hero-pct">
              · {reduced
                ? `${metrics.displayPct.toFixed(1)}%`
                : <NumberFlow
                    value={Number(metrics.displayPct.toFixed(1))}
                    format={{ minimumFractionDigits: 1, maximumFractionDigits: 1 }}
                    suffix="%"
                    transformTiming={{ duration: 300, easing: 'cubic-bezier(0.22, 1, 0.36, 1)' }}
                    spinTiming={{ duration: 300, easing: 'cubic-bezier(0.22, 1, 0.36, 1)' }}
                  />}
            </span>}
          </div>
        </div>

        <div className="pool-hero-controls">
          <Segmented value={mode} label="全池流量口径" options={MODE_OPTIONS} onChange={setMode} />
          {!publicMode && <Button variant="ghost" size="sm" onClick={onNodes}>全部节点 <ArrowRight size={13.5} /></Button>}
        </div>
      </div>

      {/* Exact v5 Seamless 28px Unified Bar (Zero Outer Card, Zero Triangle Pointer) */}
      <div className="pool-bar-stage" onMouseLeave={() => focusNode(null)}>
        <div className="pool-bar-wrapper">
          <div className="pool-unified-bar" role="group" aria-label="各节点 CDT 流量分布">
            {metrics.items.map((item, idx) => {
              const value = mode === 'used' ? item.used : item.remain
              const fillFrac = !item.sampled
                ? 0
                : mode === 'used'
                  ? Math.max(0, Math.min(1, item.used! / item.cap))
                  : Math.max(0, Math.min(1, item.remain! / item.threshold))
              const isHovered = hoveredKey === item.node.key
              const isDimmed = hoveredKey != null && !isHovered
              const overflowPct = mode === 'used' && item.used != null && item.used > item.threshold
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
                data-unsampled={!item.sampled || undefined}
                aria-label={`${nodeName(item.node)}：${item.staleOnly
                  ? `采样已过期（上次 ${formatNumber(item.rawCdtUsed, 1)} GB）`
                  : !item.sampled
                    ? '本月暂无有效采样'
                    : `${mode === 'used' ? '已用' : '保护余量'} ${formatNumber(value, 1)} / ${formatNumber(item.threshold, 0)} GB`}`}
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
                    active={item.isDuty && item.sampled && mode === 'used'}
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
      <div
        className="pool-legend-grid"
        style={{
          ['--pool-cols' as string]: Math.max(1, Math.min(4, metrics.items.length)),
          ['--pool-cols-sm' as string]: Math.max(1, Math.min(2, metrics.items.length)),
        }}
        onMouseLeave={() => focusNode(null)}
      >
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
            <span className={item.staleOnly ? 'pool-legend-val mono-meta text-warn' : 'pool-legend-val mono-meta'}>
              {item.sampled
                ? `${formatNumber(val, 1)} GB`
                : item.staleOnly
                  ? (mode === 'used' ? `${formatNumber(item.rawCdtUsed, 1)} GB 过期` : '采样过期')
                  : '待采样'}
            </span>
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
            {metrics.anyRealtimeDominates && <span>· 含实时流量保护口径</span>}
          </> : <span>
            {metrics.incomplete
              ? `按有效采样 ${metrics.sampledCount}/${metrics.items.length} 节点保护阈值计算，过期与缺样节点未计入`
              : metrics.anyRealtimeDominates
                ? '按单机保护阈值与实时流量较大值计算可用余量'
                : '按单机保护阈值计算可用余量'}
          </span>}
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
          const { node, threshold, rawCdtUsed, cdtStale, rtUsed, used, remain, sampled, staleOnly, isDuty, breached, swatch } = hoveredItem
          const obs = getObsStatusMeta(publicMode && node.status === 'STOPPED_KM' ? 'STOPPED_SC' : node.status)
          const probe = isDuty ? probeOf(node, now, snapshot.stale_after_sec || 180, stale) : null
          const reason = node.eligibility_reasons[0]
          const statusText = isDuty && node.status === 'RUNNING'
            ? '当班'
            : publicMode && node.status === 'NOT_FOUND'
              ? '节点不可用'
              : obs.label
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
                {(publicMode ? node.region : (node.region || node.key)) && (
                  <span className="pool-hc-region mono-meta">{publicMode ? node.region : (node.region || node.key)}</span>
                )}
              </div>
              <span className="pool-hc-status" style={{ color: isDuty ? 'var(--success)' : 'var(--muted-foreground)' }}>
                {statusText}
              </span>
            </div>
            <dl className="pool-hc-grid mono-meta">
              <dt>单机 CDT</dt>
              <dd className={cdtStale ? 'text-warn' : undefined}>
                {rawCdtUsed != null
                  ? `${formatNumber(rawCdtUsed, 1)} / ${formatNumber(threshold, 0)} GB${cdtStale ? '（已过期）' : ''}`
                  : '本月暂无采样'}
              </dd>
              {cdtStale && node.traffic_updated_at && <>
                <dt>上次采样</dt>
                <dd className="text-warn">{formatCompactStamp(node.traffic_updated_at)}</dd>
              </>}
              {rtUsed != null && <>
                <dt>实时流量</dt>
                <dd>{formatNumber(rtUsed, 1)} GB{!publicMode && node.realtime_traffic?.provider ? ` (${node.realtime_traffic.provider})` : ''}</dd>
              </>}
              <dt>保护余量</dt>
              <dd className={!sampled ? 'text-warn' : undefined}>
                {staleOnly
                  ? '未知（采样过期）'
                  : !sampled
                    ? '未知（待采样）'
                    : used! < threshold
                      ? `余 ${formatNumber(remain, 1)} GB`
                      : `已超 ${formatNumber(used! - threshold, 1)} GB`}
              </dd>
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

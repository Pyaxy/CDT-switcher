import type { GlobalState, ObsStatus } from '@/types/api'

export interface BadgeMeta {
  label: string
  shortLabel?: string
  tone: 'emerald' | 'sky' | 'amber' | 'rose' | 'slate'
}

export const GLOBAL_STATE_META: Record<string, BadgeMeta> = {
  STEADY: { label: '运行稳定', shortLabel: '稳定', tone: 'emerald' },
  TRANSITION: { label: '正在切换节点', shortLabel: '切换中', tone: 'sky' },
  BREAKER: { label: '全局保护停机', shortLabel: '已熔断', tone: 'rose' },
  DEGRADED_MULTI: { label: '多台在线收敛中', shortLabel: '多机降级', tone: 'amber' },
  DEGRADED_ZERO: { label: '当前无在线节点', shortLabel: '无在线节点', tone: 'rose' },
  UNKNOWN: { label: '状态确认中', shortLabel: '确认中', tone: 'slate' },
}

export const OBS_STATUS_META: Record<string, BadgeMeta> = {
  RUNNING: { label: '运行中', tone: 'emerald' },
  STARTING: { label: '启动中', tone: 'sky' },
  STOPPING: { label: '停止中', tone: 'amber' },
  STOPPED_SC: { label: '节省停机', tone: 'slate' },
  STOPPED_KM: { label: '常规停机（计费风险）', tone: 'rose' },
  NOT_FOUND: { label: '实例不存在/已回收', tone: 'rose' },
  UNKNOWN: { label: '状态未知', tone: 'slate' },
}

export const STRATEGY_LABELS: Record<string, string> = {
  balanced: '均衡轮换',
  priority: '优先级优先',
}

export const TRANSITION_STEPS = [
  { key: 'T1', title: '资格检查', desc: '校验目标候选资格' },
  { key: 'T2', title: '启动目标', desc: '拉起目标 ECS 实例' },
  { key: 'T3', title: '服务探测', desc: '确认目标端口可用' },
  { key: 'T4', title: '停旧确认', desc: '停止原机并确认节省停机' },
  { key: 'T5', title: '标签收尾', desc: '更新 duty 当班标签' },
] as const

const NODE_COLORS = [
  'var(--chart-primary)',
  'var(--chart-secondary)',
  'var(--chart-tertiary)',
  'var(--chart-quaternary)',
  'var(--chart-quinary)',
]

export function nodeColor(index: number): string {
  return NODE_COLORS[index % NODE_COLORS.length]
}

export function getGlobalStateMeta(state: GlobalState): BadgeMeta {
  return GLOBAL_STATE_META[state] ?? { label: state || '未知状态', tone: 'slate' }
}

export function getObsStatusMeta(status: ObsStatus): BadgeMeta {
  return OBS_STATUS_META[status] ?? { label: status || '未知', tone: 'slate' }
}

export function toneBadgeClasses(tone: BadgeMeta['tone']): string {
  switch (tone) {
    case 'emerald':
      return 'bg-emerald-50 text-emerald-700 ring-emerald-600/20 dark:bg-emerald-500/15 dark:text-emerald-300 dark:ring-emerald-400/25'
    case 'sky':
      return 'bg-sky-50 text-sky-700 ring-sky-600/20 dark:bg-sky-500/15 dark:text-sky-300 dark:ring-sky-400/25'
    case 'amber':
      return 'bg-amber-50 text-amber-800 ring-amber-600/25 dark:bg-amber-500/15 dark:text-amber-300 dark:ring-amber-400/25'
    case 'rose':
      return 'bg-rose-50 text-rose-700 ring-rose-600/25 dark:bg-rose-500/15 dark:text-rose-300 dark:ring-rose-400/30'
    default:
      return 'bg-slate-100 text-slate-600 ring-slate-500/20 dark:bg-slate-800 dark:text-slate-300 dark:ring-slate-600/40'
  }
}

export function toneDotClasses(tone: BadgeMeta['tone']): string {
  switch (tone) {
    case 'emerald':
      return 'bg-emerald-500'
    case 'sky':
      return 'bg-sky-500'
    case 'amber':
      return 'bg-amber-500'
    case 'rose':
      return 'bg-rose-500'
    default:
      return 'bg-slate-400'
  }
}

export function formatNumber(val: number | null | undefined, digits = 2): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—'
  return val.toFixed(digits)
}

export function formatGb(val: number | null | undefined, digits = 2): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—'
  return `${val.toFixed(digits)} GB`
}

export function formatUsd(val: number | null | undefined, currency = 'USD'): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—'
  const sym = currency === 'CNY' ? '¥' : '$'
  return `${sym}${val.toFixed(2)}`
}

export function formatHours(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—'
  return `${val.toFixed(1)} h`
}

export function clampPct(val: number | null | undefined, max: number | null | undefined): number {
  if (val === null || val === undefined || !max || max <= 0 || !Number.isFinite(val)) {
    return 0
  }
  return Math.max(0, Math.min(100, (val / max) * 100))
}

export function progressBarTone(pct: number, isError = false): string {
  if (isError) return 'bg-rose-500'
  if (pct >= 95) return 'bg-rose-500'
  if (pct >= 80) return 'bg-amber-500'
  return 'bg-sky-500'
}

export function parseIsoMs(iso: string | null | undefined): number | null {
  if (!iso) return null
  const ms = Date.parse(iso)
  return Number.isFinite(ms) ? ms : null
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const ms = parseIsoMs(iso)
  if (ms === null) return iso
  const d = new Date(ms)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

export function formatShortTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const ms = parseIsoMs(iso)
  if (ms === null) return iso
  const d = new Date(ms)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

export function formatRelativeAge(iso: string | null | undefined, nowMs: number): string {
  const ms = parseIsoMs(iso)
  if (ms === null) return '暂无'
  const diffSec = Math.max(0, Math.floor((nowMs - ms) / 1000))
  if (diffSec < 5) return '刚刚'
  if (diffSec < 60) return `${diffSec} 秒前`
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)} 小时前`
  return `${Math.floor(diffSec / 86400)} 天前`
}

export function formatDurationSec(totalSec: number): string {
  const s = Math.max(0, Math.floor(totalSec))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const sec = s % 60
  if (h > 0) return `${h}h ${m}m ${sec}s`
  if (m > 0) return `${m}m ${sec}s`
  return `${sec}s`
}

export function formatCountdown(targetIso: string | null | undefined, nowMs: number): string | null {
  const ms = parseIsoMs(targetIso)
  if (ms === null) return null
  const remSec = Math.ceil((ms - nowMs) / 1000)
  if (remSec <= 0) return null
  return formatDurationSec(remSec)
}

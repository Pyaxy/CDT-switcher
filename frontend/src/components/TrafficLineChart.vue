<script setup lang="ts">
import { computed, ref } from 'vue'
import type { TrafficSeries } from '@/types/api'
import { CHART_COLORS, formatDateTime, formatGb, parseIsoMs } from '@/utils/format'

const props = withDefaults(
  defineProps<{
    series: TrafficSeries[]
    thresholdGb?: number | null
    height?: number
    compact?: boolean
    showLegend?: boolean
  }>(),
  {
    thresholdGb: null,
    height: 280,
    compact: false,
    showLegend: true,
  }
)

const hiddenKeys = ref<Set<string>>(new Set())
const hoverIdx = ref<number | null>(null)
const hoverRatio = ref<number | null>(null)

function toggleSeries(key: string) {
  const next = new Set(hiddenKeys.value)
  if (next.has(key)) {
    next.delete(key)
  } else {
    next.add(key)
  }
  hiddenKeys.value = next
}

const padLeft = computed(() => (props.compact ? 42 : 52))
const padRight = 18
const padTop = 18
const padBottom = computed(() => (props.compact ? 24 : 30))
const vbWidth = 760
const vbHeight = computed(() => props.height)
const plotW = computed(() => vbWidth - padLeft.value - padRight)
const plotH = computed(() => vbHeight.value - padTop - padBottom.value)

interface ParsedPoint {
  ts: string
  ms: number
  gb: number
}

interface ParsedSeries {
  account: string
  name: string
  color: string
  visible: boolean
  points: ParsedPoint[]
}

const parsedSeries = computed<ParsedSeries[]>(() =>
  props.series.map((s, idx) => {
    const pts: ParsedPoint[] = []
    for (const p of s.points || []) {
      const ms = parseIsoMs(p.ts)
      if (ms !== null && Number.isFinite(p.gb)) {
        pts.push({ ts: p.ts, ms, gb: p.gb })
      }
    }
    pts.sort((a, b) => a.ms - b.ms)
    return {
      account: s.account,
      name: s.name || s.account,
      color: CHART_COLORS[idx % CHART_COLORS.length],
      visible: !hiddenKeys.value.has(s.account),
      points: pts,
    }
  })
)

const visibleSeries = computed(() =>
  parsedSeries.value.filter((s) => s.visible && s.points.length > 0)
)

const timeBounds = computed(() => {
  let min = Infinity
  let max = -Infinity
  for (const s of visibleSeries.value) {
    for (const p of s.points) {
      if (p.ms < min) min = p.ms
      if (p.ms > max) max = p.ms
    }
  }
  if (!Number.isFinite(min) || !Number.isFinite(max)) {
    const now = Date.now()
    return { min: now - 86400_000, max: now }
  }
  if (min === max) {
    return { min: min - 3600_000, max: max + 3600_000 }
  }
  return { min, max }
})

const yMax = computed(() => {
  let maxVal = props.thresholdGb && props.thresholdGb > 0 ? props.thresholdGb * 1.08 : 10
  for (const s of visibleSeries.value) {
    for (const p of s.points) {
      if (p.gb > maxVal) maxVal = p.gb * 1.08
    }
  }
  if (maxVal <= 10) return Math.ceil(maxVal)
  const step = maxVal > 200 ? 50 : maxVal > 80 ? 20 : 10
  return Math.ceil(maxVal / step) * step
})

function xFor(ms: number): number {
  const span = timeBounds.value.max - timeBounds.value.min || 1
  return padLeft.value + ((ms - timeBounds.value.min) / span) * plotW.value
}

function yFor(gb: number): number {
  const ratio = Math.max(0, Math.min(1, gb / (yMax.value || 1)))
  return padTop + (1 - ratio) * plotH.value
}

const yTicks = computed(() => {
  const count = props.compact ? 3 : 4
  const ticks: Array<{ val: number; y: number }> = []
  for (let i = 0; i <= count; i++) {
    const val = (yMax.value / count) * i
    ticks.push({ val, y: yFor(val) })
  }
  return ticks
})

const xTicks = computed(() => {
  const count = props.compact ? 3 : 5
  const { min, max } = timeBounds.value
  const ticks: Array<{ ms: number; x: number; label: string }> = []
  for (let i = 0; i <= count; i++) {
    const ms = min + ((max - min) * i) / count
    const d = new Date(ms)
    const pad = (n: number) => String(n).padStart(2, '0')
    const label = `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
    ticks.push({ ms, x: xFor(ms), label })
  }
  return ticks
})

function buildPath(pts: ParsedPoint[]): string {
  if (!pts.length) return ''
  return pts
    .map((p, idx) => `${idx === 0 ? 'M' : 'L'}${xFor(p.ms).toFixed(1)},${yFor(p.gb).toFixed(1)}`)
    .join(' ')
}

function buildAreaPath(pts: ParsedPoint[]): string {
  if (pts.length < 2) return ''
  const line = buildPath(pts)
  const lastX = xFor(pts[pts.length - 1].ms).toFixed(1)
  const firstX = xFor(pts[0].ms).toFixed(1)
  const baseY = (padTop + plotH.value).toFixed(1)
  return `${line} L${lastX},${baseY} L${firstX},${baseY} Z`
}

const thresholdY = computed(() => {
  if (!props.thresholdGb || props.thresholdGb <= 0) return null
  return yFor(props.thresholdGb)
})

// Hover nearest time
const hoverData = computed(() => {
  if (hoverRatio.value === null || !visibleSeries.value.length) return null
  const { min, max } = timeBounds.value
  const targetMs = min + hoverRatio.value * (max - min)

  const items: Array<{
    account: string
    name: string
    color: string
    gb: number
    ts: string
    x: number
    y: number
  }> = []

  let snapMs = targetMs
  let bestDist = Infinity

  for (const s of visibleSeries.value) {
    let closest = s.points[0]
    let minD = Math.abs(closest.ms - targetMs)
    for (const p of s.points) {
      const d = Math.abs(p.ms - targetMs)
      if (d < minD) {
        minD = d
        closest = p
      }
    }
    if (minD < bestDist) {
      bestDist = minD
      snapMs = closest.ms
    }
    items.push({
      account: s.account,
      name: s.name,
      color: s.color,
      gb: closest.gb,
      ts: closest.ts,
      x: xFor(closest.ms),
      y: yFor(closest.gb),
    })
  }

  return {
    x: xFor(snapMs),
    timeLabel: formatDateTime(new Date(snapMs).toISOString()),
    items,
  }
})

function onMouseMove(evt: MouseEvent) {
  const el = evt.currentTarget as SVGSVGElement | null
  if (!el) return
  const rect = el.getBoundingClientRect()
  const relX = ((evt.clientX - rect.left) / rect.width) * vbWidth
  const ratio = (relX - padLeft.value) / plotW.value
  if (ratio < -0.02 || ratio > 1.02) {
    hoverRatio.value = null
    return
  }
  hoverRatio.value = Math.max(0, Math.min(1, ratio))
  hoverIdx.value = 1
}

function onMouseLeave() {
  hoverRatio.value = null
  hoverIdx.value = null
}

const hasAnyData = computed(() =>
  parsedSeries.value.some((s) => s.points.length > 0)
)
</script>

<template>
  <div>
    <!-- Legend -->
    <div
      v-if="showLegend && parsedSeries.length > 0"
      class="mb-3 flex flex-wrap items-center gap-2"
    >
      <button
        v-for="s in parsedSeries"
        :key="s.account"
        type="button"
        class="inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-xs font-medium transition"
        :class="
          s.visible
            ? 'border-slate-200 bg-white text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200'
            : 'border-slate-200/60 bg-slate-50 text-slate-400 line-through opacity-60 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-500'
        "
        @click="toggleSeries(s.account)"
      >
        <span
          class="h-2.5 w-2.5 rounded-full"
          :style="{ backgroundColor: s.color }"
        />
        <span>{{ s.name }}</span>
        <span class="font-mono text-[10px] text-slate-400">({{ s.account }})</span>
      </button>

      <div
        v-if="thresholdGb && thresholdGb > 0"
        class="ml-auto inline-flex items-center gap-1.5 text-xs text-rose-600 dark:text-rose-400"
      >
        <span class="inline-block h-0 w-4 border-t-2 border-dashed border-rose-500" />
        <span class="tabular-nums">阈值 {{ formatGb(thresholdGb, 0) }}</span>
      </div>
    </div>

    <!-- Empty state -->
    <div
      v-if="!hasAnyData"
      class="flex flex-col items-center justify-center rounded-lg border border-dashed border-slate-200 py-10 text-sm text-slate-400 dark:border-slate-800 dark:text-slate-500"
    >
      暂无该时间段的流量记录
    </div>

    <!-- SVG Chart -->
    <div v-else class="relative select-none">
      <svg
        :viewBox="`0 0 ${vbWidth} ${vbHeight}`"
        class="h-auto w-full overflow-visible"
        @mousemove="onMouseMove"
        @mouseleave="onMouseLeave"
      >
        <!-- Horizontal grid lines + Y labels -->
        <g v-for="t in yTicks" :key="t.val">
          <line
            :x1="padLeft"
            :x2="vbWidth - padRight"
            :y1="t.y"
            :y2="t.y"
            class="stroke-slate-200 dark:stroke-slate-800"
            stroke-width="1"
          />
          <text
            :x="padLeft - 8"
            :y="t.y + 3.5"
            text-anchor="end"
            class="fill-slate-400 font-mono text-[10px] dark:fill-slate-500"
          >
            {{ Math.round(t.val) }}G
          </text>
        </g>

        <!-- X labels -->
        <g v-for="(xt, i) in xTicks" :key="i">
          <text
            :x="xt.x"
            :y="vbHeight - 6"
            :text-anchor="i === 0 ? 'start' : i === xTicks.length - 1 ? 'end' : 'middle'"
            class="fill-slate-400 font-mono text-[10px] dark:fill-slate-500"
          >
            {{ xt.label }}
          </text>
        </g>

        <!-- Threshold reference line -->
        <g v-if="thresholdY !== null">
          <line
            :x1="padLeft"
            :x2="vbWidth - padRight"
            :y1="thresholdY"
            :y2="thresholdY"
            stroke="#f43f5e"
            stroke-width="1.4"
            stroke-dasharray="5 4"
            opacity="0.8"
          />
        </g>

        <!-- Optional subtle area fill when single series -->
        <path
          v-if="visibleSeries.length === 1 && visibleSeries[0].points.length > 1"
          :d="buildAreaPath(visibleSeries[0].points)"
          :fill="visibleSeries[0].color"
          opacity="0.1"
        />

        <!-- Series lines -->
        <g v-for="s in visibleSeries" :key="s.account">
          <path
            :d="buildPath(s.points)"
            fill="none"
            :stroke="s.color"
            stroke-width="2"
            stroke-linejoin="round"
            stroke-linecap="round"
          />
          <circle
            v-if="s.points.length === 1"
            :cx="xFor(s.points[0].ms)"
            :cy="yFor(s.points[0].gb)"
            r="3.5"
            :fill="s.color"
          />
        </g>

        <!-- Hover guide + dots -->
        <g v-if="hoverData">
          <line
            :x1="hoverData.x"
            :x2="hoverData.x"
            :y1="padTop"
            :y2="padTop + plotH"
            class="stroke-slate-400 dark:stroke-slate-500"
            stroke-width="1"
            stroke-dasharray="3 3"
          />
          <circle
            v-for="item in hoverData.items"
            :key="item.account"
            :cx="item.x"
            :cy="item.y"
            r="4"
            :fill="item.color"
            class="stroke-white dark:stroke-slate-900"
            stroke-width="1.5"
          />
        </g>
      </svg>

      <!-- Floating Tooltip -->
      <div
        v-if="hoverData"
        class="pointer-events-none absolute top-2 z-10 min-w-[175px] rounded-lg border border-slate-200 bg-white/95 px-3 py-2 text-xs shadow-lg backdrop-blur dark:border-slate-700 dark:bg-slate-900/95"
        :style="{
          left: hoverRatio !== null && hoverRatio > 0.62 ? 'auto' : `${Math.min(72, Math.max(8, (hoverData.x / vbWidth) * 100))}%`,
          right: hoverRatio !== null && hoverRatio > 0.62 ? `${Math.min(72, Math.max(4, 100 - (hoverData.x / vbWidth) * 100))}%` : 'auto',
        }"
      >
        <div class="mb-1.5 font-mono text-[11px] font-medium text-slate-500 dark:text-slate-400">
          {{ hoverData.timeLabel }}
        </div>
        <div class="space-y-1">
          <div
            v-for="item in hoverData.items"
            :key="item.account"
            class="flex items-center justify-between gap-4"
          >
            <span class="flex items-center gap-1.5 text-slate-700 dark:text-slate-200">
              <span
                class="h-2 w-2 rounded-full"
                :style="{ backgroundColor: item.color }"
              />
              <span class="truncate max-w-[110px]">{{ item.name }}</span>
            </span>
            <span class="font-mono font-semibold text-slate-900 tabular-nums dark:text-white">
              {{ formatGb(item.gb, 2) }}
            </span>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

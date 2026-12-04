<script setup lang="ts">
import { computed, ref } from 'vue'
import type { MonthlyAnalyticsResponse } from '@/types/api'
import { CHART_COLORS, formatGb, formatHours, formatUsd } from '@/utils/format'

export type MonthlyMetric = 'runtime_hours' | 'peak_traffic_gb' | 'billing_usd'

const props = defineProps<{
  data: MonthlyAnalyticsResponse
  metric: MonthlyMetric
}>()

const hoveredMonthIdx = ref<number | null>(null)

const vbWidth = 760
const vbHeight = 270
const padLeft = 56
const padRight = 16
const padTop = 18
const padBottom = 32
const plotW = vbWidth - padLeft - padRight
const plotH = vbHeight - padTop - padBottom

const accounts = computed(() =>
  props.data.accounts.map((a, idx) => ({
    ...a,
    color: CHART_COLORS[idx % CHART_COLORS.length],
  }))
)

const months = computed(() => props.data.months || [])

function getVal(month: string, key: string): number {
  const row = props.data.data?.[month]?.[key]
  if (!row) return 0
  const v = row[props.metric]
  return typeof v === 'number' && Number.isFinite(v) ? Math.max(0, v) : 0
}

function formatMetricVal(val: number): string {
  if (props.metric === 'runtime_hours') return formatHours(val)
  if (props.metric === 'peak_traffic_gb') return formatGb(val, 2)
  return formatUsd(val)
}

function formatAxisTick(val: number): string {
  if (props.metric === 'runtime_hours') return `${Math.round(val)}h`
  if (props.metric === 'peak_traffic_gb') return `${Math.round(val)}G`
  return `$${val >= 10 ? Math.round(val) : val.toFixed(1)}`
}

const yMax = computed(() => {
  let max = 0
  for (const m of months.value) {
    for (const a of accounts.value) {
      const v = getVal(m, a.key)
      if (v > max) max = v
    }
  }
  if (max <= 0) {
    return props.metric === 'billing_usd' ? 10 : 100
  }
  const scaled = max * 1.15
  if (props.metric === 'billing_usd' && scaled < 10) {
    return Math.ceil(scaled * 2) / 2
  }
  const step = scaled > 200 ? 50 : scaled > 50 ? 20 : scaled > 10 ? 5 : 2
  return Math.ceil(scaled / step) * step
})

const yTicks = computed(() => {
  const ticks: Array<{ val: number; y: number }> = []
  for (let i = 0; i <= 4; i++) {
    const val = (yMax.value / 4) * i
    const y = padTop + (1 - val / yMax.value) * plotH
    ticks.push({ val, y })
  }
  return ticks
})

const barGroups = computed(() => {
  const mCount = months.value.length || 1
  const aCount = accounts.value.length || 1
  const groupSpan = plotW / mCount
  const groupInnerW = Math.min(groupSpan * 0.72, aCount * 30 + (aCount - 1) * 4)
  const barGap = aCount > 1 ? 4 : 0
  const barW = Math.max(6, (groupInnerW - barGap * (aCount - 1)) / aCount)

  return months.value.map((month, mIdx) => {
    const groupCenterX = padLeft + groupSpan * (mIdx + 0.5)
    const startX = groupCenterX - groupInnerW / 2
    const bars = accounts.value.map((acc, aIdx) => {
      const val = getVal(month, acc.key)
      const h = (val / (yMax.value || 1)) * plotH
      return {
        key: acc.key,
        name: acc.name,
        color: acc.color,
        val,
        x: startX + aIdx * (barW + barGap),
        y: padTop + plotH - h,
        w: barW,
        h: Math.max(val > 0 ? 2 : 0, h),
      }
    })
    return {
      month,
      mIdx,
      centerX: groupCenterX,
      groupX: padLeft + groupSpan * mIdx,
      groupW: groupSpan,
      bars,
    }
  })
})

const hoveredGroup = computed(() =>
  hoveredMonthIdx.value !== null ? barGroups.value[hoveredMonthIdx.value] ?? null : null
)
</script>

<template>
  <div>
    <!-- Legend -->
    <div v-if="accounts.length > 0" class="mb-3 flex flex-wrap items-center gap-3">
      <div
        v-for="a in accounts"
        :key="a.key"
        class="inline-flex items-center gap-1.5 text-xs text-slate-600 dark:text-slate-300"
      >
        <span class="h-2.5 w-2.5 rounded-xs" :style="{ backgroundColor: a.color }" />
        <span>{{ a.name }}</span>
        <span class="font-mono text-[10px] text-slate-400">({{ a.key }})</span>
      </div>
    </div>

    <div
      v-if="months.length === 0 || accounts.length === 0"
      class="flex items-center justify-center rounded-lg border border-dashed border-slate-200 py-10 text-sm text-slate-400 dark:border-slate-800"
    >
      暂无月度统计数据
    </div>

    <div v-else class="relative select-none">
      <svg :viewBox="`0 0 ${vbWidth} ${vbHeight}`" class="h-auto w-full overflow-visible">
        <!-- Grid lines -->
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
            {{ formatAxisTick(t.val) }}
          </text>
        </g>

        <!-- Groups -->
        <g
          v-for="g in barGroups"
          :key="g.month"
          class="cursor-pointer"
          @mouseenter="hoveredMonthIdx = g.mIdx"
          @mouseleave="hoveredMonthIdx = null"
        >
          <rect
            :x="g.groupX"
            :y="padTop"
            :width="g.groupW"
            :height="plotH"
            :class="
              hoveredMonthIdx === g.mIdx
                ? 'fill-slate-100/80 dark:fill-slate-800/50'
                : 'fill-transparent'
            "
          />
          <rect
            v-for="b in g.bars"
            :key="b.key"
            :x="b.x"
            :y="b.y"
            :width="b.w"
            :height="b.h"
            rx="3"
            :fill="b.color"
            :opacity="hoveredMonthIdx === null || hoveredMonthIdx === g.mIdx ? 0.92 : 0.45"
          />
          <text
            :x="g.centerX"
            :y="vbHeight - 8"
            text-anchor="middle"
            class="fill-slate-500 font-mono text-[11px] dark:fill-slate-400"
          >
            {{ g.month }}
          </text>
        </g>
      </svg>

      <!-- Tooltip -->
      <div
        v-if="hoveredGroup"
        class="pointer-events-none absolute top-2 z-10 min-w-[170px] rounded-lg border border-slate-200 bg-white/95 px-3 py-2 text-xs shadow-lg backdrop-blur dark:border-slate-700 dark:bg-slate-900/95"
        :style="{
          left: hoveredGroup.mIdx > barGroups.length / 2 ? 'auto' : `${Math.min(72, Math.max(8, (hoveredGroup.centerX / vbWidth) * 100))}%`,
          right: hoveredGroup.mIdx > barGroups.length / 2 ? `${Math.min(72, Math.max(6, 100 - (hoveredGroup.centerX / vbWidth) * 100))}%` : 'auto',
        }"
      >
        <div class="mb-1.5 font-mono text-[11px] font-semibold text-slate-600 dark:text-slate-300">
          {{ hoveredGroup.month }}
        </div>
        <div class="space-y-1">
          <div
            v-for="b in hoveredGroup.bars"
            :key="b.key"
            class="flex items-center justify-between gap-4"
          >
            <span class="flex items-center gap-1.5 text-slate-700 dark:text-slate-200">
              <span class="h-2 w-2 rounded-xs" :style="{ backgroundColor: b.color }" />
              <span class="truncate max-w-[110px]">{{ b.name }}</span>
            </span>
            <span class="font-mono font-semibold text-slate-900 tabular-nums dark:text-white">
              {{ formatMetricVal(b.val) }}
            </span>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

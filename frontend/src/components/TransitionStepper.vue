<script setup lang="ts">
import { computed } from 'vue'
import type { TransitionInfo } from '@/types/api'
import {
  formatDurationSec,
  parseIsoMs,
  TRANSITION_STEPS,
} from '@/utils/format'
import Icon from './Icon.vue'

const props = defineProps<{
  transition: TransitionInfo
  nowMs: number
  resolveName: (key: string | null | undefined) => string
}>()

const currentIndex = computed(() => {
  const step = props.transition.step ?? ''
  return TRANSITION_STEPS.findIndex((s) => s.key === step)
})

const elapsedText = computed(() => {
  const startMs = parseIsoMs(props.transition.started_at)
  if (startMs === null) return null
  return formatDurationSec(Math.max(0, Math.floor((props.nowMs - startMs) / 1000)))
})

function stepState(idx: number): 'done' | 'active' | 'pending' {
  if (currentIndex.value < 0) return 'pending'
  if (idx < currentIndex.value) return 'done'
  if (idx === currentIndex.value) return 'active'
  return 'pending'
}
</script>

<template>
  <section
    class="rounded-xl border border-sky-200/80 bg-white p-4 shadow-xs dark:border-sky-500/30 dark:bg-slate-900"
  >
    <div class="flex flex-wrap items-center justify-between gap-2 pb-3.5 border-b border-slate-100 dark:border-slate-800">
      <div class="flex flex-wrap items-center gap-2">
        <span
          class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-semibold ring-1 ring-inset"
          :class="
            transition.breaker
              ? 'bg-rose-50 text-rose-700 ring-rose-600/20 dark:bg-rose-500/15 dark:text-rose-300'
              : 'bg-sky-50 text-sky-700 ring-sky-600/20 dark:bg-sky-500/15 dark:text-sky-300'
          "
        >
          <span
            class="h-1.5 w-1.5 rounded-full animate-pulse-dot"
            :class="transition.breaker ? 'bg-rose-500' : 'bg-sky-500'"
          />
          {{ transition.breaker ? '全局保护停机流程' : '切换流水线执行中' }}
        </span>
        <span class="text-sm font-medium text-slate-800 dark:text-slate-100">
          <span class="font-mono text-slate-600 dark:text-slate-300">
            {{ transition.from ? resolveName(transition.from) : '无当班' }}
          </span>
          <span class="mx-1.5 text-slate-400">→</span>
          <span class="font-mono text-sky-700 dark:text-sky-300">
            {{ transition.to ? resolveName(transition.to) : '停机终态' }}
          </span>
        </span>
      </div>

      <div class="flex flex-wrap items-center gap-2 text-xs text-slate-500 dark:text-slate-400 tabular-nums">
        <span
          v-if="transition.reason_label || transition.reason"
          class="rounded-md bg-slate-100 px-2 py-0.5 text-slate-700 dark:bg-slate-800 dark:text-slate-300"
        >
          原因：{{ transition.reason_label || transition.reason }}
        </span>
        <span
          v-if="elapsedText"
          class="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-slate-700 dark:bg-slate-800 dark:text-slate-300"
        >
          已耗时 {{ elapsedText }}
        </span>
        <span
          v-if="transition.nostock_attempts && transition.nostock_attempts > 0"
          class="rounded-md bg-amber-50 px-2 py-0.5 font-medium text-amber-700 ring-1 ring-inset ring-amber-600/20 dark:bg-amber-500/15 dark:text-amber-300"
        >
          库存不足重试 {{ transition.nostock_attempts }} 次
        </span>
      </div>
    </div>

    <ol class="mt-4 grid grid-cols-1 gap-2.5 sm:grid-cols-5">
      <li
        v-for="(step, idx) in TRANSITION_STEPS"
        :key="step.key"
        class="relative flex items-start gap-2.5 rounded-lg border p-2.5 transition"
        :class="{
          'border-emerald-200 bg-emerald-50/50 dark:border-emerald-500/30 dark:bg-emerald-500/10':
            stepState(idx) === 'done',
          'border-sky-400 bg-sky-50/70 shadow-xs dark:border-sky-400/60 dark:bg-sky-500/15':
            stepState(idx) === 'active',
          'border-slate-200/80 bg-slate-50/50 opacity-70 dark:border-slate-800 dark:bg-slate-950/40':
            stepState(idx) === 'pending',
        }"
      >
        <div
          class="flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-xs font-bold tabular-nums"
          :class="{
            'bg-emerald-500 text-white': stepState(idx) === 'done',
            'bg-sky-600 text-white ring-4 ring-sky-500/20': stepState(idx) === 'active',
            'bg-slate-200 text-slate-600 dark:bg-slate-800 dark:text-slate-400':
              stepState(idx) === 'pending',
          }"
        >
          <Icon v-if="stepState(idx) === 'done'" name="check" :size="13" />
          <span v-else>{{ step.key }}</span>
        </div>
        <div class="min-w-0 flex-1">
          <div class="flex items-center justify-between gap-1">
            <span class="text-xs font-semibold text-slate-900 dark:text-slate-100">
              {{ step.key }} {{ step.title }}
            </span>
          </div>
          <p class="mt-0.5 text-[11px] leading-snug text-slate-500 dark:text-slate-400">
            <template
              v-if="
                step.key === 'T3' &&
                stepState(idx) === 'active' &&
                transition.probe_required
              "
            >
              探测进度
              <span class="font-mono font-semibold text-sky-700 dark:text-sky-300">
                {{ transition.probe_ok ?? 0 }}/{{ transition.probe_required }}
              </span>
            </template>
            <template v-else>
              {{ step.desc }}
            </template>
          </p>
        </div>
      </li>
    </ol>
  </section>
</template>

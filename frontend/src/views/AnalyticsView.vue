<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { api } from '@/api/client'
import { useAppState } from '@/composables/useAppState'
import type {
  MonthlyAnalyticsResponse,
  TrafficAnalyticsResponse,
} from '@/types/api'
import { formatGb, formatHours, formatUsd } from '@/utils/format'
import Icon from '@/components/Icon.vue'
import MonthlyBarChart, {
  type MonthlyMetric,
} from '@/components/MonthlyBarChart.vue'
import TrafficLineChart from '@/components/TrafficLineChart.vue'

const { authMe } = useAppState()

const range = ref<'7d' | '30d' | 'month'>('7d')
const trafficData = ref<TrafficAnalyticsResponse | null>(null)
const trafficLoading = ref(false)
const trafficError = ref<string | null>(null)

const monthsCount = ref(6)
const metric = ref<MonthlyMetric>('runtime_hours')
const monthlyData = ref<MonthlyAnalyticsResponse | null>(null)
const monthlyLoading = ref(false)
const monthlyError = ref<string | null>(null)

async function loadTraffic() {
  trafficLoading.value = true
  trafficError.value = null
  try {
    trafficData.value = await api.getTrafficAnalytics(range.value)
  } catch (err) {
    trafficError.value = err instanceof Error ? err.message : '加载流量趋势失败'
  } finally {
    trafficLoading.value = false
  }
}

async function loadMonthly() {
  monthlyLoading.value = true
  monthlyError.value = null
  try {
    monthlyData.value = await api.getMonthlyAnalytics(monthsCount.value)
  } catch (err) {
    monthlyError.value = err instanceof Error ? err.message : '加载月度统计失败'
  } finally {
    monthlyLoading.value = false
  }
}

watch(range, () => {
  void loadTraffic()
})

watch(monthsCount, () => {
  void loadMonthly()
})

onMounted(() => {
  void loadTraffic()
  void loadMonthly()
})

function formatCell(month: string, key: string): string {
  const entry = monthlyData.value?.data?.[month]?.[key]
  if (!entry) return '—'
  if (metric.value === 'runtime_hours') return formatHours(entry.runtime_hours)
  if (metric.value === 'peak_traffic_gb') return formatGb(entry.peak_traffic_gb, 2)
  return formatUsd(entry.billing_usd)
}
</script>

<template>
  <div class="space-y-5">
    <!-- Traffic Trend Section -->
    <section class="rounded-xl border border-slate-200/80 bg-white p-4 shadow-xs sm:p-5 dark:border-slate-800 dark:bg-slate-900">
      <div class="mb-4 flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 class="text-sm font-semibold text-slate-900 dark:text-white">
            流量趋势曲线
          </h2>
          <p class="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
            各账号 CDT 官方采样曲线与月度保护阈值对比，点击图例可隐藏/显示节点
          </p>
        </div>

        <div class="flex items-center gap-2">
          <div class="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5 dark:border-slate-800 dark:bg-slate-950">
            <button
              v-for="opt in ([
                { id: '7d', label: '近 7 天' },
                { id: '30d', label: '近 30 天' },
                { id: 'month', label: '本月' },
              ] as const)"
              :key="opt.id"
              type="button"
              class="rounded-md px-3 py-1 text-xs font-medium transition"
              :class="
                range === opt.id
                  ? 'bg-white text-slate-900 shadow-xs dark:bg-slate-800 dark:text-white'
                  : 'text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200'
              "
              @click="range = opt.id"
            >
              {{ opt.label }}
            </button>
          </div>
          <button
            type="button"
            class="rounded-lg border border-slate-200 p-1.5 text-slate-500 hover:bg-slate-50 dark:border-slate-800 dark:text-slate-400 dark:hover:bg-slate-800"
            title="重新加载流量趋势"
            @click="loadTraffic"
          >
            <Icon name="refresh" :size="14" :class="trafficLoading ? 'animate-spin' : ''" />
          </button>
        </div>
      </div>

      <div v-if="trafficLoading && !trafficData" class="h-64 animate-pulse rounded-lg bg-slate-100 dark:bg-slate-800/60" />
      <div
        v-else-if="trafficError"
        class="rounded-lg border border-rose-200 bg-rose-50 px-4 py-6 text-center text-xs text-rose-700 dark:border-rose-500/30 dark:bg-rose-500/15 dark:text-rose-200"
      >
        {{ trafficError }}
      </div>
      <TrafficLineChart
        v-else-if="trafficData"
        :series="trafficData.series"
        :threshold-gb="trafficData.threshold_gb"
        :height="290"
      />
    </section>

    <!-- Monthly Comparison Section -->
    <section class="rounded-xl border border-slate-200/80 bg-white p-4 shadow-xs sm:p-5 dark:border-slate-800 dark:bg-slate-900">
      <div class="mb-4 flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 class="text-sm font-semibold text-slate-900 dark:text-white">
            月度多节点横向对比
          </h2>
          <p class="mt-0.5 text-xs text-slate-500 dark:text-slate-400">
            按自然月统计各受管节点的累计运行时长、峰值流量与账单金额
          </p>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <div class="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5 dark:border-slate-800 dark:bg-slate-950">
            <button
              type="button"
              class="rounded-md px-2.5 py-1 text-xs font-medium transition"
              :class="
                metric === 'runtime_hours'
                  ? 'bg-white text-slate-900 shadow-xs dark:bg-slate-800 dark:text-white'
                  : 'text-slate-500 hover:text-slate-800 dark:text-slate-400'
              "
              @click="metric = 'runtime_hours'"
            >
              运行时长 (h)
            </button>
            <button
              type="button"
              class="rounded-md px-2.5 py-1 text-xs font-medium transition"
              :class="
                metric === 'peak_traffic_gb'
                  ? 'bg-white text-slate-900 shadow-xs dark:bg-slate-800 dark:text-white'
                  : 'text-slate-500 hover:text-slate-800 dark:text-slate-400'
              "
              @click="metric = 'peak_traffic_gb'"
            >
              峰值流量 (GB)
            </button>
            <button
              type="button"
              class="rounded-md px-2.5 py-1 text-xs font-medium transition"
              :class="
                metric === 'billing_usd'
                  ? 'bg-white text-slate-900 shadow-xs dark:bg-slate-800 dark:text-white'
                  : 'text-slate-500 hover:text-slate-800 dark:text-slate-400'
              "
              :title="authMe?.billing_enabled ? undefined : '账单模块未启用时历史值可能为空'"
              @click="metric = 'billing_usd'"
            >
              账单 (USD)
            </button>
          </div>

          <select
            v-model.number="monthsCount"
            class="rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200"
          >
            <option :value="3">近 3 个月</option>
            <option :value="6">近 6 个月</option>
            <option :value="12">近 12 个月</option>
          </select>
        </div>
      </div>

      <div v-if="monthlyLoading && !monthlyData" class="h-64 animate-pulse rounded-lg bg-slate-100 dark:bg-slate-800/60" />
      <div
        v-else-if="monthlyError"
        class="rounded-lg border border-rose-200 bg-rose-50 px-4 py-6 text-center text-xs text-rose-700 dark:border-rose-500/30 dark:bg-rose-500/15 dark:text-rose-200"
      >
        {{ monthlyError }}
      </div>
      <template v-else-if="monthlyData">
        <MonthlyBarChart :data="monthlyData" :metric="metric" />

        <!-- Tabular Matrix -->
        <div
          v-if="monthlyData.months.length > 0 && monthlyData.accounts.length > 0"
          class="mt-5 overflow-x-auto rounded-lg border border-slate-200/80 dark:border-slate-800"
        >
          <table class="min-w-full divide-y divide-slate-200 text-left text-xs dark:divide-slate-800">
            <thead class="bg-slate-50 text-[11px] font-semibold text-slate-500 dark:bg-slate-950/60 dark:text-slate-400">
              <tr>
                <th class="px-3.5 py-2.5">月份</th>
                <th
                  v-for="ac in monthlyData.accounts"
                  :key="ac.key"
                  class="px-3.5 py-2.5 text-right"
                >
                  {{ ac.name }}
                  <span class="font-mono text-[10px] text-slate-400">({{ ac.key }})</span>
                </th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100 font-mono tabular-nums dark:divide-slate-800">
              <tr
                v-for="m in [...monthlyData.months].reverse()"
                :key="m"
                class="hover:bg-slate-50/70 dark:hover:bg-slate-800/40"
              >
                <td class="px-3.5 py-2 font-medium text-slate-700 dark:text-slate-300">
                  {{ m }}
                </td>
                <td
                  v-for="ac in monthlyData.accounts"
                  :key="ac.key"
                  class="px-3.5 py-2 text-right text-slate-800 dark:text-slate-200"
                >
                  {{ formatCell(m, ac.key) }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </section>
  </div>
</template>

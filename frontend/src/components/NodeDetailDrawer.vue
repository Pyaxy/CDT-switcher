<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '@/api/client'
import { useAppState } from '@/composables/useAppState'
import { useToast } from '@/composables/useToast'
import type { AccountStatus, TrafficSeries } from '@/types/api'
import {
  formatCountdown,
  formatDateTime,
  formatGb,
  formatHours,
  formatUsd,
  getObsStatusMeta,
  toneBadgeClasses,
  toneDotClasses,
} from '@/utils/format'
import Icon from './Icon.vue'
import TrafficLineChart from './TrafficLineChart.vue'

const props = defineProps<{
  account: AccountStatus | null
  isDuty: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'request-switch', key: string): void
}>()

const { authMe, nowMs, triggerFastPolling } = useAppState()
const toast = useToast()

const trendSeries = ref<TrafficSeries[]>([])
const trendThreshold = ref<number | null>(null)
const trendLoading = ref(false)
const trendError = ref<string | null>(null)
const refreshingBill = ref(false)

async function loadMiniTrend(key: string) {
  trendLoading.value = true
  trendError.value = null
  try {
    const res = await api.getTrafficAnalytics('7d')
    trendThreshold.value = res.threshold_gb
    trendSeries.value = (res.series || []).filter((s) => s.account === key)
  } catch (err) {
    trendError.value = err instanceof Error ? err.message : '加载节点流量趋势失败'
  } finally {
    trendLoading.value = false
  }
}

watch(
  () => props.account?.key,
  (key) => {
    if (key) {
      void loadMiniTrend(key)
    } else {
      trendSeries.value = []
    }
  },
  { immediate: true }
)

const statusMeta = computed(() =>
  getObsStatusMeta(props.account?.status ?? 'UNKNOWN')
)

const backoffRemain = computed(() =>
  formatCountdown(props.account?.backoff_until, nowMs.value)
)

interface ProductRow {
  label: string
  detail: string
}

const formattedProducts = computed<{ text: string | null; rows: ProductRow[] }>(() => {
  const raw = props.account?.billing?.products
  if (raw === null || raw === undefined || raw === '') {
    return { text: null, rows: [] }
  }
  if (typeof raw === 'string') {
    const trimmed = raw.trim()
    if (trimmed.startsWith('[') || trimmed.startsWith('{')) {
      try {
        const parsed = JSON.parse(trimmed)
        return normalizeStructuredProducts(parsed)
      } catch {
        // fall through to text display
      }
    }
    return { text: trimmed, rows: [] }
  }
  return normalizeStructuredProducts(raw)
})

function normalizeStructuredProducts(
  val: unknown
): { text: string | null; rows: ProductRow[] } {
  if (Array.isArray(val)) {
    const rows: ProductRow[] = val.map((item, idx) => {
      if (item && typeof item === 'object') {
        const rec = item as Record<string, unknown>
        const name = String(
          rec.product ?? rec.ProductName ?? rec.name ?? rec.code ?? `项目 #${idx + 1}`
        )
        const amount =
          rec.amount ?? rec.PretaxAmount ?? rec.cost ?? rec.usd ?? rec.value
        const detail =
          amount !== undefined && amount !== null
            ? typeof amount === 'number'
              ? formatUsd(amount)
              : String(amount)
            : JSON.stringify(rec)
        return { label: name, detail }
      }
      return { label: `项目 #${idx + 1}`, detail: String(item) }
    })
    return { text: null, rows }
  }
  if (val && typeof val === 'object') {
    const rows = Object.entries(val as Record<string, unknown>).map(([k, v]) => ({
      label: k,
      detail: typeof v === 'number' ? formatUsd(v) : String(v ?? '—'),
    }))
    return { text: null, rows }
  }
  return { text: String(val), rows: [] }
}

async function onRefreshNodeBilling() {
  if (!props.account || refreshingBill.value) return
  refreshingBill.value = true
  try {
    const res = await api.actionRefreshBilling(props.account.key)
    toast.success('已触发账单刷新', res.message || `正在刷新 ${props.account.name} 的账单`)
    triggerFastPolling(20000)
  } catch (err) {
    toast.error('刷新账单失败', err instanceof Error ? err.message : undefined)
  } finally {
    refreshingBill.value = false
  }
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="account"
      class="fixed inset-0 z-40 flex justify-end bg-slate-950/50 backdrop-blur-xs"
      @click.self="emit('close')"
    >
      <div
        class="flex h-full w-full max-w-xl flex-col border-l border-slate-200 bg-white shadow-2xl dark:border-slate-800 dark:bg-slate-900"
      >
        <!-- Header -->
        <div class="flex items-start justify-between gap-3 border-b border-slate-200 px-5 py-4 dark:border-slate-800">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <h2 class="truncate text-base font-bold text-slate-900 dark:text-white">
                {{ account.name }}
              </h2>
              <span class="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-xs text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                {{ account.key }}
              </span>
              <span
                v-if="isDuty"
                class="rounded-full bg-sky-600 px-2 py-0.5 text-[11px] font-semibold text-white"
              >
                当班
              </span>
            </div>
            <div class="mt-1.5 flex flex-wrap items-center gap-2">
              <span
                class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium ring-1 ring-inset"
                :class="toneBadgeClasses(statusMeta.tone)"
              >
                <span class="h-1.5 w-1.5 rounded-full" :class="toneDotClasses(statusMeta.tone)" />
                {{ statusMeta.label }}
              </span>
              <span v-if="account.region" class="font-mono text-xs text-slate-500 dark:text-slate-400">
                {{ account.region }}
              </span>
              <span
                v-if="account.priority !== undefined && account.priority !== null"
                class="text-xs text-slate-500 dark:text-slate-400"
              >
                优先级 {{ account.priority }}
              </span>
            </div>
          </div>

          <button
            type="button"
            class="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700 dark:hover:bg-slate-800 dark:hover:text-slate-200"
            aria-label="关闭详情"
            @click="emit('close')"
          >
            <Icon name="close" :size="18" />
          </button>
        </div>

        <!-- Body -->
        <div class="flex-1 space-y-5 overflow-y-auto px-5 py-4">
          <!-- STOPPED_KM or Recycling Alerts -->
          <div
            v-if="account.status === 'STOPPED_KM'"
            class="flex items-start gap-2.5 rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-800 dark:border-rose-500/30 dark:bg-rose-500/15 dark:text-rose-200"
          >
            <Icon name="alert" :size="16" class="mt-0.5 shrink-0 text-rose-600 dark:text-rose-400" />
            <div>
              <div class="font-semibold">常规停机计费风险 (STOPPED_KM)</div>
              <p class="mt-0.5 opacity-90">
                该实例当前处于常规停机（KeepCharging）而非节省停机，可能仍在持续产生计算费用。
              </p>
            </div>
          </div>

          <div
            v-if="account.lock_recycling"
            class="flex items-start gap-2.5 rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800 dark:border-amber-500/30 dark:bg-amber-500/15 dark:text-amber-200"
          >
            <Icon name="alert" :size="16" class="mt-0.5 shrink-0" />
            <div>该抢占式实例已收到阿里云回收预警（LockReason=Recycling）。</div>
          </div>

          <!-- Instance Metadata -->
          <section>
            <h3 class="mb-2.5 text-xs font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
              实例与网络元数据
            </h3>
            <dl class="grid grid-cols-2 gap-2.5 rounded-xl border border-slate-200/80 bg-slate-50/70 p-3.5 text-xs dark:border-slate-800 dark:bg-slate-950/60">
              <div>
                <dt class="text-slate-500 dark:text-slate-400">实例 ID</dt>
                <dd class="mt-0.5 font-mono font-medium text-slate-900 break-all dark:text-slate-100">
                  {{ account.instance_id || '—' }}
                </dd>
              </div>
              <div>
                <dt class="text-slate-500 dark:text-slate-400">弹性公网 IP (EIP)</dt>
                <dd class="mt-0.5 font-mono font-medium text-slate-900 dark:text-slate-100">
                  {{ account.eip || '—' }}
                </dd>
              </div>
              <div>
                <dt class="text-slate-500 dark:text-slate-400">探测端口</dt>
                <dd class="mt-0.5 font-mono font-medium text-slate-900 dark:text-slate-100">
                  {{ account.service_port ?? '—' }}
                </dd>
              </div>
              <div>
                <dt class="text-slate-500 dark:text-slate-400">EIP 绑定状态</dt>
                <dd class="mt-0.5 font-medium">
                  <span
                    :class="
                      account.eip_bound
                        ? 'text-emerald-600 dark:text-emerald-400'
                        : 'text-slate-500 dark:text-slate-400'
                    "
                  >
                    {{ account.eip_bound ? '已绑定到实例' : '未绑定 / 未确认' }}
                  </span>
                </dd>
              </div>
              <div>
                <dt class="text-slate-500 dark:text-slate-400">ECS 当班标签 (duty=on)</dt>
                <dd class="mt-0.5 font-medium">
                  <span
                    :class="
                      account.duty_on
                        ? 'text-sky-600 dark:text-sky-400'
                        : 'text-slate-500 dark:text-slate-400'
                    "
                  >
                    {{ account.duty_on ? '已标记 duty=on' : '未标记' }}
                  </span>
                </dd>
              </div>
              <div>
                <dt class="text-slate-500 dark:text-slate-400">最近观测时间</dt>
                <dd class="mt-0.5 font-mono text-slate-700 dark:text-slate-300">
                  {{ formatDateTime(account.observed_at) }}
                </dd>
              </div>
            </dl>
          </section>

          <!-- Eligibility & Backoff -->
          <section>
            <h3 class="mb-2.5 text-xs font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
              候选资格与运行状态
            </h3>
            <div class="rounded-xl border border-slate-200/80 p-3.5 text-xs dark:border-slate-800">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span
                  class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 font-medium ring-1 ring-inset"
                  :class="
                    account.eligibility_reasons.length === 0
                      ? toneBadgeClasses('emerald')
                      : toneBadgeClasses('amber')
                  "
                >
                  {{ account.eligibility_reasons.length === 0 ? '满足候选资格' : '暂不满足候选资格' }}
                </span>
                <span class="font-mono text-slate-600 dark:text-slate-300 tabular-nums">
                  本月运行时长：{{ formatHours(account.runtime_hours) }} / {{ formatHours(account.runtime_limit_hours) }}
                </span>
              </div>

              <ul
                v-if="account.eligibility_reasons.length > 0"
                class="mt-2.5 list-disc space-y-1 pl-4 text-amber-700 dark:text-amber-300"
              >
                <li v-for="r in account.eligibility_reasons" :key="r">{{ r }}</li>
              </ul>

              <div
                v-if="backoffRemain"
                class="mt-2.5 rounded-md bg-amber-50 px-2.5 py-1.5 font-mono text-amber-800 dark:bg-amber-500/15 dark:text-amber-300"
              >
                失败退避冷却剩余：{{ backoffRemain }}（截止 {{ formatDateTime(account.backoff_until) }}）
              </div>
            </div>
          </section>

          <!-- 7d Mini Traffic Chart -->
          <section>
            <div class="mb-2.5 flex items-center justify-between">
              <h3 class="text-xs font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
                近 7 天流量趋势
              </h3>
              <span class="inline-flex items-center gap-1.5 font-mono text-xs text-slate-500 tabular-nums dark:text-slate-400">
                <span>CDT 官方：{{ formatGb(account.traffic_gb) }} / {{ formatGb(account.traffic_threshold_gb, 0) }}</span>
                <span
                  v-if="account.traffic_gb != null && account.traffic_current_month === false"
                  class="rounded bg-amber-50 px-1.5 py-0.5 font-sans text-[10px] font-semibold text-amber-700 ring-1 ring-inset ring-amber-600/20 dark:bg-amber-500/15 dark:text-amber-300"
                >
                  上月旧采样
                </span>
              </span>
            </div>
            <div class="rounded-xl border border-slate-200/80 p-3 dark:border-slate-800">
              <div v-if="trendLoading" class="py-10 text-center text-xs text-slate-400">
                加载趋势数据中...
              </div>
              <div v-else-if="trendError" class="py-8 text-center text-xs text-rose-500">
                {{ trendError }}
              </div>
              <TrafficLineChart
                v-else
                :series="trendSeries"
                :threshold-gb="trendThreshold ?? account.traffic_threshold_gb"
                :height="190"
                :compact="true"
                :show-legend="false"
              />
            </div>
          </section>

          <!-- Billing Breakdown -->
          <section v-if="authMe?.billing_enabled || account.billing">
            <div class="mb-2.5 flex items-center justify-between">
              <h3 class="text-xs font-semibold tracking-wider text-slate-500 uppercase dark:text-slate-400">
                月度账单明细
              </h3>
              <button
                v-if="!authMe?.read_only && authMe?.billing_enabled"
                type="button"
                :disabled="refreshingBill"
                class="inline-flex items-center gap-1 rounded-md border border-slate-200 px-2 py-1 text-xs font-medium text-slate-600 hover:bg-slate-50 disabled:opacity-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
                @click="onRefreshNodeBilling"
              >
                <Icon name="refresh" :size="12" :class="refreshingBill ? 'animate-spin' : ''" />
                刷新该节点账单
              </button>
            </div>

            <div class="rounded-xl border border-slate-200/80 p-3.5 text-xs dark:border-slate-800">
              <template v-if="account.billing">
                <div class="grid grid-cols-3 gap-2 pb-3 border-b border-slate-100 dark:border-slate-800">
                  <div>
                    <div class="text-slate-500 dark:text-slate-400">当前账单</div>
                    <div class="mt-0.5 font-mono text-sm font-bold text-slate-900 dark:text-white">
                      {{ formatUsd(account.billing.amount, account.billing.currency || 'USD') }}
                    </div>
                  </div>
                  <div>
                    <div class="text-slate-500 dark:text-slate-400">本月高水位</div>
                    <div class="mt-0.5 font-mono text-sm font-semibold text-slate-700 dark:text-slate-200">
                      {{ formatUsd(account.billing.highwater, account.billing.currency || 'USD') }}
                    </div>
                  </div>
                  <div>
                    <div class="text-slate-500 dark:text-slate-400">保护阈值</div>
                    <div class="mt-0.5 font-mono text-sm font-semibold text-slate-700 dark:text-slate-200">
                      {{ formatUsd(account.billing.threshold_usd, account.billing.currency || 'USD') }}
                    </div>
                  </div>
                </div>

                <div
                  v-if="account.billing.error"
                  class="mt-2.5 rounded-md bg-rose-50 px-2.5 py-1.5 text-rose-700 dark:bg-rose-500/15 dark:text-rose-300"
                >
                  {{ account.billing.error }}
                </div>

                <div
                  v-if="account.billing.summary"
                  class="mt-2.5 whitespace-pre-wrap rounded-md bg-slate-50 p-2.5 font-mono text-[11px] leading-relaxed text-slate-700 dark:bg-slate-950 dark:text-slate-300"
                >
                  {{ account.billing.summary }}
                </div>

                <div v-if="formattedProducts.rows.length > 0" class="mt-3">
                  <div class="mb-1.5 font-medium text-slate-600 dark:text-slate-300">
                    分产品明细
                  </div>
                  <div class="divide-y divide-slate-100 rounded-lg border border-slate-200/70 dark:divide-slate-800 dark:border-slate-800">
                    <div
                      v-for="row in formattedProducts.rows"
                      :key="row.label"
                      class="flex items-center justify-between gap-3 px-3 py-1.5"
                    >
                      <span class="text-slate-600 dark:text-slate-300">{{ row.label }}</span>
                      <span class="font-mono font-medium text-slate-900 dark:text-slate-100">
                        {{ row.detail }}
                      </span>
                    </div>
                  </div>
                </div>

                <div v-else-if="formattedProducts.text" class="mt-3">
                  <div class="mb-1.5 font-medium text-slate-600 dark:text-slate-300">
                    分产品明细
                  </div>
                  <pre class="overflow-x-auto whitespace-pre-wrap rounded-lg bg-slate-50 p-2.5 font-mono text-[11px] leading-relaxed text-slate-700 dark:bg-slate-950 dark:text-slate-300">{{ formattedProducts.text }}</pre>
                </div>

                <div class="mt-2.5 text-[11px] text-slate-400">
                  账单采样时间：{{ formatDateTime(account.billing.queried_at) }}
                </div>
              </template>
              <div v-else class="py-3 text-center text-slate-400">
                暂无账单快照
              </div>
            </div>
          </section>
        </div>

        <!-- Footer Actions -->
        <div class="flex items-center justify-between border-t border-slate-200 px-5 py-3.5 dark:border-slate-800">
          <button
            type="button"
            class="rounded-lg border border-slate-200 px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
            @click="emit('close')"
          >
            关闭
          </button>
          <button
            v-if="!authMe?.read_only"
            type="button"
            :disabled="isDuty && account.status === 'RUNNING'"
            class="inline-flex items-center gap-1.5 rounded-lg bg-sky-600 px-4 py-2 text-xs font-semibold text-white hover:bg-sky-700 disabled:cursor-not-allowed disabled:opacity-45"
            @click="emit('request-switch', account.key)"
          >
            <Icon name="switch" :size="14" />
            {{ isDuty && account.status === 'RUNNING' ? '当前正在当班' : '切换到此节点' }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { api } from '@/api/client'
import { useAppState } from '@/composables/useAppState'
import { useToast } from '@/composables/useToast'
import type { AccountStatus } from '@/types/api'
import {
  clampPct,
  formatCountdown,
  formatGb,
  formatHours,
  formatRelativeAge,
  formatUsd,
  getObsStatusMeta,
  progressBarTone,
  toneBadgeClasses,
  toneDotClasses,
} from '@/utils/format'
import ConfirmModal from '@/components/ConfirmModal.vue'
import Icon from '@/components/Icon.vue'
import NodeDetailDrawer from '@/components/NodeDetailDrawer.vue'

const { authMe, status, nowMs, triggerFastPolling } = useAppState()
const toast = useToast()

const viewMode = ref<'cards' | 'table'>('cards')
const selectedKey = ref<string | null>(null)
const switchTargetKey = ref<string | null>(null)
const switching = ref(false)

const accounts = computed(() => status.value?.accounts ?? [])

const selectedAccount = computed<AccountStatus | null>(() => {
  if (!selectedKey.value) return null
  return accounts.value.find((a) => a.key === selectedKey.value) ?? null
})

const switchTargetAccount = computed<AccountStatus | null>(() => {
  if (!switchTargetKey.value) return null
  return accounts.value.find((a) => a.key === switchTargetKey.value) ?? null
})

function requestSwitch(key: string) {
  switchTargetKey.value = key
}

async function confirmSwitch() {
  if (!switchTargetKey.value || switching.value) return
  switching.value = true
  try {
    const res = await api.actionSwitch(switchTargetKey.value)
    toast.success('已发起定向切换', res.message || `目标节点：${switchTargetKey.value}`)
    switchTargetKey.value = null
    triggerFastPolling(30000)
  } catch (err) {
    toast.error('发起切换失败', err instanceof Error ? err.message : undefined)
  } finally {
    switching.value = false
  }
}
</script>

<template>
  <div class="space-y-4">
    <!-- Toolbar -->
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
        <span>共 <strong class="font-mono text-slate-800 dark:text-slate-200">{{ accounts.length }}</strong> 个受管节点</span>
        <span>·</span>
        <span>
          候选可用
          <strong class="font-mono text-emerald-600 dark:text-emerald-400">
            {{ accounts.filter((a) => a.eligibility_reasons.length === 0).length }}
          </strong>
        </span>
      </div>

      <div class="inline-flex rounded-lg border border-slate-200 bg-white p-0.5 dark:border-slate-800 dark:bg-slate-900">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-md px-2.5 py-1.5 text-xs font-medium transition"
          :class="
            viewMode === 'cards'
              ? 'bg-slate-100 text-slate-900 dark:bg-slate-800 dark:text-white'
              : 'text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200'
          "
          @click="viewMode = 'cards'"
        >
          <Icon name="grid" :size="14" />
          卡片视图
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-md px-2.5 py-1.5 text-xs font-medium transition"
          :class="
            viewMode === 'table'
              ? 'bg-slate-100 text-slate-900 dark:bg-slate-800 dark:text-white'
              : 'text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200'
          "
          @click="viewMode = 'table'"
        >
          <Icon name="table" :size="14" />
          表格视图
        </button>
      </div>
    </div>

    <!-- Card View -->
    <div
      v-if="viewMode === 'cards'"
      class="grid grid-cols-1 gap-4 lg:grid-cols-2"
    >
      <article
        v-for="ac in accounts"
        :key="ac.key"
        class="flex flex-col rounded-xl border bg-white p-4 shadow-xs transition dark:bg-slate-900"
        :class="
          ac.status === 'STOPPED_KM'
            ? 'border-rose-400 ring-1 ring-rose-400/40 dark:border-rose-500/60'
            : status?.duty === ac.key
              ? 'border-sky-300 dark:border-sky-500/50'
              : 'border-slate-200/80 dark:border-slate-800'
        "
      >
        <!-- Header -->
        <div class="flex flex-wrap items-start justify-between gap-2 pb-3 border-b border-slate-100 dark:border-slate-800">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <h3 class="truncate text-base font-bold text-slate-900 dark:text-white">
                {{ ac.name }}
              </h3>
              <span class="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-xs text-slate-600 dark:bg-slate-800 dark:text-slate-300">
                {{ ac.key }}
              </span>
              <span
                v-if="status?.duty === ac.key"
                class="rounded-full bg-sky-600 px-2 py-0.5 text-[11px] font-semibold text-white"
              >
                当班
              </span>
            </div>
            <div class="mt-1 flex flex-wrap items-center gap-2 text-xs text-slate-500 dark:text-slate-400">
              <span v-if="ac.region" class="font-mono">{{ ac.region }}</span>
              <span v-if="ac.priority !== null && ac.priority !== undefined">优先级 {{ ac.priority }}</span>
              <span v-if="ac.eip" class="font-mono">{{ ac.eip }}</span>
            </div>
          </div>

          <span
            class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-semibold ring-1 ring-inset"
            :class="toneBadgeClasses(getObsStatusMeta(ac.status).tone)"
          >
            <span class="h-1.5 w-1.5 rounded-full" :class="toneDotClasses(getObsStatusMeta(ac.status).tone)" />
            {{ getObsStatusMeta(ac.status).label }}
          </span>
        </div>

        <!-- STOPPED_KM inline banner -->
        <div
          v-if="ac.status === 'STOPPED_KM'"
          class="mt-3 flex items-center gap-2 rounded-lg bg-rose-50 px-3 py-2 text-xs font-medium text-rose-700 ring-1 ring-inset ring-rose-600/20 dark:bg-rose-500/15 dark:text-rose-200"
        >
          <Icon name="alert" :size="15" class="shrink-0" />
          常规停机未生效节省停机，存在持续计费风险！
        </div>

        <!-- Progress Bars -->
        <div class="mt-3.5 space-y-3 text-xs">
          <!-- CDT Official Traffic -->
          <div>
            <div class="mb-1 flex items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-1.5 font-medium text-slate-700 dark:text-slate-300">
                <span>CDT 官方流量</span>
                <span
                  v-if="ac.traffic_gb != null && ac.traffic_current_month === false"
                  class="rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700 ring-1 ring-inset ring-amber-600/20 dark:bg-amber-500/15 dark:text-amber-300"
                >
                  上月旧采样
                </span>
                <span
                  v-if="ac.traffic_stale"
                  class="rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700 dark:bg-amber-500/15 dark:text-amber-300"
                >
                  已过期
                </span>
                <span
                  v-if="ac.traffic_error"
                  class="rounded bg-rose-50 px-1.5 py-0.5 text-[10px] font-semibold text-rose-700 dark:bg-rose-500/15 dark:text-rose-300"
                  :title="ac.traffic_error"
                >
                  查询失败
                </span>
              </div>
              <span class="font-mono text-slate-700 tabular-nums dark:text-slate-200">
                {{ formatGb(ac.traffic_gb) }} / {{ formatGb(ac.traffic_threshold_gb, 0) }}
              </span>
            </div>
            <div class="h-2 w-full overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
              <div
                class="h-full rounded-full transition-all"
                :class="progressBarTone(clampPct(ac.traffic_gb, ac.traffic_threshold_gb), Boolean(ac.traffic_error))"
                :style="{ width: `${clampPct(ac.traffic_gb, ac.traffic_threshold_gb)}%` }"
              />
            </div>
          </div>

          <!-- Komari Realtime Traffic -->
          <div v-if="ac.realtime_traffic">
            <div class="mb-1 flex items-center justify-between gap-2">
              <div class="flex items-center gap-1.5 font-medium text-slate-700 dark:text-slate-300">
                <span>{{ ac.realtime_traffic.provider || 'Komari' }} 实时流量</span>
                <span
                  v-if="ac.realtime_traffic.stale"
                  class="rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700 dark:bg-amber-500/15 dark:text-amber-300"
                >
                  过期
                </span>
                <span
                  v-if="ac.realtime_traffic.error"
                  class="rounded bg-rose-50 px-1.5 py-0.5 text-[10px] font-semibold text-rose-700 dark:bg-rose-500/15 dark:text-rose-300"
                  :title="ac.realtime_traffic.error"
                >
                  异常
                </span>
              </div>
              <span class="font-mono text-slate-700 tabular-nums dark:text-slate-200">
                {{ formatGb(ac.realtime_traffic.gb) }} / {{ formatGb(ac.traffic_threshold_gb, 0) }}
              </span>
            </div>
            <div class="h-2 w-full overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
              <div
                class="h-full rounded-full bg-teal-500 transition-all"
                :class="{
                  'bg-rose-500': clampPct(ac.realtime_traffic.gb, ac.traffic_threshold_gb) >= 95,
                  'bg-amber-500':
                    clampPct(ac.realtime_traffic.gb, ac.traffic_threshold_gb) >= 80 &&
                    clampPct(ac.realtime_traffic.gb, ac.traffic_threshold_gb) < 95,
                }"
                :style="{ width: `${clampPct(ac.realtime_traffic.gb, ac.traffic_threshold_gb)}%` }"
              />
            </div>
          </div>

          <!-- Runtime Progress -->
          <div>
            <div class="mb-1 flex items-center justify-between gap-2">
              <span class="font-medium text-slate-700 dark:text-slate-300">本月运行时长</span>
              <span class="font-mono text-slate-700 tabular-nums dark:text-slate-200">
                {{ formatHours(ac.runtime_hours) }} / {{ formatHours(ac.runtime_limit_hours) }}
              </span>
            </div>
            <div class="h-2 w-full overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
              <div
                class="h-full rounded-full bg-indigo-500 transition-all"
                :class="{
                  'bg-rose-500': clampPct(ac.runtime_hours, ac.runtime_limit_hours) >= 95,
                  'bg-amber-500':
                    clampPct(ac.runtime_hours, ac.runtime_limit_hours) >= 80 &&
                    clampPct(ac.runtime_hours, ac.runtime_limit_hours) < 95,
                }"
                :style="{ width: `${clampPct(ac.runtime_hours, ac.runtime_limit_hours)}%` }"
              />
            </div>
          </div>

          <!-- Billing Progress -->
          <div v-if="authMe?.billing_enabled || ac.billing">
            <div class="mb-1 flex items-center justify-between gap-2">
              <div class="flex items-center gap-1.5 font-medium text-slate-700 dark:text-slate-300">
                <span>本月账单</span>
                <span
                  v-if="ac.billing?.error"
                  class="rounded bg-rose-50 px-1.5 py-0.5 text-[10px] font-semibold text-rose-700 dark:bg-rose-500/15 dark:text-rose-300"
                  :title="ac.billing.error"
                >
                  {{ ac.billing.error }}
                </span>
              </div>
              <span class="font-mono text-slate-700 tabular-nums dark:text-slate-200">
                {{ formatUsd(ac.billing?.amount, ac.billing?.currency || 'USD') }}
                <template v-if="ac.billing?.highwater !== null && ac.billing?.highwater !== undefined">
                  <span class="text-slate-400"> (高水位 {{ formatUsd(ac.billing.highwater) }})</span>
                </template>
                <template v-if="ac.billing?.threshold_usd">
                  / {{ formatUsd(ac.billing.threshold_usd) }}
                </template>
              </span>
            </div>
            <div
              v-if="ac.billing?.threshold_usd"
              class="h-2 w-full overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800"
            >
              <div
                class="h-full rounded-full transition-all"
                :class="
                  progressBarTone(
                    clampPct(
                      ac.billing.highwater ?? ac.billing.amount,
                      ac.billing.threshold_usd
                    )
                  )
                "
                :style="{
                  width: `${clampPct(
                    ac.billing.highwater ?? ac.billing.amount,
                    ac.billing.threshold_usd
                  )}%`,
                }"
              />
            </div>
          </div>
        </div>

        <!-- Eligibility & Backoff -->
        <div class="mt-3.5 flex-1">
          <div class="flex flex-wrap items-center gap-1.5">
            <span
              class="inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-medium ring-1 ring-inset"
              :class="
                ac.eligibility_reasons.length === 0
                  ? toneBadgeClasses('emerald')
                  : toneBadgeClasses('amber')
              "
            >
              {{ ac.eligibility_reasons.length === 0 ? '候选资格正常' : '暂不可候选' }}
            </span>
            <span
              v-if="formatCountdown(ac.backoff_until, nowMs)"
              class="inline-flex items-center rounded-md bg-amber-50 px-2 py-0.5 font-mono text-[11px] font-medium text-amber-800 ring-1 ring-inset ring-amber-600/20 dark:bg-amber-500/15 dark:text-amber-300"
            >
              冷却 {{ formatCountdown(ac.backoff_until, nowMs) }}
            </span>
          </div>
          <div
            v-if="ac.eligibility_reasons.length > 0"
            class="mt-2 flex flex-wrap gap-1.5"
          >
            <span
              v-for="r in ac.eligibility_reasons"
              :key="r"
              class="rounded bg-slate-100 px-2 py-0.5 text-[11px] text-slate-600 dark:bg-slate-800 dark:text-slate-300"
            >
              {{ r }}
            </span>
          </div>
        </div>

        <!-- Card Footer -->
        <div class="mt-4 flex items-center justify-between gap-2 border-t border-slate-100 pt-3 dark:border-slate-800">
          <span class="text-[11px] text-slate-400 tabular-nums">
            观测：{{ formatRelativeAge(ac.observed_at, nowMs) }}
          </span>
          <div class="flex items-center gap-2">
            <button
              type="button"
              class="rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
              @click="selectedKey = ac.key"
            >
              查看详情
            </button>
            <button
              v-if="!authMe?.read_only"
              type="button"
              :disabled="status?.duty === ac.key && ac.status === 'RUNNING'"
              class="inline-flex items-center gap-1 rounded-lg bg-sky-600 px-2.5 py-1.5 text-xs font-semibold text-white hover:bg-sky-700 disabled:cursor-not-allowed disabled:opacity-40"
              @click="requestSwitch(ac.key)"
            >
              <Icon name="switch" :size="13" />
              切换到此节点
            </button>
          </div>
        </div>
      </article>
    </div>

    <!-- Table View -->
    <div
      v-else
      class="overflow-hidden rounded-xl border border-slate-200/80 bg-white shadow-xs dark:border-slate-800 dark:bg-slate-900"
    >
      <div class="overflow-x-auto">
        <table class="min-w-full divide-y divide-slate-200 text-left text-xs dark:divide-slate-800">
          <thead class="bg-slate-50 text-[11px] font-semibold text-slate-500 uppercase dark:bg-slate-950/60 dark:text-slate-400">
            <tr>
              <th class="px-4 py-3">节点 / 区域</th>
              <th class="px-4 py-3">实例状态</th>
              <th class="px-4 py-3">CDT / 实时流量</th>
              <th class="px-4 py-3">本月时长</th>
              <th v-if="authMe?.billing_enabled" class="px-4 py-3">本月账单</th>
              <th class="px-4 py-3">候选资格</th>
              <th class="px-4 py-3 text-right">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100 dark:divide-slate-800">
            <tr
              v-for="ac in accounts"
              :key="ac.key"
              class="hover:bg-slate-50/70 dark:hover:bg-slate-800/40"
              :class="ac.status === 'STOPPED_KM' ? 'bg-rose-50/40 dark:bg-rose-500/5' : ''"
            >
              <td class="px-4 py-3">
                <div class="flex items-center gap-1.5 font-semibold text-slate-900 dark:text-white">
                  <span>{{ ac.name }}</span>
                  <span class="rounded bg-slate-100 px-1 py-0.5 font-mono text-[10px] text-slate-500 dark:bg-slate-800 dark:text-slate-400">
                    {{ ac.key }}
                  </span>
                  <span
                    v-if="status?.duty === ac.key"
                    class="rounded-full bg-sky-600 px-1.5 py-0.5 text-[10px] font-semibold text-white"
                  >
                    当班
                  </span>
                </div>
                <div class="mt-0.5 font-mono text-[11px] text-slate-400">
                  {{ ac.region || '—' }} · P{{ ac.priority ?? 100 }}
                </div>
              </td>
              <td class="px-4 py-3">
                <span
                  class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 font-medium ring-1 ring-inset"
                  :class="toneBadgeClasses(getObsStatusMeta(ac.status).tone)"
                >
                  <span class="h-1.5 w-1.5 rounded-full" :class="toneDotClasses(getObsStatusMeta(ac.status).tone)" />
                  {{ getObsStatusMeta(ac.status).label }}
                </span>
              </td>
              <td class="px-4 py-3 font-mono tabular-nums">
                <div class="flex flex-wrap items-center gap-1.5 text-slate-800 dark:text-slate-200">
                  <span>{{ formatGb(ac.traffic_gb) }} / {{ formatGb(ac.traffic_threshold_gb, 0) }}</span>
                  <span
                    v-if="ac.traffic_gb != null && ac.traffic_current_month === false"
                    class="rounded bg-amber-50 px-1.5 py-0.5 font-sans text-[10px] font-semibold text-amber-700 ring-1 ring-inset ring-amber-600/20 dark:bg-amber-500/15 dark:text-amber-300"
                  >
                    上月旧采样
                  </span>
                </div>
                <div v-if="ac.realtime_traffic" class="mt-0.5 text-[11px] text-teal-600 dark:text-teal-400">
                  实时 {{ formatGb(ac.realtime_traffic.gb) }}
                </div>
              </td>
              <td class="px-4 py-3 font-mono tabular-nums text-slate-700 dark:text-slate-300">
                {{ formatHours(ac.runtime_hours) }} / {{ formatHours(ac.runtime_limit_hours) }}
              </td>
              <td v-if="authMe?.billing_enabled" class="px-4 py-3 font-mono tabular-nums">
                <div class="text-slate-800 dark:text-slate-200">
                  {{ formatUsd(ac.billing?.amount, ac.billing?.currency || 'USD') }}
                </div>
                <div v-if="ac.billing?.threshold_usd" class="text-[11px] text-slate-400">
                  阈值 {{ formatUsd(ac.billing.threshold_usd) }}
                </div>
              </td>
              <td class="px-4 py-3">
                <span
                  v-if="ac.eligibility_reasons.length === 0"
                  class="inline-flex rounded-md px-2 py-0.5 font-medium ring-1 ring-inset"
                  :class="toneBadgeClasses('emerald')"
                >
                  可用
                </span>
                <div v-else class="max-w-[200px] space-y-0.5 text-[11px] text-amber-700 dark:text-amber-300">
                  <div v-for="r in ac.eligibility_reasons" :key="r">{{ r }}</div>
                </div>
              </td>
              <td class="px-4 py-3 text-right whitespace-nowrap">
                <div class="inline-flex items-center gap-1.5">
                  <button
                    type="button"
                    class="rounded-md border border-slate-200 px-2 py-1 font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
                    @click="selectedKey = ac.key"
                  >
                    详情
                  </button>
                  <button
                    v-if="!authMe?.read_only"
                    type="button"
                    :disabled="status?.duty === ac.key && ac.status === 'RUNNING'"
                    class="rounded-md bg-sky-600 px-2 py-1 font-semibold text-white hover:bg-sky-700 disabled:cursor-not-allowed disabled:opacity-40"
                    @click="requestSwitch(ac.key)"
                  >
                    切换
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Detail Drawer -->
    <NodeDetailDrawer
      :account="selectedAccount"
      :is-duty="Boolean(selectedAccount && status?.duty === selectedAccount.key)"
      @close="selectedKey = null"
      @request-switch="requestSwitch"
    />

    <!-- Switch Confirm Modal -->
    <ConfirmModal
      :open="Boolean(switchTargetKey)"
      title="确认切换到目标节点"
      :description="
        switchTargetAccount
          ? `即将把当班节点切换至「${switchTargetAccount.name} (${switchTargetAccount.key})」。系统将按 T1→T5 流水线执行拉起、探测及原节点节省停机。`
          : ''
      "
      confirm-label="确认切换"
      :loading="switching"
      @close="switchTargetKey = null"
      @confirm="confirmSwitch"
    />
  </div>
</template>

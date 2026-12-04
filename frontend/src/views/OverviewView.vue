<script setup lang="ts">
import { computed, ref } from 'vue'
import { api } from '@/api/client'
import { useAppState } from '@/composables/useAppState'
import { useToast } from '@/composables/useToast'
import {
  clampPct,
  formatGb,
  formatHours,
  formatShortTime,
  formatUsd,
  getGlobalStateMeta,
  getObsStatusMeta,
  progressBarTone,
  STRATEGY_LABELS,
  toneBadgeClasses,
  toneDotClasses,
} from '@/utils/format'
import ConfirmModal from '@/components/ConfirmModal.vue'
import Icon from '@/components/Icon.vue'
import TransitionStepper from '@/components/TransitionStepper.vue'

const {
  authMe,
  status,
  statusLoading,
  statusError,
  isSnapshotStale,
  snapshotAgeSec,
  activeTab,
  nowMs,
  triggerFastPolling,
  getAccountDisplayName,
} = useAppState()
const toast = useToast()

const actionBusy = ref<string | null>(null)
const confirmModal = ref<{
  open: boolean
  type: 'switch' | 'breaker' | 'resume'
  title: string
  description: string
  confirmLabel: string
  danger: boolean
  requireText: string
}>({
  open: false,
  type: 'switch',
  title: '',
  description: '',
  confirmLabel: '确认执行',
  danger: false,
  requireText: '',
})

const stateMeta = computed(() =>
  getGlobalStateMeta(status.value?.state ?? 'UNKNOWN')
)

const dutyAccount = computed(() => {
  if (!status.value?.duty) return null
  return status.value.accounts.find((a) => a.key === status.value?.duty) ?? null
})

const summary = computed(() => {
  const s = status.value
  if (!s) return null
  if (s.summary) return s.summary
  const totalAccounts = s.accounts.length
  const eligibleAccounts = s.accounts.filter(
    (a) => a.eligibility_reasons.length === 0
  ).length
  const currentMonthAccounts = s.accounts.filter(
    (a) =>
      a.traffic_gb !== null &&
      a.traffic_gb !== undefined &&
      a.traffic_current_month !== false
  )
  const sampledAccounts = currentMonthAccounts.length
  const missingAccounts = Math.max(0, totalAccounts - sampledAccounts)
  const totalTraffic =
    sampledAccounts > 0
      ? currentMonthAccounts.reduce((acc, a) => acc + (a.traffic_gb ?? 0), 0)
      : null
  const totalThreshold = s.accounts.reduce(
    (acc, a) => acc + (a.traffic_threshold_gb || 0),
    0
  )
  const billingEnabled = Boolean(authMe.value?.billing_enabled)
  const billingAmounts = s.accounts
    .filter((a) => {
      const amount = a.billing?.amount
      const currency = (a.billing?.currency || 'USD').toUpperCase()
      return (
        typeof amount === 'number' &&
        Number.isFinite(amount) &&
        currency === 'USD'
      )
    })
    .map((a) => a.billing!.amount as number)
  const billingSampledAccounts = billingEnabled ? billingAmounts.length : 0
  const billingMissingAccounts = billingEnabled
    ? Math.max(0, totalAccounts - billingSampledAccounts)
    : 0
  const billingIncomplete = billingEnabled && billingMissingAccounts > 0
  const totalBilling =
    billingEnabled && billingSampledAccounts > 0
      ? billingAmounts.reduce((acc, v) => acc + v, 0)
      : null
  const billingGuardEnabled = Boolean(
    authMe.value?.billing_guard_enabled ??
      s.accounts.some(
        (a) => a.billing?.threshold_usd !== null && a.billing?.threshold_usd !== undefined
      )
  )
  const hasStoppedKm = s.accounts.some((a) => a.status === 'STOPPED_KM')
  return {
    total_accounts: totalAccounts,
    eligible_accounts: eligibleAccounts,
    total_traffic_gb: totalTraffic,
    total_traffic_threshold_gb: totalThreshold,
    traffic_sampled_accounts: sampledAccounts,
    traffic_missing_accounts: missingAccounts,
    traffic_incomplete: missingAccounts > 0,
    total_billing_usd: totalBilling,
    billing_sampled_accounts: billingSampledAccounts,
    billing_missing_accounts: billingMissingAccounts,
    billing_incomplete: billingIncomplete,
    billing_enabled: billingEnabled,
    billing_guard_enabled: billingGuardEnabled,
    has_stopped_km: hasStoppedKm,
  }
})

const hasStoppedKm = computed(
  () =>
    Boolean(summary.value?.has_stopped_km) ||
    Boolean(status.value?.accounts.some((a) => a.status === 'STOPPED_KM'))
)

const isBreaker = computed(() => status.value?.state === 'BREAKER')
const shouldHighlightResume = computed(
  () =>
    status.value?.state === 'BREAKER' || status.value?.state === 'DEGRADED_ZERO'
)

const poolTrafficPct = computed(() =>
  clampPct(
    summary.value?.total_traffic_gb,
    summary.value?.total_traffic_threshold_gb
  )
)

const isTrafficPending = computed(
  () =>
    summary.value?.traffic_sampled_accounts === 0 ||
    summary.value?.total_traffic_gb === null ||
    summary.value?.total_traffic_gb === undefined
)

const isTrafficIncomplete = computed(() =>
  Boolean(summary.value?.traffic_incomplete)
)

const trafficSampledCount = computed(
  () => summary.value?.traffic_sampled_accounts ?? 0
)

const trafficTotalAccounts = computed(
  () => summary.value?.total_accounts ?? status.value?.accounts.length ?? 0
)

const isBillingEnabled = computed(() =>
  Boolean(summary.value?.billing_enabled ?? authMe.value?.billing_enabled)
)

const isBillingGuardEnabled = computed(() =>
  Boolean(
    summary.value?.billing_guard_enabled ?? authMe.value?.billing_guard_enabled
  )
)

const billingTotalAccounts = computed(
  () => summary.value?.total_accounts ?? status.value?.accounts.length ?? 0
)

const billingSampledCount = computed(() => {
  if (typeof summary.value?.billing_sampled_accounts === 'number') {
    return summary.value.billing_sampled_accounts
  }
  if (!isBillingEnabled.value) return 0
  return (status.value?.accounts ?? []).filter((a) => {
    const amount = a.billing?.amount
    const currency = (a.billing?.currency || 'USD').toUpperCase()
    return (
      typeof amount === 'number' &&
      Number.isFinite(amount) &&
      currency === 'USD'
    )
  }).length
})

const billingMissingCount = computed(() => {
  if (typeof summary.value?.billing_missing_accounts === 'number') {
    return summary.value.billing_missing_accounts
  }
  if (!isBillingEnabled.value) return 0
  return Math.max(0, billingTotalAccounts.value - billingSampledCount.value)
})

const isBillingPending = computed(
  () =>
    isBillingEnabled.value &&
    (billingSampledCount.value === 0 ||
      summary.value?.total_billing_usd === null ||
      summary.value?.total_billing_usd === undefined)
)

const isBillingIncomplete = computed(() => {
  if (!isBillingEnabled.value) return false
  if (typeof summary.value?.billing_incomplete === 'boolean') {
    return summary.value.billing_incomplete
  }
  return billingMissingCount.value > 0
})

const isBillingPartial = computed(
  () =>
    isBillingEnabled.value &&
    !isBillingPending.value &&
    isBillingIncomplete.value &&
    billingSampledCount.value > 0
)

const recentEvents = computed(() => (status.value?.events || []).slice(0, 5))

function openSwitchConfirm() {
  confirmModal.value = {
    open: true,
    type: 'switch',
    title: '发起自动切换',
    description:
      '系统将依据当前调度策略自动选择最优候选节点执行无感切换（启动目标 → 探测可用 → 节省停机原节点）。',
    confirmLabel: '发起切换',
    danger: false,
    requireText: '',
  }
}

function openResumeConfirm() {
  confirmModal.value = {
    open: true,
    type: 'resume',
    title: '恢复自动调度服务',
    description:
      '将解除全局保护停机或空转状态，并尝试拉起符合候选资格的最佳节点。',
    confirmLabel: '确认恢复',
    danger: false,
    requireText: '',
  }
}

function openBreakerConfirm() {
  confirmModal.value = {
    open: true,
    type: 'breaker',
    title: '触发全局保护停机（熔断）',
    description:
      '所有受管 ECS 实例将被立即执行节省停机，且调度器进入 BREAKER 锁存状态，服务将完全中断直到手动恢复或跨月重置。',
    confirmLabel: '立即全局熔断',
    danger: true,
    requireText: 'CONFIRM',
  }
}

async function onConfirmAction() {
  const kind = confirmModal.value.type
  actionBusy.value = kind
  try {
    let res
    if (kind === 'switch') {
      res = await api.actionSwitch()
      toast.success('已发起自动切换', res.message)
    } else if (kind === 'resume') {
      res = await api.actionResume()
      toast.success('已发起恢复服务', res.message)
    } else {
      res = await api.actionBreaker()
      toast.warning('已触发全局保护停机', res.message)
    }
    confirmModal.value.open = false
    triggerFastPolling(30000)
  } catch (err) {
    toast.error('操作执行失败', err instanceof Error ? err.message : undefined)
  } finally {
    actionBusy.value = null
  }
}

async function onRefreshTraffic() {
  if (actionBusy.value) return
  actionBusy.value = 'refresh-traffic'
  try {
    const res = await api.actionRefreshTraffic()
    toast.success('已发起流量刷新', res.message)
    triggerFastPolling(30000)
  } catch (err) {
    toast.error('刷新流量失败', err instanceof Error ? err.message : undefined)
  } finally {
    actionBusy.value = null
  }
}

async function onRefreshBilling() {
  if (actionBusy.value) return
  actionBusy.value = 'refresh-billing'
  try {
    const res = await api.actionRefreshBilling()
    toast.success('已发起账单刷新', res.message)
    triggerFastPolling(30000)
  } catch (err) {
    toast.error('刷新账单失败', err instanceof Error ? err.message : undefined)
  } finally {
    actionBusy.value = null
  }
}
</script>

<template>
  <div class="space-y-5">
    <!-- Alert Banners -->
    <div v-if="statusError" class="flex items-start gap-3 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800 dark:border-rose-500/30 dark:bg-rose-500/15 dark:text-rose-200">
      <Icon name="alert" :size="18" class="mt-0.5 shrink-0 text-rose-600 dark:text-rose-400" />
      <div class="min-w-0 flex-1">
        <div class="font-semibold">API 连接异常</div>
        <div class="mt-0.5 text-xs opacity-90">{{ statusError }}</div>
      </div>
    </div>

    <div v-if="hasStoppedKm" class="flex items-start gap-3 rounded-xl border border-rose-300 bg-rose-600 px-4 py-3 text-sm text-white shadow-sm dark:border-rose-500/50 dark:bg-rose-600/90">
      <Icon name="shield-alert" :size="18" class="mt-0.5 shrink-0" />
      <div class="min-w-0 flex-1">
        <div class="font-semibold">检测到常规停机计费风险 (STOPPED_KM)</div>
        <div class="mt-0.5 text-xs text-rose-100">
          存在未进入节省停机（StopCharging）的已停止实例，可能仍在产生计算计费，请前往「节点管理」立即排查。
        </div>
      </div>
      <button
        type="button"
        class="shrink-0 rounded-lg bg-white/15 px-3 py-1.5 text-xs font-semibold text-white hover:bg-white/25"
        @click="activeTab = 'nodes'"
      >
        查看节点
      </button>
    </div>

    <div v-if="isBreaker" class="flex items-start gap-3 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-900 dark:border-rose-500/35 dark:bg-rose-500/15 dark:text-rose-200">
      <Icon name="shield-alert" :size="18" class="mt-0.5 shrink-0 text-rose-600 dark:text-rose-400" />
      <div class="min-w-0 flex-1">
        <div class="font-semibold">全局保护停机（BREAKER）已激活</div>
        <div class="mt-0.5 text-xs opacity-90">
          所有受管节点已停止服务以防止超额计费或异常扩散。确认候选节点恢复正常后，可点击「恢复服务」解除保护。
        </div>
      </div>
    </div>

    <div v-if="isSnapshotStale && !statusError" class="flex items-start gap-3 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900 dark:border-amber-500/30 dark:bg-amber-500/15 dark:text-amber-200">
      <Icon name="alert" :size="18" class="mt-0.5 shrink-0 text-amber-600 dark:text-amber-400" />
      <div class="min-w-0 flex-1">
        <div class="font-semibold">状态快照已过期</div>
        <div class="mt-0.5 text-xs opacity-90">
          <template v-if="snapshotAgeSec !== null">
            最近一次巡检快照更新于 {{ snapshotAgeSec }} 秒前（阈值 {{ status?.stale_after_sec ?? 180 }} 秒），请确认主进程巡检线程运行正常。
          </template>
          <template v-else>
            尚未收到首次有效状态快照，调度器可能仍在初始化。
          </template>
        </div>
      </div>
    </div>

    <!-- Loading Skeleton -->
    <div v-if="statusLoading && !status" class="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
      <div v-for="i in 4" :key="i" class="h-28 animate-pulse rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900" />
    </div>

    <template v-else-if="status">
      <!-- 4 KPI Cards -->
      <section class="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <!-- KPI 1: Global State -->
        <div class="rounded-xl border border-slate-200/80 bg-white p-4 shadow-xs dark:border-slate-800 dark:bg-slate-900">
          <div class="flex items-center justify-between text-xs font-medium text-slate-500 dark:text-slate-400">
            <span>全局调度状态</span>
            <span class="font-mono text-[11px] text-slate-400">
              {{ status.scheduling_strategy ? STRATEGY_LABELS[status.scheduling_strategy] || status.scheduling_strategy : '自动调度' }}
            </span>
          </div>
          <div class="mt-2.5 flex items-center gap-2">
            <span
              class="inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-sm font-semibold ring-1 ring-inset"
              :class="toneBadgeClasses(stateMeta.tone)"
            >
              <span
                class="h-2 w-2 rounded-full"
                :class="[
                  toneDotClasses(stateMeta.tone),
                  status.state === 'TRANSITION' ? 'animate-pulse-dot' : '',
                ]"
              />
              {{ stateMeta.label }}
            </span>
          </div>
          <div class="mt-3 flex items-center justify-between text-xs text-slate-500 tabular-nums dark:text-slate-400">
            <span>可用候选节点</span>
            <span class="font-mono font-semibold text-slate-800 dark:text-slate-200">
              {{ summary?.eligible_accounts ?? 0 }} / {{ summary?.total_accounts ?? status.accounts.length }}
            </span>
          </div>
        </div>

        <!-- KPI 2: Active Duty Account -->
        <div class="rounded-xl border border-slate-200/80 bg-white p-4 shadow-xs dark:border-slate-800 dark:bg-slate-900">
          <div class="flex items-center justify-between text-xs font-medium text-slate-500 dark:text-slate-400">
            <span>当前当班节点</span>
            <span v-if="dutyAccount?.region" class="font-mono text-[11px] text-slate-400">
              {{ dutyAccount.region }}
            </span>
          </div>
          <div class="mt-2 flex items-baseline gap-2">
            <span class="truncate text-lg font-bold text-slate-900 dark:text-white">
              {{ dutyAccount ? dutyAccount.name : '无当班节点' }}
            </span>
            <span
              v-if="dutyAccount"
              class="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-xs text-slate-600 dark:bg-slate-800 dark:text-slate-300"
            >
              {{ dutyAccount.key }}
            </span>
          </div>
          <div class="mt-2.5 flex items-center justify-between text-xs text-slate-500 tabular-nums dark:text-slate-400">
            <span class="truncate font-mono">
              {{ dutyAccount?.eip ? `${dutyAccount.eip}${dutyAccount.service_port ? ':' + dutyAccount.service_port : ''}` : '等待节点就绪' }}
            </span>
            <span v-if="dutyAccount" class="shrink-0 font-mono text-slate-700 dark:text-slate-300">
              {{ formatHours(dutyAccount.runtime_hours) }}
            </span>
          </div>
        </div>

        <!-- KPI 3: Total Pool Monthly Traffic -->
        <div class="rounded-xl border border-slate-200/80 bg-white p-4 shadow-xs dark:border-slate-800 dark:bg-slate-900">
          <div class="flex items-center justify-between text-xs font-medium text-slate-500 dark:text-slate-400">
            <span>节点池本月总流量</span>
            <span class="font-mono text-[11px] font-semibold text-slate-700 tabular-nums dark:text-slate-300">
              {{ isTrafficPending ? '—' : `${poolTrafficPct.toFixed(1)}%` }}
            </span>
          </div>
          <div class="mt-2 flex items-baseline gap-1.5 tabular-nums">
            <span
              v-if="isTrafficPending"
              class="text-base font-bold text-amber-600 dark:text-amber-400"
            >
              本月待采集
            </span>
            <span
              v-else
              class="font-mono text-lg font-bold text-slate-900 dark:text-white"
            >
              {{ formatGb(summary?.total_traffic_gb, 2) }}
            </span>
            <span class="font-mono text-xs text-slate-400">
              / {{ formatGb(summary?.total_traffic_threshold_gb, 0) }}
            </span>
          </div>
          <div class="mt-2.5 h-2 w-full overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
            <div
              class="h-full rounded-full transition-all duration-500"
              :class="isTrafficPending ? 'bg-slate-300 dark:bg-slate-700' : progressBarTone(poolTrafficPct)"
              :style="{ width: `${isTrafficPending ? 0 : poolTrafficPct}%` }"
            />
          </div>
          <div
            v-if="isTrafficIncomplete"
            class="mt-1.5 flex items-center gap-1 text-[11px] font-medium text-amber-700 tabular-nums dark:text-amber-300"
          >
            <Icon name="alert" :size="12" class="shrink-0" />
            <span>部分采样（已采 {{ trafficSampledCount }}/{{ trafficTotalAccounts }} 节点）</span>
          </div>
        </div>

        <!-- KPI 4: Monthly Total Billing (or Runtime Pool if billing off) -->
        <div class="rounded-xl border border-slate-200/80 bg-white p-4 shadow-xs dark:border-slate-800 dark:bg-slate-900">
          <template v-if="isBillingEnabled">
            <div class="flex items-center justify-between gap-2 text-xs font-medium text-slate-500 dark:text-slate-400">
              <div class="flex min-w-0 items-center gap-1.5">
                <span class="truncate">{{ isBillingPartial ? '本月账单小计' : '本月汇总账单' }}</span>
                <span
                  v-if="isBillingPartial"
                  class="shrink-0 rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700 ring-1 ring-inset ring-amber-600/20 dark:bg-amber-500/15 dark:text-amber-300"
                >
                  部分小计
                </span>
              </div>
              <span class="shrink-0 font-mono text-[11px] text-slate-400">USD</span>
            </div>
            <div class="mt-2 tabular-nums">
              <span
                v-if="isBillingPending"
                class="text-base font-bold text-amber-600 dark:text-amber-400"
              >
                本月待查询
              </span>
              <span
                v-else
                class="font-mono text-lg font-bold text-slate-900 dark:text-white"
              >
                {{ formatUsd(summary?.total_billing_usd) }}
              </span>
            </div>
            <div :class="isBillingPartial || isBillingPending ? 'mt-2 space-y-1 text-xs' : 'mt-3 text-xs'">
              <div
                v-if="isBillingPartial"
                class="flex items-center gap-1 text-[11px] font-medium text-amber-700 tabular-nums dark:text-amber-300"
              >
                <Icon name="alert" :size="12" class="shrink-0" />
                <span>已查 {{ billingSampledCount }}/{{ billingTotalAccounts }} 节点（缺 {{ billingMissingCount }} 个）</span>
              </div>
              <div
                v-else-if="isBillingPending"
                class="flex items-center gap-1 text-[11px] font-medium text-amber-700 tabular-nums dark:text-amber-300"
              >
                <Icon name="alert" :size="12" class="shrink-0" />
                <span>已查 0/{{ billingTotalAccounts }} 节点</span>
              </div>
              <div class="flex items-center justify-between">
                <span
                  v-if="isBillingGuardEnabled"
                  class="font-medium text-emerald-600 dark:text-emerald-400"
                >
                  账单护栏监控 · 已启用
                </span>
                <span
                  v-else
                  class="text-slate-500 dark:text-slate-400"
                >
                  账单查询 · 仅展示（未设阈值）
                </span>
              </div>
            </div>
          </template>
          <template v-else>
            <div class="flex items-center justify-between text-xs font-medium text-slate-500 dark:text-slate-400">
              <span>本月累计运行时长</span>
              <span class="font-mono text-[11px] text-slate-400">全池汇总</span>
            </div>
            <div class="mt-2 font-mono text-lg font-bold text-slate-900 tabular-nums dark:text-white">
              {{
                formatHours(
                  status.accounts.reduce((acc, a) => acc + (a.runtime_hours || 0), 0)
                )
              }}
            </div>
            <div class="mt-3 flex items-center justify-between text-xs text-slate-500 dark:text-slate-400">
              <span>实时流量融合</span>
              <span :class="authMe?.realtime_traffic_enabled ? 'text-emerald-600 dark:text-emerald-400' : 'text-slate-400'">
                {{ authMe?.realtime_traffic_enabled ? '已启用' : '未启用' }}
              </span>
            </div>
          </template>
        </div>
      </section>

      <!-- Transition Pipeline Stepper -->
      <TransitionStepper
        v-if="status.transition"
        :transition="status.transition"
        :now-ms="nowMs"
        :resolve-name="getAccountDisplayName"
      />

      <!-- Quick Actions Bar -->
      <section class="rounded-xl border border-slate-200/80 bg-white p-4 shadow-xs dark:border-slate-800 dark:bg-slate-900">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div class="flex items-center gap-2">
            <h2 class="text-sm font-semibold text-slate-900 dark:text-white">快捷控制操作</h2>
            <span
              v-if="authMe?.read_only"
              class="rounded-md bg-amber-50 px-2 py-0.5 text-xs font-medium text-amber-700 ring-1 ring-inset ring-amber-600/20 dark:bg-amber-500/15 dark:text-amber-300"
            >
              只读模式 · 控制已禁用
            </span>
          </div>

          <div class="flex flex-wrap items-center gap-2">
            <button
              type="button"
              :disabled="Boolean(authMe?.read_only) || Boolean(actionBusy)"
              class="inline-flex items-center gap-1.5 rounded-lg bg-sky-600 px-3.5 py-2 text-xs font-semibold text-white shadow-xs transition hover:bg-sky-700 disabled:cursor-not-allowed disabled:opacity-45"
              @click="openSwitchConfirm"
            >
              <Icon name="switch" :size="14" />
              自动切换
            </button>

            <button
              type="button"
              :disabled="Boolean(authMe?.read_only) || Boolean(actionBusy)"
              class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-45 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
              @click="onRefreshTraffic"
            >
              <Icon
                name="refresh"
                :size="14"
                :class="actionBusy === 'refresh-traffic' ? 'animate-spin' : ''"
              />
              刷新流量
            </button>

            <button
              v-if="authMe?.billing_enabled"
              type="button"
              :disabled="Boolean(authMe?.read_only) || Boolean(actionBusy)"
              class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-45 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
              @click="onRefreshBilling"
            >
              <Icon name="dollar" :size="14" />
              刷新账单
            </button>

            <button
              type="button"
              :disabled="Boolean(authMe?.read_only) || Boolean(actionBusy)"
              class="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-2 text-xs font-semibold transition disabled:cursor-not-allowed disabled:opacity-45"
              :class="
                shouldHighlightResume
                  ? 'bg-emerald-600 text-white shadow-xs hover:bg-emerald-700 ring-2 ring-emerald-500/30'
                  : 'border border-slate-200 bg-white text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700'
              "
              @click="openResumeConfirm"
            >
              <Icon name="play" :size="14" />
              恢复服务
            </button>

            <button
              type="button"
              :disabled="Boolean(authMe?.read_only) || Boolean(actionBusy)"
              class="inline-flex items-center gap-1.5 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs font-semibold text-rose-700 transition hover:bg-rose-600 hover:text-white disabled:cursor-not-allowed disabled:opacity-45 dark:border-rose-500/30 dark:bg-rose-500/15 dark:text-rose-300 dark:hover:bg-rose-600 dark:hover:text-white"
              @click="openBreakerConfirm"
            >
              <Icon name="shield-alert" :size="14" />
              全局熔断
            </button>
          </div>
        </div>
      </section>

      <!-- Bottom Split: Compact Accounts + Recent 5 Events -->
      <section class="grid grid-cols-1 gap-5 xl:grid-cols-12">
        <!-- Accounts Compact Table -->
        <div class="rounded-xl border border-slate-200/80 bg-white shadow-xs xl:col-span-7 dark:border-slate-800 dark:bg-slate-900">
          <div class="flex items-center justify-between border-b border-slate-100 px-4 py-3 dark:border-slate-800">
            <h2 class="text-sm font-semibold text-slate-900 dark:text-white">节点状态速览</h2>
            <button
              type="button"
              class="text-xs font-medium text-sky-600 hover:text-sky-700 dark:text-sky-400"
              @click="activeTab = 'nodes'"
            >
              全部节点 →
            </button>
          </div>
          <div class="divide-y divide-slate-100 dark:divide-slate-800">
            <div
              v-for="ac in status.accounts"
              :key="ac.key"
              class="flex flex-wrap items-center justify-between gap-3 px-4 py-3 hover:bg-slate-50/70 dark:hover:bg-slate-800/40"
            >
              <div class="min-w-0 flex-1">
                <div class="flex items-center gap-2">
                  <span class="truncate text-sm font-semibold text-slate-900 dark:text-slate-100">
                    {{ ac.name }}
                  </span>
                  <span class="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-500 dark:bg-slate-800 dark:text-slate-400">
                    {{ ac.key }}
                  </span>
                  <span
                    v-if="status.duty === ac.key"
                    class="rounded-full bg-sky-600 px-2 py-0.5 text-[10px] font-semibold text-white"
                  >
                    当班
                  </span>
                  <span
                    class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium ring-1 ring-inset"
                    :class="toneBadgeClasses(getObsStatusMeta(ac.status).tone)"
                  >
                    <span class="h-1.5 w-1.5 rounded-full" :class="toneDotClasses(getObsStatusMeta(ac.status).tone)" />
                    {{ getObsStatusMeta(ac.status).label }}
                  </span>
                </div>
                <div class="mt-1 flex flex-wrap items-center gap-3 text-xs text-slate-500 tabular-nums dark:text-slate-400">
                  <span class="inline-flex items-center gap-1">
                    <span>流量 {{ formatGb(ac.traffic_gb, 1) }} / {{ formatGb(ac.traffic_threshold_gb, 0) }}</span>
                    <span
                      v-if="ac.traffic_gb != null && ac.traffic_current_month === false"
                      class="rounded bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700 ring-1 ring-inset ring-amber-600/20 dark:bg-amber-500/15 dark:text-amber-300"
                    >
                      上月旧采样
                    </span>
                  </span>
                  <span>时长 {{ formatHours(ac.runtime_hours) }} / {{ formatHours(ac.runtime_limit_hours) }}</span>
                  <span v-if="ac.billing?.amount !== null && ac.billing?.amount !== undefined">
                    账单 {{ formatUsd(ac.billing.amount, ac.billing.currency || 'USD') }}
                  </span>
                </div>
              </div>

              <div class="w-28 shrink-0">
                <div class="mb-1 flex justify-between text-[11px] tabular-nums">
                  <span class="text-slate-400">CDT</span>
                  <span class="font-mono font-medium text-slate-700 dark:text-slate-300">
                    {{
                      ac.traffic_gb != null && ac.traffic_current_month === false
                        ? '上月'
                        : `${clampPct(ac.traffic_gb, ac.traffic_threshold_gb).toFixed(0)}%`
                    }}
                  </span>
                </div>
                <div class="h-1.5 w-full overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
                  <div
                    class="h-full rounded-full"
                    :class="
                      ac.traffic_gb != null && ac.traffic_current_month === false
                        ? 'bg-amber-400/75'
                        : progressBarTone(clampPct(ac.traffic_gb, ac.traffic_threshold_gb), ac.traffic_stale)
                    "
                    :style="{ width: `${clampPct(ac.traffic_gb, ac.traffic_threshold_gb)}%` }"
                  />
                </div>
              </div>
            </div>

            <div
              v-if="status.accounts.length === 0"
              class="px-4 py-8 text-center text-xs text-slate-400"
            >
              暂未配置受管账号
            </div>
          </div>
        </div>

        <!-- Recent 5 Events -->
        <div class="rounded-xl border border-slate-200/80 bg-white shadow-xs xl:col-span-5 dark:border-slate-800 dark:bg-slate-900">
          <div class="flex items-center justify-between border-b border-slate-100 px-4 py-3 dark:border-slate-800">
            <h2 class="text-sm font-semibold text-slate-900 dark:text-white">最近系统事件</h2>
            <button
              type="button"
              class="text-xs font-medium text-sky-600 hover:text-sky-700 dark:text-sky-400"
              @click="activeTab = 'activity'"
            >
              完整记录 →
            </button>
          </div>
          <div class="divide-y divide-slate-100 dark:divide-slate-800">
            <div
              v-for="(ev, idx) in recentEvents"
              :key="ev.id ?? `${ev.ts}-${idx}`"
              class="px-4 py-3"
            >
              <div class="flex items-center justify-between gap-2">
                <span class="rounded bg-slate-100 px-1.5 py-0.5 text-[11px] font-medium text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                  {{ ev.kind }}
                </span>
                <span class="font-mono text-[11px] text-slate-400 tabular-nums">
                  {{ formatShortTime(ev.ts) }}
                </span>
              </div>
              <p class="mt-1.5 text-xs leading-relaxed text-slate-700 break-words dark:text-slate-300">
                {{ ev.message }}
              </p>
            </div>
            <div
              v-if="recentEvents.length === 0"
              class="px-4 py-8 text-center text-xs text-slate-400"
            >
              暂无近期事件
            </div>
          </div>
        </div>
      </section>
    </template>

    <ConfirmModal
      :open="confirmModal.open"
      :title="confirmModal.title"
      :description="confirmModal.description"
      :confirm-label="confirmModal.confirmLabel"
      :danger="confirmModal.danger"
      :require-text="confirmModal.requireText"
      :loading="Boolean(actionBusy)"
      @close="confirmModal.open = false"
      @confirm="onConfirmAction"
    />
  </div>
</template>

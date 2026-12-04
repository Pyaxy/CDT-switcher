<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '@/api/client'
import { useAppState } from '@/composables/useAppState'
import { useToast } from '@/composables/useToast'
import type { ConfigResponse } from '@/types/api'
import { STRATEGY_LABELS } from '@/utils/format'
import ConfirmModal from '@/components/ConfirmModal.vue'
import Icon from '@/components/Icon.vue'

const { authMe, checkAuth } = useAppState()
const toast = useToast()

const config = ref<ConfigResponse | null>(null)
const loading = ref(false)
const error = ref<string | null>(null)
const logoutBusy = ref(false)
const confirmLogoutAll = ref(false)

async function loadConfig() {
  loading.value = true
  error.value = null
  try {
    config.value = await api.getConfig()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载配置失败'
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  void loadConfig()
})

const envOverrides = computed<Record<string, string>>(
  () => (config.value?.env_overrides as Record<string, string>) || {}
)

function envTag(path: string): string | null {
  return envOverrides.value[path] ?? null
}

function formatBool(v: unknown): string {
  return v ? '已启用' : '已关闭'
}

function formatVal(v: unknown): string {
  if (v === null || v === undefined || v === '') return '—'
  if (typeof v === 'boolean') return formatBool(v)
  if (Array.isArray(v)) return v.length > 0 ? v.join(', ') : '—'
  return String(v)
}

const accountsList = computed<Array<Record<string, unknown>>>(() => {
  const raw = config.value?.accounts
  if (!raw) return []
  if (Array.isArray(raw)) return raw
  return Object.entries(raw).map(([key, val]) => ({
    key,
    ...(typeof val === 'object' && val ? (val as Record<string, unknown>) : {}),
  }))
})

const thresholdDisplayFields: Array<{ key: string; label: string; unit?: string }> = [
  { key: 'traffic_threshold_gb', label: '月度流量保护阈值', unit: 'GB' },
  { key: 'tmax_hours', label: '月度运行时长上限', unit: 'h' },
  { key: 'patrol_interval_sec', label: '巡检周期', unit: 's' },
  { key: 'traffic_interval_min', label: 'CDT 流量采样间隔', unit: 'min' },
  { key: 'traffic_stale_sec', label: '流量快照过期阈值', unit: 's' },
  { key: 'start_timeout_sec', label: '启动实例超时', unit: 's' },
  { key: 'probe_interval_sec', label: '端口探测间隔', unit: 's' },
  { key: 'probe_required_success', label: '连续探测成功次数' },
  { key: 'probe_timeout_sec', label: '端口探测超时', unit: 's' },
  { key: 'stop_timeout_sec', label: '停机确认超时', unit: 's' },
  { key: 'quota_handover_grace_sec', label: '额度交接宽限期', unit: 's' },
  { key: 'observation_failure_threshold', label: '观测连续失败阈值' },
  { key: 'auto_switch_on_service_down', label: '服务宕机自动切换' },
  { key: 'nostock_backoff_sec', label: '无库存退避序列 (s)' },
  { key: 'traffic_retention_days', label: '流量历史保留天数', unit: '天' },
  { key: 'event_retention_days', label: '事件历史保留天数', unit: '天' },
  { key: 'runtime_retention_months', label: '运行时长保留月数', unit: '月' },
]

async function onLogout(all: boolean) {
  logoutBusy.value = true
  try {
    await api.logout(all)
    confirmLogoutAll.value = false
    toast.success(all ? '已注销所有设备登录态' : '已退出当前登录')
    await checkAuth()
  } catch (err) {
    toast.error('退出登录失败', err instanceof Error ? err.message : undefined)
  } finally {
    logoutBusy.value = false
  }
}
</script>

<template>
  <div class="space-y-5">
    <!-- Phase A Read-Only Notice -->
    <div class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-sky-200/80 bg-sky-50/70 px-4 py-3 text-xs text-sky-900 dark:border-sky-500/30 dark:bg-sky-500/10 dark:text-sky-200">
      <div class="flex items-center gap-2.5">
        <Icon name="info" :size="16" class="shrink-0 text-sky-600 dark:text-sky-400" />
        <span>
          当前页面展示已脱敏的生效运行配置（Phase A 只读视图）。所有密钥与令牌均已在服务端隐藏，在线配置编辑功能将于 Phase B 推出。
        </span>
      </div>
      <button
        type="button"
        class="inline-flex items-center gap-1 rounded-md border border-sky-300/70 bg-white px-2.5 py-1 font-medium text-sky-700 hover:bg-sky-50 dark:border-sky-500/40 dark:bg-slate-900 dark:text-sky-300"
        @click="loadConfig"
      >
        <Icon name="refresh" :size="13" :class="loading ? 'animate-spin' : ''" />
        重新加载
      </button>
    </div>

    <div v-if="loading && !config" class="space-y-4">
      <div v-for="i in 3" :key="i" class="h-40 animate-pulse rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900" />
    </div>

    <div
      v-else-if="error"
      class="rounded-xl border border-rose-200 bg-rose-50 p-6 text-center text-xs text-rose-700 dark:border-rose-500/30 dark:bg-rose-500/15 dark:text-rose-200"
    >
      {{ error }}
    </div>

    <template v-else-if="config">
      <!-- 1. Scheduling & Thresholds -->
      <section class="rounded-xl border border-slate-200/80 bg-white p-4 shadow-xs sm:p-5 dark:border-slate-800 dark:bg-slate-900">
        <div class="mb-3.5 flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-3 dark:border-slate-800">
          <h2 class="text-sm font-semibold text-slate-900 dark:text-white">
            调度策略与运行阈值
          </h2>
          <span class="rounded-md bg-sky-50 px-2.5 py-1 text-xs font-semibold text-sky-700 ring-1 ring-inset ring-sky-600/20 dark:bg-sky-500/15 dark:text-sky-300">
            策略：{{
              STRATEGY_LABELS[String(config.scheduling?.strategy || '')] ||
              formatVal(config.scheduling?.strategy)
            }}
          </span>
        </div>

        <dl class="grid grid-cols-1 gap-3 text-xs sm:grid-cols-2 lg:grid-cols-3">
          <div
            v-for="field in thresholdDisplayFields"
            :key="field.key"
            class="flex items-center justify-between gap-2 rounded-lg border border-slate-100 bg-slate-50/70 px-3 py-2 dark:border-slate-800/80 dark:bg-slate-950/60"
          >
            <dt class="flex flex-wrap items-center gap-1.5 text-slate-600 dark:text-slate-400">
              <span>{{ field.label }}</span>
              <span
                v-if="envTag(`thresholds.${field.key}`)"
                class="rounded bg-amber-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-amber-800 dark:bg-amber-500/20 dark:text-amber-300"
                :title="`由环境变量 ${envTag(`thresholds.${field.key}`)} 覆盖`"
              >
                ENV: {{ envTag(`thresholds.${field.key}`) }}
              </span>
            </dt>
            <dd class="shrink-0 font-mono font-semibold text-slate-900 tabular-nums dark:text-slate-100">
              {{ formatVal(config.thresholds?.[field.key])
              }}<template v-if="field.unit && config.thresholds?.[field.key] !== undefined && config.thresholds?.[field.key] !== null">
                {{ ' ' + field.unit }}
              </template>
            </dd>
          </div>
        </dl>
      </section>

      <!-- 2. Managed Accounts (Masked) -->
      <section class="rounded-xl border border-slate-200/80 bg-white shadow-xs dark:border-slate-800 dark:bg-slate-900">
        <div class="border-b border-slate-100 px-4 py-3.5 sm:px-5 dark:border-slate-800">
          <h2 class="text-sm font-semibold text-slate-900 dark:text-white">
            受管账号配置（脱敏视图）
          </h2>
        </div>
        <div class="overflow-x-auto">
          <table class="min-w-full divide-y divide-slate-100 text-left text-xs dark:divide-slate-800">
            <thead class="bg-slate-50 text-[11px] font-semibold text-slate-500 dark:bg-slate-950/60 dark:text-slate-400">
              <tr>
                <th class="px-4 py-2.5">账号键 / 名称</th>
                <th class="px-4 py-2.5">区域 / 优先级</th>
                <th class="px-4 py-2.5">实例 ID</th>
                <th class="px-4 py-2.5">EIP : 端口</th>
                <th class="px-4 py-2.5">AccessKey (脱敏)</th>
                <th class="px-4 py-2.5">Komari UUID</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100 dark:divide-slate-800">
              <tr
                v-for="ac in accountsList"
                :key="String(ac.key)"
                class="hover:bg-slate-50/70 dark:hover:bg-slate-800/40"
              >
                <td class="px-4 py-2.5">
                  <div class="font-semibold text-slate-900 dark:text-white">
                    {{ ac.instance_name || ac.key }}
                  </div>
                  <div class="font-mono text-[11px] text-slate-400">{{ ac.key }}</div>
                </td>
                <td class="px-4 py-2.5 font-mono text-slate-700 dark:text-slate-300">
                  <div>{{ ac.region || '—' }}</div>
                  <div class="text-[11px] text-slate-400">P{{ ac.priority ?? 100 }}</div>
                </td>
                <td class="px-4 py-2.5 font-mono text-slate-700 dark:text-slate-300">
                  {{ ac.instance_id || '—' }}
                </td>
                <td class="px-4 py-2.5 font-mono text-slate-700 dark:text-slate-300">
                  {{ ac.eip || '—' }}<span v-if="ac.service_port">:{{ ac.service_port }}</span>
                </td>
                <td class="px-4 py-2.5 font-mono">
                  <div class="text-slate-700 dark:text-slate-300">
                    {{ ac.access_key_id || '—' }}
                  </div>
                  <span
                    class="mt-0.5 inline-block rounded px-1.5 py-0.5 text-[10px]"
                    :class="
                      ac.access_key_secret_configured
                        ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-500/15 dark:text-emerald-300'
                        : 'bg-rose-50 text-rose-700 dark:bg-rose-500/15 dark:text-rose-300'
                    "
                  >
                    Secret {{ ac.access_key_secret_configured ? '已配置' : '未配置' }}
                  </span>
                </td>
                <td class="px-4 py-2.5 font-mono text-[11px] text-slate-500 dark:text-slate-400">
                  {{ ac.komari_uuid || '—' }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- 3 & 4. Billing + Realtime Traffic / Telegram + Webhook -->
      <div class="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <!-- Billing & Realtime Traffic -->
        <section class="rounded-xl border border-slate-200/80 bg-white p-4 shadow-xs sm:p-5 dark:border-slate-800 dark:bg-slate-900">
          <h2 class="mb-3.5 border-b border-slate-100 pb-3 text-sm font-semibold text-slate-900 dark:border-slate-800 dark:text-white">
            账单护栏与实时流量
          </h2>

          <div class="space-y-4 text-xs">
            <div>
              <div class="mb-2 font-semibold text-slate-700 dark:text-slate-300">月度账单模块</div>
              <dl class="space-y-1.5">
                <div class="flex justify-between gap-2">
                  <dt class="text-slate-500 dark:text-slate-400">状态</dt>
                  <dd class="font-medium">{{ formatBool(config.billing?.enabled) }}</dd>
                </div>
                <div class="flex justify-between gap-2">
                  <dt class="text-slate-500 dark:text-slate-400">停机保护阈值 (USD)</dt>
                  <dd class="font-mono font-medium">{{ formatVal(config.billing?.threshold_usd) }}</dd>
                </div>
                <div class="flex justify-between gap-2">
                  <dt class="text-slate-500 dark:text-slate-400">刷新间隔 / 过期阈值</dt>
                  <dd class="font-mono">
                    {{ formatVal(config.billing?.refresh_interval_min) }} min /
                    {{ formatVal(config.billing?.stale_sec) }} s
                  </dd>
                </div>
              </dl>
            </div>

            <div class="border-t border-slate-100 pt-3.5 dark:border-slate-800">
              <div class="mb-2 font-semibold text-slate-700 dark:text-slate-300">实时流量融合 (Komari)</div>
              <dl class="space-y-1.5">
                <div class="flex justify-between gap-2">
                  <dt class="text-slate-500 dark:text-slate-400">状态 / 提供商</dt>
                  <dd class="font-medium">
                    {{ formatBool(config.realtime_traffic?.enabled) }} ·
                    <span class="font-mono">{{ formatVal(config.realtime_traffic?.provider) }}</span>
                  </dd>
                </div>
                <div class="flex justify-between gap-2">
                  <dt class="text-slate-500 dark:text-slate-400">服务基址</dt>
                  <dd class="truncate font-mono">{{ formatVal(config.realtime_traffic?.base_url) }}</dd>
                </div>
                <div class="flex justify-between gap-2">
                  <dt class="text-slate-500 dark:text-slate-400">API Key</dt>
                  <dd>{{ config.realtime_traffic?.api_key_configured ? '已配置（已隐藏）' : '未配置' }}</dd>
                </div>
                <div class="flex justify-between gap-2">
                  <dt class="text-slate-500 dark:text-slate-400">采样 / 过期 / 限速</dt>
                  <dd class="font-mono">
                    {{ formatVal(config.realtime_traffic?.interval_sec) }}s /
                    {{ formatVal(config.realtime_traffic?.stale_sec) }}s /
                    {{ formatVal(config.realtime_traffic?.max_rate_mbps) }} Mbps
                  </dd>
                </div>
                <div class="flex justify-between gap-2">
                  <dt class="text-slate-500 dark:text-slate-400">计数时区</dt>
                  <dd class="font-mono">{{ formatVal(config.realtime_traffic?.counter_timezone) }}</dd>
                </div>
              </dl>
            </div>
          </div>
        </section>

        <!-- Telegram & Webhook -->
        <section class="rounded-xl border border-slate-200/80 bg-white p-4 shadow-xs sm:p-5 dark:border-slate-800 dark:bg-slate-900">
          <h2 class="mb-3.5 border-b border-slate-100 pb-3 text-sm font-semibold text-slate-900 dark:border-slate-800 dark:text-white">
            Telegram 与 EventBridge Webhook
          </h2>

          <div class="space-y-4 text-xs">
            <div>
              <div class="mb-2 font-semibold text-slate-700 dark:text-slate-300">Telegram 机器人</div>
              <dl class="space-y-1.5">
                <div class="flex justify-between gap-2">
                  <dt class="text-slate-500 dark:text-slate-400">启用状态</dt>
                  <dd class="font-medium">{{ formatBool(config.telegram?.enabled) }}</dd>
                </div>
                <div class="flex justify-between gap-2">
                  <dt class="text-slate-500 dark:text-slate-400">Bot Token</dt>
                  <dd>{{ config.telegram?.bot_token_configured ? '已配置（已隐藏）' : '未配置' }}</dd>
                </div>
                <div class="flex justify-between gap-2">
                  <dt class="text-slate-500 dark:text-slate-400">授权会话 (脱敏)</dt>
                  <dd class="font-mono">{{ formatVal(config.telegram?.chat_ids_masked) }}</dd>
                </div>
              </dl>
            </div>

            <div class="border-t border-slate-100 pt-3.5 dark:border-slate-800">
              <div class="mb-2 font-semibold text-slate-700 dark:text-slate-300">EventBridge 抢占预警 Webhook</div>
              <dl class="space-y-1.5">
                <div class="flex justify-between gap-2">
                  <dt class="flex items-center gap-1.5 text-slate-500 dark:text-slate-400">
                    <span>启用状态</span>
                    <span
                      v-if="envTag('thresholds.enable_eventbridge_webhook')"
                      class="rounded bg-amber-100 px-1 py-0.5 font-mono text-[10px] font-semibold text-amber-800 dark:bg-amber-500/20 dark:text-amber-300"
                    >
                      ENV
                    </span>
                  </dt>
                  <dd class="font-medium">
                    {{ formatBool(config.thresholds?.enable_eventbridge_webhook) }}
                  </dd>
                </div>
                <div class="flex justify-between gap-2">
                  <dt class="flex items-center gap-1.5 text-slate-500 dark:text-slate-400">
                    <span>监听地址</span>
                    <span
                      v-if="envTag('thresholds.webhook_listen')"
                      class="rounded bg-amber-100 px-1 py-0.5 font-mono text-[10px] font-semibold text-amber-800 dark:bg-amber-500/20 dark:text-amber-300"
                    >
                      ENV
                    </span>
                  </dt>
                  <dd class="font-mono">{{ formatVal(config.thresholds?.webhook_listen) }}</dd>
                </div>
                <div class="flex justify-between gap-2">
                  <dt class="text-slate-500 dark:text-slate-400">运行环境</dt>
                  <dd>{{ authMe?.managed_by_systemd ? 'systemd 托管' : '独立进程' }}</dd>
                </div>
              </dl>
            </div>
          </div>
        </section>
      </div>

      <!-- 5. Web UI Security & Session Management -->
      <div class="grid grid-cols-1 gap-5 lg:grid-cols-12">
        <section class="rounded-xl border border-slate-200/80 bg-white p-4 shadow-xs sm:p-5 lg:col-span-7 dark:border-slate-800 dark:bg-slate-900">
          <h2 class="mb-3.5 border-b border-slate-100 pb-3 text-sm font-semibold text-slate-900 dark:border-slate-800 dark:text-white">
            Web UI 安全配置
          </h2>
          <dl class="grid grid-cols-1 gap-2.5 text-xs sm:grid-cols-2">
            <div class="flex justify-between gap-2 rounded-lg bg-slate-50/70 px-3 py-2 dark:bg-slate-950/60">
              <dt class="text-slate-500 dark:text-slate-400">监听地址</dt>
              <dd class="font-mono font-medium">{{ formatVal(config.web_ui?.listen) }}</dd>
            </div>
            <div class="flex justify-between gap-2 rounded-lg bg-slate-50/70 px-3 py-2 dark:bg-slate-950/60">
              <dt class="flex items-center gap-1.5 text-slate-500 dark:text-slate-400">
                <span>访问密码</span>
                <span
                  v-if="envTag('web_ui.password')"
                  class="rounded bg-amber-100 px-1 py-0.5 font-mono text-[10px] font-semibold text-amber-800 dark:bg-amber-500/20 dark:text-amber-300"
                >
                  ENV: {{ envTag('web_ui.password') }}
                </span>
              </dt>
              <dd class="font-medium">
                <template v-if="config.web_ui?.password_configured">
                  {{ config.web_ui?.password_hashed ? '已配置 (scrypt 哈希)' : '已配置 (明文)' }}
                </template>
                <template v-else>未设置</template>
              </dd>
            </div>
            <div class="flex justify-between gap-2 rounded-lg bg-slate-50/70 px-3 py-2 dark:bg-slate-950/60">
              <dt class="text-slate-500 dark:text-slate-400">反向代理信任 (trust_proxy)</dt>
              <dd class="font-medium">{{ formatBool(config.web_ui?.trust_proxy) }}</dd>
            </div>
            <div class="flex justify-between gap-2 rounded-lg bg-slate-50/70 px-3 py-2 dark:bg-slate-950/60">
              <dt class="text-slate-500 dark:text-slate-400">允许非回环监听 (allow_remote)</dt>
              <dd class="font-medium">{{ formatBool(config.web_ui?.allow_remote) }}</dd>
            </div>
            <div class="flex justify-between gap-2 rounded-lg bg-slate-50/70 px-3 py-2 dark:bg-slate-950/60">
              <dt class="text-slate-500 dark:text-slate-400">只读模式 (read_only)</dt>
              <dd class="font-medium">{{ formatBool(config.web_ui?.read_only) }}</dd>
            </div>
            <div class="flex justify-between gap-2 rounded-lg bg-slate-50/70 px-3 py-2 dark:bg-slate-950/60">
              <dt class="text-slate-500 dark:text-slate-400">会话有效期</dt>
              <dd class="font-mono font-medium">{{ formatVal(config.web_ui?.session_ttl_hours) }} 小时</dd>
            </div>
            <div class="flex justify-between gap-2 rounded-lg bg-slate-50/70 px-3 py-2 sm:col-span-2 dark:bg-slate-950/60">
              <dt class="shrink-0 text-slate-500 dark:text-slate-400">信任域名白名单 (trusted_hosts)</dt>
              <dd class="truncate font-mono font-medium">{{ formatVal(config.web_ui?.trusted_hosts) }}</dd>
            </div>
          </dl>
        </section>

        <!-- Session Management -->
        <section class="flex flex-col justify-between rounded-xl border border-slate-200/80 bg-white p-4 shadow-xs sm:p-5 lg:col-span-5 dark:border-slate-800 dark:bg-slate-900">
          <div>
            <h2 class="mb-3.5 border-b border-slate-100 pb-3 text-sm font-semibold text-slate-900 dark:border-slate-800 dark:text-white">
              登录会话管理
            </h2>
            <p class="text-xs leading-relaxed text-slate-500 dark:text-slate-400">
              会话令牌持久化于本地 SQLite 数据库，仅以 SHA-256 哈希存储。若怀疑凭证泄露或需强制清理其他浏览器会话，可执行全设备注销。
            </p>
          </div>

          <div class="mt-4 flex flex-wrap items-center gap-2.5">
            <button
              type="button"
              :disabled="logoutBusy || !authMe?.auth_required"
              class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-45 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200 dark:hover:bg-slate-700"
              @click="onLogout(false)"
            >
              <Icon name="logout" :size="14" />
              退出当前登录
            </button>

            <button
              type="button"
              :disabled="logoutBusy || !authMe?.auth_required"
              class="inline-flex items-center gap-1.5 rounded-lg border border-rose-200 bg-rose-50 px-3.5 py-2 text-xs font-semibold text-rose-700 hover:bg-rose-600 hover:text-white disabled:cursor-not-allowed disabled:opacity-45 dark:border-rose-500/30 dark:bg-rose-500/15 dark:text-rose-300 dark:hover:bg-rose-600 dark:hover:text-white"
              @click="confirmLogoutAll = true"
            >
              <Icon name="shield-alert" :size="14" />
              退出所有设备
            </button>
          </div>
          <p v-if="!authMe?.auth_required" class="mt-2 text-[11px] text-slate-400">
            当前处于本地免密只读模式，无需登录会话。
          </p>
        </section>
      </div>
    </template>

    <ConfirmModal
      :open="confirmLogoutAll"
      title="退出所有设备登录"
      description="将立即销毁数据库中的全部活跃 Web 会话，包括当前浏览器及其他已登录终端，所有设备需重新输入密码登录。"
      confirm-label="确认全部注销"
      :danger="true"
      :loading="logoutBusy"
      @close="confirmLogoutAll = false"
      @confirm="onLogout(true)"
    />
  </div>
</template>

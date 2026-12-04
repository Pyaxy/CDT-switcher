<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { api } from '@/api/client'
import { useAppState } from '@/composables/useAppState'
import { useToast } from '@/composables/useToast'
import type {
  EventItem,
  LogEntry,
  TelegramOutboxResponse,
} from '@/types/api'
import { formatDateTime } from '@/utils/format'
import Icon from '@/components/Icon.vue'

const { authMe } = useAppState()
const toast = useToast()

type SubTab = 'events' | 'logs' | 'telegram'
const subTab = ref<SubTab>('events')

// --- Tab 1: Events ---
const events = ref<EventItem[]>([])
const eventsTotal = ref(0)
const eventKinds = ref<string[]>([])
const eventsLoading = ref(false)
const eventsError = ref<string | null>(null)
const eventKind = ref('')
const eventQuery = ref('')
const eventLimit = 50
const eventOffset = ref(0)

let searchDebounce: number | null = null

async function loadEvents() {
  eventsLoading.value = true
  eventsError.value = null
  try {
    const res = await api.getEvents({
      limit: eventLimit,
      offset: eventOffset.value,
      kind: eventKind.value,
      q: eventQuery.value.trim(),
    })
    events.value = res.items || []
    eventsTotal.value = res.total || 0
    if (res.kinds && res.kinds.length > 0) {
      eventKinds.value = res.kinds
    }
  } catch (err) {
    eventsError.value = err instanceof Error ? err.message : '加载事件记录失败'
  } finally {
    eventsLoading.value = false
  }
}

watch(eventKind, () => {
  eventOffset.value = 0
  void loadEvents()
})

watch(eventQuery, () => {
  if (searchDebounce !== null) window.clearTimeout(searchDebounce)
  searchDebounce = window.setTimeout(() => {
    eventOffset.value = 0
    void loadEvents()
  }, 300)
})

const currentPage = computed(() => Math.floor(eventOffset.value / eventLimit) + 1)
const totalPages = computed(() => Math.max(1, Math.ceil(eventsTotal.value / eventLimit)))

function goPage(page: number) {
  const clamped = Math.max(1, Math.min(totalPages.value, page))
  eventOffset.value = (clamped - 1) * eventLimit
  void loadEvents()
}

// --- Tab 2: Live Logs ---
const logs = ref<LogEntry[]>([])
const latestSeq = ref(0)
const logStreamId = ref<string | null>(null)
const logResetNotice = ref(false)
const logLevel = ref<'ALL' | 'INFO' | 'WARNING' | 'ERROR'>('ALL')
const logQuery = ref('')
const logAutoScroll = ref(true)
const logLoading = ref(false)
const logError = ref<string | null>(null)
const logContainer = ref<HTMLElement | null>(null)

let disposed = false
let pollGen = 0
let logAbortController: AbortController | null = null
let logPollTimer: number | null = null
let logQueryDebounce: number | null = null
const MAX_LOCAL_LOGS = 1500

function stopLogPolling() {
  pollGen += 1
  if (logPollTimer !== null) {
    window.clearTimeout(logPollTimer)
    logPollTimer = null
  }
  if (logAbortController !== null) {
    logAbortController.abort()
    logAbortController = null
  }
}

function scheduleLogPoll(gen: number) {
  if (logPollTimer !== null) {
    window.clearTimeout(logPollTimer)
    logPollTimer = null
  }
  if (disposed || subTab.value !== 'logs' || gen !== pollGen) return
  if (typeof document !== 'undefined' && document.hidden) return
  logPollTimer = window.setTimeout(() => {
    logPollTimer = null
    if (disposed || subTab.value !== 'logs' || gen !== pollGen) return
    void fetchLogs(false)
  }, 3000)
}

async function fetchLogs(reset = false) {
  if (disposed || subTab.value !== 'logs') return
  stopLogPolling()
  const gen = pollGen
  const controller = new AbortController()
  logAbortController = controller

  if (reset) {
    logs.value = []
    latestSeq.value = 0
    logStreamId.value = null
    logResetNotice.value = false
    logLoading.value = true
  }
  const prevStreamId = logStreamId.value
  try {
    const res = await api.getLogs(
      {
        after_seq: reset ? 0 : latestSeq.value,
        level: logLevel.value,
        q: logQuery.value.trim(),
        stream_id: !reset && prevStreamId ? prevStreamId : undefined,
      },
      { signal: controller.signal }
    )
    if (disposed || subTab.value !== 'logs' || gen !== pollGen) return

    logError.value = null
    const incomingStreamId = res.stream_id || null
    const streamChanged = Boolean(
      !reset && incomingStreamId && prevStreamId && incomingStreamId !== prevStreamId
    )
    const serverReset = Boolean(!reset && (res.reset || streamChanged))

    if (serverReset) {
      logs.value = (res.items || []).slice(-MAX_LOCAL_LOGS)
      latestSeq.value = typeof res.latest_seq === 'number' ? res.latest_seq : 0
      logStreamId.value = incomingStreamId
      logResetNotice.value = true
      toast.info('检测到服务重启，日志游标已重置')
      if (logAutoScroll.value) {
        await nextTick()
        if (!disposed && subTab.value === 'logs' && gen === pollGen && logContainer.value) {
          logContainer.value.scrollTop = logContainer.value.scrollHeight
        }
      }
    } else {
      if (incomingStreamId) {
        logStreamId.value = incomingStreamId
      }
      if (res.items && res.items.length > 0) {
        logs.value = [...logs.value, ...res.items].slice(-MAX_LOCAL_LOGS)
        if (logAutoScroll.value) {
          await nextTick()
          if (!disposed && subTab.value === 'logs' && gen === pollGen && logContainer.value) {
            logContainer.value.scrollTop = logContainer.value.scrollHeight
          }
        }
      }
      if (typeof res.latest_seq === 'number' && (reset || res.latest_seq > latestSeq.value)) {
        latestSeq.value = res.latest_seq
      }
    }
  } catch (err) {
    if (
      disposed ||
      gen !== pollGen ||
      (err instanceof Error && err.name === 'AbortError')
    ) {
      return
    }
    logError.value = err instanceof Error ? err.message : '拉取日志失败'
  } finally {
    if (logAbortController === controller) {
      logAbortController = null
    }
    if (!disposed && gen === pollGen) {
      logLoading.value = false
    }
    if (!disposed && subTab.value === 'logs' && gen === pollGen) {
      scheduleLogPoll(gen)
    }
  }
}

watch(logLevel, () => {
  if (subTab.value === 'logs') {
    void fetchLogs(true)
  }
})

watch(logQuery, () => {
  if (subTab.value !== 'logs') return
  if (logQueryDebounce !== null) window.clearTimeout(logQueryDebounce)
  logQueryDebounce = window.setTimeout(() => {
    logQueryDebounce = null
    if (!disposed && subTab.value === 'logs') {
      void fetchLogs(true)
    }
  }, 300)
})

function formatLogsAsText(): string {
  return logs.value
    .map((l) => `${l.ts} [${l.level}] ${l.logger}: ${l.message}`)
    .join('\n')
}

async function copyLogs() {
  const text = formatLogsAsText()
  if (!text) {
    toast.info('当前没有可复制的日志')
    return
  }
  try {
    await navigator.clipboard.writeText(text)
    toast.success('已复制日志到剪贴板', `共 ${logs.value.length} 行`)
  } catch {
    toast.error('复制失败', '浏览器未授予剪贴板权限')
  }
}

function downloadLogs() {
  const text = formatLogsAsText()
  if (!text) {
    toast.info('当前没有可下载的日志')
    return
  }
  const blob = new Blob([text], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19)
  a.href = url
  a.download = `cdt-switcher-${stamp}.log`
  a.click()
  URL.revokeObjectURL(url)
}

function levelColor(level: string): string {
  const up = level.toUpperCase()
  if (up === 'ERROR' || up === 'CRITICAL') return 'text-rose-400'
  if (up === 'WARNING' || up === 'WARN') return 'text-amber-400'
  if (up === 'DEBUG') return 'text-slate-400'
  return 'text-sky-400'
}

// --- Tab 3: Telegram Outbox ---
const outbox = ref<TelegramOutboxResponse | null>(null)
const outboxStatus = ref<'' | 'pending' | 'sent' | 'dead'>('')
const outboxLoading = ref(false)
const outboxError = ref<string | null>(null)

async function loadOutbox() {
  outboxLoading.value = true
  outboxError.value = null
  try {
    outbox.value = await api.getTelegramOutbox({
      status: outboxStatus.value,
      limit: 50,
    })
  } catch (err) {
    outboxError.value = err instanceof Error ? err.message : '加载发件箱失败'
  } finally {
    outboxLoading.value = false
  }
}

watch(outboxStatus, () => {
  if (subTab.value === 'telegram') {
    void loadOutbox()
  }
})

// Tab transitions & visibility handling
watch(subTab, (next) => {
  stopLogPolling()
  if (logQueryDebounce !== null) {
    window.clearTimeout(logQueryDebounce)
    logQueryDebounce = null
  }
  if (next === 'events') {
    void loadEvents()
  } else if (next === 'logs') {
    void fetchLogs(true)
  } else if (next === 'telegram') {
    void loadOutbox()
  }
})

function onVisibilityChange() {
  if (disposed) return
  if (document.hidden) {
    stopLogPolling()
  } else if (subTab.value === 'logs') {
    void fetchLogs(false)
  }
}

onMounted(() => {
  void loadEvents()
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onUnmounted(() => {
  disposed = true
  stopLogPolling()
  if (searchDebounce !== null) {
    window.clearTimeout(searchDebounce)
    searchDebounce = null
  }
  if (logQueryDebounce !== null) {
    window.clearTimeout(logQueryDebounce)
    logQueryDebounce = null
  }
  document.removeEventListener('visibilitychange', onVisibilityChange)
})

function outboxBadgeClass(status: string): string {
  if (status === 'sent') {
    return 'bg-emerald-50 text-emerald-700 ring-emerald-600/20 dark:bg-emerald-500/15 dark:text-emerald-300'
  }
  if (status === 'dead') {
    return 'bg-rose-50 text-rose-700 ring-rose-600/20 dark:bg-rose-500/15 dark:text-rose-300'
  }
  return 'bg-amber-50 text-amber-800 ring-amber-600/20 dark:bg-amber-500/15 dark:text-amber-300'
}
</script>

<template>
  <div class="space-y-4">
    <!-- Sub-tab Switcher -->
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="inline-flex rounded-xl border border-slate-200 bg-white p-1 shadow-xs dark:border-slate-800 dark:bg-slate-900">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-semibold transition"
          :class="
            subTab === 'events'
              ? 'bg-sky-600 text-white shadow-xs'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100'
          "
          @click="subTab = 'events'"
        >
          <Icon name="activity" :size="14" />
          系统事件
        </button>

        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-semibold transition"
          :class="
            subTab === 'logs'
              ? 'bg-sky-600 text-white shadow-xs'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100'
          "
          @click="subTab = 'logs'"
        >
          <Icon name="terminal" :size="14" />
          实时日志
        </button>

        <button
          v-if="authMe?.telegram_enabled"
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-semibold transition"
          :class="
            subTab === 'telegram'
              ? 'bg-sky-600 text-white shadow-xs'
              : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100'
          "
          @click="subTab = 'telegram'"
        >
          <Icon name="send" :size="14" />
          Telegram 发件箱
        </button>
      </div>
    </div>

    <!-- TAB 1: SYSTEM EVENTS -->
    <section
      v-if="subTab === 'events'"
      class="rounded-xl border border-slate-200/80 bg-white shadow-xs dark:border-slate-800 dark:bg-slate-900"
    >
      <div class="flex flex-wrap items-center gap-2.5 border-b border-slate-100 p-4 dark:border-slate-800">
        <div class="relative min-w-[200px] flex-1">
          <Icon
            name="search"
            :size="15"
            class="pointer-events-none absolute top-1/2 left-3 -translate-y-1/2 text-slate-400"
          />
          <input
            v-model="eventQuery"
            type="text"
            placeholder="搜索事件内容关键字..."
            class="w-full rounded-lg border border-slate-200 bg-white py-1.5 pr-3 pl-8 text-xs text-slate-900 placeholder:text-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
          />
        </div>

        <select
          v-model="eventKind"
          class="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
        >
          <option value="">全部事件类型</option>
          <option v-for="k in eventKinds" :key="k" :value="k">{{ k }}</option>
        </select>

        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
          @click="loadEvents"
        >
          <Icon name="refresh" :size="13" :class="eventsLoading ? 'animate-spin' : ''" />
          刷新
        </button>
      </div>

      <div v-if="eventsError" class="p-6 text-center text-xs text-rose-600 dark:text-rose-400">
        {{ eventsError }}
      </div>
      <div v-else class="overflow-x-auto">
        <table class="min-w-full divide-y divide-slate-100 text-left text-xs dark:divide-slate-800">
          <thead class="bg-slate-50 text-[11px] font-semibold text-slate-500 dark:bg-slate-950/60 dark:text-slate-400">
            <tr>
              <th class="w-40 px-4 py-2.5">时间</th>
              <th class="w-32 px-4 py-2.5">类型</th>
              <th class="px-4 py-2.5">详情</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100 dark:divide-slate-800">
            <tr
              v-for="(ev, idx) in events"
              :key="ev.id ?? `${ev.ts}-${idx}`"
              class="hover:bg-slate-50/70 dark:hover:bg-slate-800/40"
            >
              <td class="px-4 py-2.5 font-mono text-[11px] text-slate-500 whitespace-nowrap tabular-nums dark:text-slate-400">
                {{ formatDateTime(ev.ts) }}
              </td>
              <td class="px-4 py-2.5 whitespace-nowrap">
                <span class="rounded-md bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                  {{ ev.kind }}
                </span>
              </td>
              <td class="px-4 py-2.5 text-slate-800 break-words dark:text-slate-200">
                {{ ev.message }}
              </td>
            </tr>
            <tr v-if="!eventsLoading && events.length === 0">
              <td colspan="3" class="px-4 py-10 text-center text-slate-400">
                没有匹配的系统事件
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- Pagination -->
      <div class="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 px-4 py-3 text-xs text-slate-500 dark:border-slate-800 dark:text-slate-400">
        <span class="tabular-nums">
          共 {{ eventsTotal }} 条 · 第 {{ currentPage }} / {{ totalPages }} 页
        </span>
        <div class="flex items-center gap-1.5">
          <button
            type="button"
            :disabled="currentPage <= 1 || eventsLoading"
            class="rounded-md border border-slate-200 px-2.5 py-1 font-medium text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
            @click="goPage(currentPage - 1)"
          >
            上一页
          </button>
          <button
            type="button"
            :disabled="currentPage >= totalPages || eventsLoading"
            class="rounded-md border border-slate-200 px-2.5 py-1 font-medium text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
            @click="goPage(currentPage + 1)"
          >
            下一页
          </button>
        </div>
      </div>
    </section>

    <!-- TAB 2: LIVE LOGS -->
    <section
      v-else-if="subTab === 'logs'"
      class="rounded-xl border border-slate-200/80 bg-white shadow-xs dark:border-slate-800 dark:bg-slate-900"
    >
      <div class="flex flex-wrap items-center gap-2 border-b border-slate-100 p-4 dark:border-slate-800">
        <div class="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5 dark:border-slate-800 dark:bg-slate-950">
          <button
            v-for="lvl in (['ALL', 'INFO', 'WARNING', 'ERROR'] as const)"
            :key="lvl"
            type="button"
            class="rounded-md px-2.5 py-1 font-mono text-[11px] font-semibold transition"
            :class="
              logLevel === lvl
                ? 'bg-white text-slate-900 shadow-xs dark:bg-slate-800 dark:text-white'
                : 'text-slate-500 hover:text-slate-800 dark:text-slate-400'
            "
            @click="logLevel = lvl"
          >
            {{ lvl }}
          </button>
        </div>

        <div class="relative min-w-[180px] flex-1">
          <Icon
            name="search"
            :size="14"
            class="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-slate-400"
          />
          <input
            v-model="logQuery"
            type="text"
            placeholder="过滤日志关键字..."
            class="w-full rounded-lg border border-slate-200 bg-white py-1.5 pr-3 pl-8 text-xs text-slate-900 placeholder:text-slate-400 focus:border-sky-500 focus:outline-none dark:border-slate-700 dark:bg-slate-950 dark:text-slate-100"
          />
        </div>

        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition"
          :class="
            logAutoScroll
              ? 'border-sky-200 bg-sky-50 text-sky-700 dark:border-sky-500/30 dark:bg-sky-500/15 dark:text-sky-300'
              : 'border-slate-200 text-slate-600 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800'
          "
          @click="logAutoScroll = !logAutoScroll"
        >
          <Icon :name="logAutoScroll ? 'pause' : 'play'" :size="13" />
          {{ logAutoScroll ? '自动滚动中' : '已暂停滚动' }}
        </button>

        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
          @click="copyLogs"
        >
          <Icon name="copy" :size="13" />
          复制
        </button>

        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
          @click="downloadLogs"
        >
          <Icon name="download" :size="13" />
          下载 .log
        </button>
      </div>

      <div
        v-if="logResetNotice"
        class="flex items-center justify-between gap-2 border-b border-amber-200 bg-amber-50 px-4 py-2 text-xs text-amber-800 dark:border-amber-500/30 dark:bg-amber-500/15 dark:text-amber-200"
      >
        <span>检测到服务重启，日志游标已重置</span>
        <button
          type="button"
          class="rounded px-1.5 py-0.5 text-[11px] font-medium text-amber-700 hover:bg-amber-100 dark:text-amber-300 dark:hover:bg-amber-500/20"
          @click="logResetNotice = false"
        >
          知道了
        </button>
      </div>

      <div
        v-if="logError"
        class="border-b border-rose-200 bg-rose-50 px-4 py-2 text-xs text-rose-700 dark:border-rose-500/30 dark:bg-rose-500/15 dark:text-rose-200"
      >
        {{ logError }}
      </div>

      <div
        ref="logContainer"
        class="h-[520px] overflow-y-auto bg-slate-950 p-4 font-mono text-xs leading-relaxed text-slate-200"
      >
        <div v-if="logLoading && logs.length === 0" class="py-10 text-center text-slate-500">
          正在拉取实时日志...
        </div>
        <div v-else-if="logs.length === 0" class="py-10 text-center text-slate-500">
          暂无匹配的日志条目（每 3 秒自动增量轮询）
        </div>
        <div
          v-for="entry in logs"
          :key="`${logStreamId ?? 's'}-${entry.seq}`"
          class="flex gap-2 border-b border-slate-900/80 py-0.5 hover:bg-slate-900/70"
        >
          <span class="shrink-0 text-slate-500 tabular-nums">{{ formatDateTime(entry.ts) }}</span>
          <span class="w-16 shrink-0 font-semibold" :class="levelColor(entry.level)">
            {{ entry.level }}
          </span>
          <span class="hidden shrink-0 text-slate-500 sm:inline">{{ entry.logger }}</span>
          <span class="min-w-0 flex-1 break-all whitespace-pre-wrap text-slate-100">
            {{ entry.message }}
          </span>
        </div>
      </div>

      <div class="flex items-center justify-between border-t border-slate-100 px-4 py-2.5 text-[11px] text-slate-500 dark:border-slate-800 dark:text-slate-400">
        <span>每 3 秒自动增量拉取 · 已自动脱敏密钥信息</span>
        <span class="font-mono tabular-nums">已缓存 {{ logs.length }} 行 · seq #{{ latestSeq }}</span>
      </div>
    </section>

    <!-- TAB 3: TELEGRAM OUTBOX -->
    <section
      v-else-if="subTab === 'telegram'"
      class="rounded-xl border border-slate-200/80 bg-white shadow-xs dark:border-slate-800 dark:bg-slate-900"
    >
      <div class="flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 p-4 dark:border-slate-800">
        <div class="flex flex-wrap items-center gap-2">
          <button
            type="button"
            class="rounded-full px-3 py-1 text-xs font-medium ring-1 ring-inset transition"
            :class="
              outboxStatus === ''
                ? 'bg-sky-600 text-white ring-sky-600'
                : 'bg-slate-50 text-slate-600 ring-slate-200 hover:bg-slate-100 dark:bg-slate-800 dark:text-slate-300 dark:ring-slate-700'
            "
            @click="outboxStatus = ''"
          >
            全部
          </button>
          <button
            type="button"
            class="rounded-full px-3 py-1 text-xs font-medium ring-1 ring-inset transition tabular-nums"
            :class="
              outboxStatus === 'pending'
                ? 'bg-amber-500 text-white ring-amber-500'
                : 'bg-amber-50 text-amber-800 ring-amber-600/20 dark:bg-amber-500/15 dark:text-amber-300'
            "
            @click="outboxStatus = 'pending'"
          >
            待发送 {{ outbox?.counts.pending ?? 0 }}
          </button>
          <button
            type="button"
            class="rounded-full px-3 py-1 text-xs font-medium ring-1 ring-inset transition tabular-nums"
            :class="
              outboxStatus === 'sent'
                ? 'bg-emerald-600 text-white ring-emerald-600'
                : 'bg-emerald-50 text-emerald-700 ring-emerald-600/20 dark:bg-emerald-500/15 dark:text-emerald-300'
            "
            @click="outboxStatus = 'sent'"
          >
            已送达 {{ outbox?.counts.sent ?? 0 }}
          </button>
          <button
            type="button"
            class="rounded-full px-3 py-1 text-xs font-medium ring-1 ring-inset transition tabular-nums"
            :class="
              outboxStatus === 'dead'
                ? 'bg-rose-600 text-white ring-rose-600'
                : 'bg-rose-50 text-rose-700 ring-rose-600/20 dark:bg-rose-500/15 dark:text-rose-300'
            "
            @click="outboxStatus = 'dead'"
          >
            投递失败 {{ outbox?.counts.dead ?? 0 }}
          </button>
        </div>

        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 dark:border-slate-700 dark:text-slate-200 dark:hover:bg-slate-800"
          @click="loadOutbox"
        >
          <Icon name="refresh" :size="13" :class="outboxLoading ? 'animate-spin' : ''" />
          刷新
        </button>
      </div>

      <div v-if="outboxError" class="p-6 text-center text-xs text-rose-600 dark:text-rose-400">
        {{ outboxError }}
      </div>
      <div v-else class="overflow-x-auto">
        <table class="min-w-full divide-y divide-slate-100 text-left text-xs dark:divide-slate-800">
          <thead class="bg-slate-50 text-[11px] font-semibold text-slate-500 dark:bg-slate-950/60 dark:text-slate-400">
            <tr>
              <th class="px-4 py-2.5">ID</th>
              <th class="px-4 py-2.5">接收会话</th>
              <th class="px-4 py-2.5">状态 / 尝试</th>
              <th class="px-4 py-2.5">消息预览</th>
              <th class="px-4 py-2.5">更新时间</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100 dark:divide-slate-800">
            <tr
              v-for="item in outbox?.items ?? []"
              :key="item.id"
              class="hover:bg-slate-50/70 dark:hover:bg-slate-800/40"
            >
              <td class="px-4 py-2.5 font-mono text-slate-500">#{{ item.id }}</td>
              <td class="px-4 py-2.5 font-mono text-slate-700 dark:text-slate-300">
                {{ item.recipient }}
              </td>
              <td class="px-4 py-2.5 whitespace-nowrap">
                <span
                  class="inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium ring-1 ring-inset"
                  :class="outboxBadgeClass(item.status)"
                >
                  {{ item.status }}
                </span>
                <span class="ml-1.5 font-mono text-[11px] text-slate-400">
                  ×{{ item.attempts }}
                </span>
              </td>
              <td class="max-w-md px-4 py-2.5">
                <div class="line-clamp-2 text-slate-800 dark:text-slate-200">
                  {{ item.preview }}
                </div>
                <div v-if="item.last_error" class="mt-0.5 text-[11px] text-rose-600 dark:text-rose-400">
                  错误：{{ item.last_error }}
                </div>
              </td>
              <td class="px-4 py-2.5 font-mono text-[11px] text-slate-500 whitespace-nowrap tabular-nums dark:text-slate-400">
                {{ formatDateTime(item.updated_at || item.created_at) }}
              </td>
            </tr>
            <tr v-if="!outboxLoading && (outbox?.items.length ?? 0) === 0">
              <td colspan="5" class="px-4 py-10 text-center text-slate-400">
                发件箱为空
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>

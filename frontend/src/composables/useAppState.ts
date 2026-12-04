import { computed, ref } from 'vue'
import { api, ApiError, setUnauthorizedHandler } from '@/api/client'
import type { AuthMeResponse, NavTab, StatusResponse } from '@/types/api'
import { parseIsoMs } from '@/utils/format'

const authMe = ref<AuthMeResponse | null>(null)
const authLoading = ref(true)
const authInitError = ref<string | null>(null)

const status = ref<StatusResponse | null>(null)
const statusLoading = ref(false)
const statusError = ref<string | null>(null)
const lastFetchedAt = ref<number | null>(null)

const activeTab = ref<NavTab>('overview')
const nowMs = ref(Date.now())

// Adaptive polling state
const boostUntilMs = ref(0)
let pollTimer: number | null = null
let clockTimer: number | null = null
let pollingActive = false
let inFlight = false
let lifecycleBound = false

const isAuthenticated = computed(() => {
  if (!authMe.value) return false
  return !authMe.value.auth_required || authMe.value.authenticated
})

const currentPollIntervalMs = computed(() => {
  const isTransition = status.value?.state === 'TRANSITION'
  const isBoosted = nowMs.value < boostUntilMs.value
  return isTransition || isBoosted ? 2000 : 10000
})

const isSnapshotStale = computed(() => {
  if (!status.value) return false
  if (!status.value.generated_at) return true
  const genMs = parseIsoMs(status.value.generated_at)
  if (genMs === null) return true
  const refNow = status.value.server_time_epoch
    ? Math.max(nowMs.value, status.value.server_time_epoch * 1000)
    : nowMs.value
  const staleSec = status.value.stale_after_sec || 180
  return (refNow - genMs) / 1000 > staleSec
})

const snapshotAgeSec = computed(() => {
  if (!status.value?.generated_at) return null
  const genMs = parseIsoMs(status.value.generated_at)
  if (genMs === null) return null
  return Math.max(0, Math.floor((nowMs.value - genMs) / 1000))
})

function clearPollTimer() {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer)
    pollTimer = null
  }
}

function scheduleNextPoll() {
  clearPollTimer()
  if (!pollingActive || !isAuthenticated.value) return
  if (typeof document !== 'undefined' && document.hidden) return
  pollTimer = window.setTimeout(() => {
    void fetchStatus(false)
  }, currentPollIntervalMs.value)
}

async function fetchStatus(showSpinner = false) {
  if (!isAuthenticated.value) return
  if (inFlight) return
  inFlight = true
  if (showSpinner && !status.value) {
    statusLoading.value = true
  }
  try {
    const data = await api.getStatus()
    status.value = data
    statusError.value = null
    lastFetchedAt.value = Date.now()
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) {
      return
    }
    statusError.value =
      err instanceof Error ? err.message : '获取状态快照失败'
  } finally {
    statusLoading.value = false
    inFlight = false
    scheduleNextPoll()
  }
}

function startPolling() {
  pollingActive = true
  if (clockTimer === null) {
    clockTimer = window.setInterval(() => {
      nowMs.value = Date.now()
    }, 1000)
  }
  if (!lifecycleBound && typeof document !== 'undefined') {
    lifecycleBound = true
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        clearPollTimer()
      } else if (pollingActive && isAuthenticated.value) {
        nowMs.value = Date.now()
        void fetchStatus(false)
      }
    })
  }
  void fetchStatus(true)
}

function stopPolling() {
  pollingActive = false
  clearPollTimer()
}

function triggerFastPolling(durationMs = 30000) {
  boostUntilMs.value = Date.now() + durationMs
  nowMs.value = Date.now()
  clearPollTimer()
  void fetchStatus(false)
}

async function checkAuth() {
  authLoading.value = true
  authInitError.value = null
  try {
    const me = await api.getAuthMe()
    authMe.value = me
    if (!me.auth_required || me.authenticated) {
      startPolling()
    } else {
      stopPolling()
      status.value = null
    }
  } catch (err) {
    authInitError.value =
      err instanceof Error ? err.message : '初始化认证状态失败'
  } finally {
    authLoading.value = false
  }
}

function handleUnauthorized() {
  stopPolling()
  status.value = null
  statusError.value = null
  if (authMe.value) {
    authMe.value = {
      ...authMe.value,
      authenticated: false,
      auth_required: true,
    }
  }
}

setUnauthorizedHandler(handleUnauthorized)

function getAccountDisplayName(key: string | null | undefined): string {
  if (!key) return '—'
  const found = status.value?.accounts.find((a) => a.key === key)
  if (!found) return key
  return found.name && found.name !== found.key ? `${found.name} (${found.key})` : found.key
}

export function useAppState() {
  return {
    authMe,
    authLoading,
    authInitError,
    isAuthenticated,
    status,
    statusLoading,
    statusError,
    lastFetchedAt,
    activeTab,
    nowMs,
    currentPollIntervalMs,
    isSnapshotStale,
    snapshotAgeSec,
    checkAuth,
    fetchStatus,
    startPolling,
    stopPolling,
    triggerFastPolling,
    handleUnauthorized,
    getAccountDisplayName,
  }
}

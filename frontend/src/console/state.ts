import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiError, bumpSessionGeneration, setUnauthorizedHandler } from '@/api/client'
import type { AccountStatus, AuthMeResponse, StatusResponse } from '@/types/api'
import { formatDateTime, nodeColor, parseIsoMs } from '@/utils/format'

export const messageOf = (error: unknown) => error instanceof Error ? error.message : String(error)
export const nodeName = (node: AccountStatus | undefined, fallback?: string | null) => node?.name || node?.key || fallback || '—'

export function probeOf(node: AccountStatus | undefined, now: number, maxAge: number, stale: boolean) {
  const probe = node?.service_probe
  const checked = parseIsoMs(probe?.checked_at)
  if (stale || !probe || checked == null || now - checked > maxAge * 1000) return null
  return probe
}

export function eligibilityReason(node: AccountStatus, reason: string) {
  if (reason === '目标失败冷却中' && node.backoff_until) return '冷却至 ' + formatDateTime(node.backoff_until).slice(11, 16)
  return reason
}

export function colorFor(key: string, order: readonly string[]) {
  const i = order.indexOf(key)
  return nodeColor(i >= 0 ? i : Array.from(key).reduce((sum, ch) => sum * 31 + ch.charCodeAt(0), 0) >>> 0)
}

export function nextCandidates(snapshot: StatusResponse) {
  return snapshot.accounts.filter(node => node.key !== snapshot.duty && !node.eligibility_reasons.length)
    .sort((a, b) => {
      if (snapshot.scheduling_strategy === 'priority') {
        const priority = (a.priority ?? 100) - (b.priority ?? 100)
        if (priority) return priority
      }
      return a.runtime_hours - b.runtime_hours
    })
}

export function restoreFocus(element: HTMLElement | null) {
  window.requestAnimationFrame(() => { if (element?.isConnected) element.focus({ preventScroll: true }) })
}

export function useRequest<T>(key: string, load: (signal: AbortSignal) => Promise<T>) {
  const [revision, setRevision] = useState(0)
  const [result, setResult] = useState<{ key: string; data?: T; error?: string; busy: boolean }>({ key, busy: true })
  const loader = useRef(load)
  useEffect(() => { loader.current = load }, [load])
  useEffect(() => {
    let active = true
    const controller = new AbortController()
    setResult(previous => previous.key === key ? { ...previous, busy: true, error: undefined } : { key, busy: true })
    void loader.current(controller.signal).then(
      data => { if (active) setResult({ key, data, busy: false }) },
      error => {
        if (!active || (error instanceof Error && error.name === 'AbortError')) return
        setResult({ key, error: messageOf(error), busy: false })
      },
    )
    return () => {
      active = false
      controller.abort()
    }
  }, [key, revision])
  return {
    ...(result.key === key ? result : { key, busy: true, data: undefined, error: undefined }),
    reload: () => setRevision(value => value + 1),
  }
}

const authSyncKey = 'cdt_switcher_auth_sync'

function broadcastAuthSync(kind: 'login' | 'logout') {
  try {
    localStorage.setItem(authSyncKey, `${kind}:${Date.now()}:${Math.random().toString(36).slice(2, 8)}`)
  } catch { /* Storage may be disabled. */ }
}

function minimalUnauth(publicAccess: boolean): AuthMeResponse {
  return {
    authenticated: false,
    auth_required: true,
    public_access: publicAccess,
    read_only: true,
    version: '',
    telegram_enabled: false,
    billing_enabled: false,
    billing_guard_enabled: false,
    realtime_traffic_enabled: false,
    managed_by_systemd: false,
  }
}

function resetPublicUrlIfNeeded(publicAccess: boolean) {
  if (!publicAccess) return
  if (window.location.pathname !== '/' || window.location.hash !== '#overview' || window.location.search) {
    window.history.replaceState(null, '', '/#overview')
  }
}

export type LogoutOutcome = 'logged_out' | 'all_revoked' | 'session_expired'

export function useSession() {
  const [auth, setAuth] = useState<AuthMeResponse | null>(null)
  const [checking, setChecking] = useState(true)
  const [authError, setAuthError] = useState('')
  const [expiredCount, setExpiredCount] = useState(0)
  const checked = useRef(0)
  const hasAuthRef = useRef(false)
  const authedRef = useRef(false)
  const publicAccessRef = useRef(false)

  const applyAuth = useCallback((me: AuthMeResponse) => {
    if (typeof me?.authenticated !== 'boolean' || typeof me.auth_required !== 'boolean' || typeof me.read_only !== 'boolean') {
      throw new Error('会话信息格式异常')
    }
    hasAuthRef.current = true
    authedRef.current = Boolean(me.authenticated)
    publicAccessRef.current = Boolean(me.public_access)
    setAuth(me)
  }, [])

  const checkAuth = useCallback(async () => {
    const ticket = ++checked.current
    setChecking(true)
    setAuthError('')
    try {
      const me = await api.getAuthMe()
      if (ticket === checked.current) applyAuth(me)
    } catch (error) {
      if (ticket === checked.current) setAuthError(messageOf(error))
    } finally {
      if (ticket === checked.current) setChecking(false)
    }
  }, [applyAuth])

  // A foreground check belongs to the current session. Logout or a newer login
  // invalidates it even if the old response arrives last.
  const verifySession = useCallback(async (signal: AbortSignal) => {
    const ticket = checked.current
    const me = await api.getAuthMe(signal)
    if (signal.aborted || ticket !== checked.current) return
    if (authedRef.current && !me.authenticated && me.auth_required) {
      bumpSessionGeneration()
      resetPublicUrlIfNeeded(Boolean(me.public_access))
      setExpiredCount(count => count + 1)
    }
    applyAuth(me)
  }, [applyAuth])

  const notifyLogin = useCallback(async () => {
    bumpSessionGeneration()
    await checkAuth()
    if (authedRef.current) broadcastAuthSync('login')
  }, [checkAuth])

  const logout = useCallback(async (all = false): Promise<LogoutOutcome> => {
    authedRef.current = false
    bumpSessionGeneration()
    let sessionExpired = false
    try {
      const result = await api.logout(all)
      if (!result.ok) throw new Error(result.error || result.message || '注销失败')
    } catch (error) {
      if (all && error instanceof ApiError && error.status === 401) {
        sessionExpired = true
      } else {
        // Restore auth check if network/server failed unexpectedly.
        await checkAuth()
        throw error
      }
    }
    const pub = publicAccessRef.current
    resetPublicUrlIfNeeded(pub)
    broadcastAuthSync('logout')
    checked.current += 1
    setChecking(false)
    setAuthError('')
    hasAuthRef.current = true
    setAuth(minimalUnauth(pub))
    return sessionExpired ? 'session_expired' : all ? 'all_revoked' : 'logged_out'
  }, [checkAuth])

  useEffect(() => {
    setUnauthorizedHandler(() => {
      checked.current += 1
      const wasAuthed = authedRef.current
      authedRef.current = false
      bumpSessionGeneration()
      const pub = publicAccessRef.current
      resetPublicUrlIfNeeded(pub)
      if (wasAuthed) setExpiredCount(count => count + 1)
      setAuth(previous => previous ? minimalUnauth(Boolean(previous.public_access)) : previous)
    })

    const onStorage = (event: StorageEvent) => {
      if (event.key !== authSyncKey || !event.newValue) return
      if (event.newValue.startsWith('logout:')) {
        authedRef.current = false
        bumpSessionGeneration()
        if (!hasAuthRef.current) {
          // Tab hasn't received /api/auth/me yet (doesn't know public_access); re-query cleanly.
          void checkAuth()
          return
        }
        const pub = publicAccessRef.current
        resetPublicUrlIfNeeded(pub)
        checked.current += 1
        setChecking(false)
        setAuthError('')
        setAuth(previous => previous ? minimalUnauth(Boolean(previous.public_access)) : previous)
      } else if (event.newValue.startsWith('login:')) {
        bumpSessionGeneration()
        void checkAuth()
      }
    }

    window.addEventListener('storage', onStorage)
    void checkAuth()
    return () => {
      checked.current += 1
      setUnauthorizedHandler(null)
      window.removeEventListener('storage', onStorage)
    }
  }, [checkAuth])

  return {
    auth,
    checking,
    authError,
    checkAuth,
    verifySession,
    notifyLogin,
    logout,
    expiredCount,
    ready: Boolean(auth && (auth.authenticated || !auth.auth_required)),
  }
}

const REQUEST_TIMEOUT = 8000
const WAKE_GAP = 5000

function isStale(snapshot: StatusResponse, now: number) {
  const generated = parseIsoMs(snapshot.generated_at)
  return generated == null || now - generated > (snapshot.stale_after_sec || 180) * 1000
}

export function useSnapshot(followCursor: boolean, verifySession: (signal: AbortSignal) => Promise<void>, publicMode = false) {
  const [snapshot, setSnapshot] = useState<StatusResponse | null>(null)
  const [error, setError] = useState('')
  const [now, setNow] = useState(Date.now)
  const [syncedAt, setSyncedAt] = useState<number>()
  const [refreshing, setRefreshing] = useState(false)
  const [verified, setVerified] = useState(false)
  const manual = useRef<(boost: boolean, showFeedback: boolean) => void>(() => {})
  const follow = useRef(followCursor)
  const canSubmit = useRef<(view: StatusResponse | null) => boolean>(() => false)

  useEffect(() => {
    let current: StatusResponse | null = null
    let request: AbortController | undefined
    let timer: number | undefined
    let feedback: number | undefined
    let timeout: number | undefined
    let fastUntil = 0
    let lastTick = Date.now()
    let offset = 0
    let failures = 0
    let retries = 0
    let needsAuth = false
    let waking = false

    // Presentation stays on the last frame while waking. Confirmations use live time
    // and require a successful response from this foreground session.
    canSubmit.current = view => current === view && current != null && !document.hidden && !needsAuth && !failures &&
      Math.abs(Date.now() - lastTick) < WAKE_GAP && !isStale(current, Date.now() + offset)

    function clearRequest() {
      window.clearTimeout(timer)
      window.clearTimeout(timeout)
      window.clearTimeout(feedback)
      request?.abort()
      request = undefined
      setRefreshing(false)
    }

    function schedule(retry: boolean) {
      if (document.hidden) return
      const fast = follow.current || current?.state === 'TRANSITION' || current?.transition?.step || Date.now() < fastUntil
      const delay = retry ? [2500, 5000, 10000][Math.min(retries, 2)] : fast ? 2000 : 10000
      retries = retry ? retries + 1 : 0
      timer = window.setTimeout(refresh, delay)
    }

    async function refresh(showFeedback = false) {
      if (document.hidden) return
      if (Math.abs(Date.now() - lastTick) >= WAKE_GAP) {
        wake()
        return
      }
      if (request) {
        if (showFeedback) setRefreshing(true)
        return
      }
      window.clearTimeout(timer)
      const controller = new AbortController()
      const { signal } = controller
      request = controller
      if (showFeedback) setRefreshing(true)
      else if (current) feedback = window.setTimeout(() => setRefreshing(true), 2000)
      timeout = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT)
      try {
        // A disabled public endpoint can return 404 before auth tells us to show login.
        // Keep both checks alive, and count time spent waiting for auth against the snapshot TTL.
        const status = publicMode ? api.getPublicStatus({ signal }) : api.getStatus({ signal })
        const [result, session] = await Promise.allSettled([
          status.then(data => ({ data, received: Date.now() })),
          needsAuth ? verifySession(signal) : undefined,
        ])
        if (request !== controller) return
        if (session.status === 'rejected') throw session.reason
        if (result.status === 'rejected') throw result.reason
        const { data, received } = result.value
        if (signal.aborted || !Array.isArray(data?.accounts) || !Array.isArray(data.events)) {
          throw new Error('状态快照格式异常')
        }
        const server = data.server_time_epoch ? data.server_time_epoch * 1000 : received
        offset = server - received
        current = data
        failures = 0
        needsAuth = false
        setVerified(true)
        setSnapshot(data)
        setSyncedAt(server)
        setError('')
      } catch (cause) {
        if (request !== controller) return
        const timedOut = signal.aborted
        failures++
        setVerified(false)
        if (!current || failures > 1 || timedOut) setError(timedOut ? '状态请求超时' : messageOf(cause))
      } finally {
        // A cancelled request must never clear the replacement's timer or change its UI.
        if (request === controller) {
          clearRequest()
          waking = false
          const time = Date.now() + offset
          setNow(time)
          schedule(failures > 0 || Boolean(current && isStale(current, time)))
        }
      }
    }

    function suspend() {
      clearRequest()
      needsAuth = true
      setVerified(false)
    }
    function wake() {
      suspend()
      if (document.hidden) return
      lastTick = Date.now()
      waking = true
      void refresh()
    }
    function pageShow(event: PageTransitionEvent) {
      if (event.persisted) wake()
    }
    function visibility() {
      if (document.hidden) suspend()
      else wake()
    }

    manual.current = (boost, showFeedback) => {
      if (boost) fastUntil = Date.now() + 30000
      void refresh(showFeedback)
    }
    const clock = window.setInterval(() => {
      if (document.hidden) return
      const time = Date.now()
      if (Math.abs(time - lastTick) >= WAKE_GAP) {
        wake()
        return
      }
      lastTick = time
      if (!waking) setNow(time + offset)
    }, 1000)
    document.addEventListener('visibilitychange', visibility)
    window.addEventListener('pagehide', suspend)
    window.addEventListener('pageshow', pageShow)
    window.addEventListener('online', wake)
    void refresh()
    return () => {
      clearRequest()
      window.clearInterval(clock)
      document.removeEventListener('visibilitychange', visibility)
      window.removeEventListener('pagehide', suspend)
      window.removeEventListener('pageshow', pageShow)
      window.removeEventListener('online', wake)
      manual.current = () => {}
      canSubmit.current = () => false
    }
  }, [publicMode, verifySession])

  useEffect(() => {
    if (follow.current === followCursor) return
    follow.current = followCursor
    if (followCursor) manual.current(false, false)
  }, [followCursor])

  const stale = snapshot != null && isStale(snapshot, now)
  return {
    snapshot, error, stale, now, syncedAt, verified, refreshing,
    canSubmit: () => canSubmit.current(snapshot),
    refresh: (boost = false, showFeedback = false) => manual.current(boost, showFeedback),
  }
}

export type Theme = 'light' | 'dark' | 'system'
const themeKey = 'cdt_switcher_theme'

export function initialTheme(): Theme {
  try {
    const saved = localStorage.getItem(themeKey)
    if (saved === 'light' || saved === 'dark' || saved === 'system') return saved
  } catch { /* Storage may be disabled. */ }
  return 'dark'
}

export function useTheme() {
  const [theme, setTheme] = useState<Theme>(initialTheme)
  useEffect(() => {
    const query = window.matchMedia('(prefers-color-scheme: dark)')
    const apply = () => {
      const dark = theme === 'dark' || (theme === 'system' && query.matches)
      document.documentElement.classList.toggle('dark', dark)
      document.documentElement.style.colorScheme = dark ? 'dark' : 'light'
    }
    apply()
    try { localStorage.setItem(themeKey, theme) } catch { /* Storage may be disabled. */ }
    query.addEventListener('change', apply)
    return () => query.removeEventListener('change', apply)
  }, [theme])
  return { theme, setTheme }
}

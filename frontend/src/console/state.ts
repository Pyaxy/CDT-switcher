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

  const checkAuth = useCallback(async () => {
    const ticket = ++checked.current
    setChecking(true)
    setAuthError('')
    try {
      const me = await api.getAuthMe()
      if (ticket === checked.current) {
        hasAuthRef.current = true
        authedRef.current = Boolean(me.authenticated)
        publicAccessRef.current = Boolean(me.public_access)
        setAuth(me)
      }
    } catch (error) {
      if (ticket === checked.current) setAuthError(messageOf(error))
    } finally {
      if (ticket === checked.current) setChecking(false)
    }
  }, [])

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
      const wasAuthed = authedRef.current
      authedRef.current = false
      bumpSessionGeneration()
      const pub = publicAccessRef.current
      resetPublicUrlIfNeeded(pub)
      if (wasAuthed) setExpiredCount(count => count + 1)
      setAuth(previous => previous ? minimalUnauth(Boolean(previous.public_access)) : previous)
    })

    const onPageShow = (event: PageTransitionEvent) => {
      if (event.persisted) {
        bumpSessionGeneration()
        void checkAuth()
      }
    }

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

    window.addEventListener('pageshow', onPageShow)
    window.addEventListener('storage', onStorage)
    void checkAuth()
    return () => {
      checked.current += 1
      setUnauthorizedHandler(null)
      window.removeEventListener('pageshow', onPageShow)
      window.removeEventListener('storage', onStorage)
    }
  }, [checkAuth])

  return {
    auth,
    checking,
    authError,
    checkAuth,
    notifyLogin,
    logout,
    expiredCount,
    ready: Boolean(auth && (auth.authenticated || !auth.auth_required)),
  }
}

export function useSnapshot(followCursor = false, publicMode = false) {
  const [snapshot, setSnapshot] = useState<StatusResponse | null>(null)
  const [error, setError] = useState('')
  const [now, setNow] = useState(Date.now)
  const [refreshing, setRefreshing] = useState(false)
  const manual = useRef<(boost: boolean, showFeedback: boolean) => void>(() => {})
  const follow = useRef(followCursor)

  useEffect(() => {
    setSnapshot(null)
    setError('')
    let active = true
    let running = false
    let fastUntil = 0
    let transition = false
    let timer: number | undefined
    const requests = new AbortController()

    function schedule() {
      window.clearTimeout(timer)
      if (active && !document.hidden) {
        timer = window.setTimeout(refresh, follow.current || transition || Date.now() < fastUntil ? 2000 : 10000)
      }
    }

    async function refresh(showFeedback = false) {
      if (!active || running || document.hidden) return
      window.clearTimeout(timer)
      running = true
      if (showFeedback) setRefreshing(true)
      try {
        const data = publicMode
          ? await api.getPublicStatus({ signal: requests.signal })
          : await api.getStatus({ signal: requests.signal })
        if (!active) return
        transition = data.state === 'TRANSITION' || Boolean(data.transition?.step)
        setSnapshot(data)
        setError('')
      } catch (error) {
        if (active && !(error instanceof ApiError && error.status === 401)) setError(messageOf(error))
      } finally {
        running = false
        if (showFeedback && active) setRefreshing(false)
        schedule()
      }
    }

    function visibility() {
      if (document.hidden) window.clearTimeout(timer)
      else {
        setNow(Date.now())
        void refresh()
      }
    }

    manual.current = (boost, showFeedback) => {
      if (boost) fastUntil = Date.now() + 30000
      void refresh(showFeedback)
    }
    const clock = window.setInterval(() => { if (!document.hidden) setNow(Date.now()) }, 1000)
    document.addEventListener('visibilitychange', visibility)
    void refresh()
    return () => {
      active = false
      requests.abort()
      window.clearTimeout(timer)
      window.clearInterval(clock)
      document.removeEventListener('visibilitychange', visibility)
      manual.current = () => {}
    }
  }, [publicMode])

  useEffect(() => {
    if (follow.current === followCursor) return
    follow.current = followCursor
    if (followCursor) manual.current(false, false)
  }, [followCursor])

  const generated = parseIsoMs(snapshot?.generated_at)
  const referenceNow = Math.max(now, (snapshot?.server_time_epoch ?? 0) * 1000)
  const age = generated == null ? null : Math.max(0, Math.floor((referenceNow - generated) / 1000))
  const stale = snapshot != null && (age == null || age > (snapshot.stale_after_sec || 180))
  return { snapshot, error, stale, age, now: referenceNow, refreshing, refresh: (boost = false, showFeedback = false) => manual.current(boost, showFeedback) }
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

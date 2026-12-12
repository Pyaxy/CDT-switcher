import type {
  ActionResponse,
  AuthMeResponse,
  ConfigResponse,
  EventsPageResponse,
  LoginResponse,
  LogsResponse,
  MonthlyAnalyticsResponse,
  StatusResponse,
  TelegramOutboxResponse,
  TrafficAnalyticsResponse,
} from '@/types/api'

export class ApiError extends Error {
  status: number
  code?: string
  retryAfterSec?: number
  payload?: unknown

  constructor(
    message: string,
    status: number,
    options?: { code?: string; retryAfterSec?: number; payload?: unknown }
  ) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = options?.code
    this.retryAfterSec = options?.retryAfterSec
    this.payload = options?.payload
  }
}

type UnauthorizedHandler = () => void
let unauthorizedHandler: UnauthorizedHandler | null = null
let sessionGeneration = 0

export function setUnauthorizedHandler(fn: UnauthorizedHandler | null) {
  unauthorizedHandler = fn
}

export function bumpSessionGeneration() {
  sessionGeneration += 1
  return sessionGeneration
}

async function parseJsonSafe(res: Response): Promise<any> {
  const text = await res.text()
  if (!text) return null
  try {
    return JSON.parse(text)
  } catch {
    return { message: text }
  }
}

async function request<T>(
  url: string,
  options: {
    method?: 'GET' | 'POST'
    body?: unknown
    skipUnauthorizedRedirect?: boolean
    signal?: AbortSignal
    attachServerDate?: boolean
  } = {}
): Promise<T> {
  const method = options.method ?? 'GET'
  const headers: Record<string, string> = {
    Accept: 'application/json',
  }
  if (method === 'POST') {
    headers['X-Requested-With'] = 'fetch'
    if (options.body !== undefined) {
      headers['Content-Type'] = 'application/json'
    }
  }

  const reqGen = sessionGeneration
  let res: Response
  try {
    res = await fetch(url, {
      method,
      credentials: 'same-origin',
      headers,
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
      signal: options.signal,
    })
  } catch (err) {
    if (err instanceof Error && err.name === 'AbortError') {
      throw err
    }
    throw new ApiError('无法连接到后端服务，请检查网络或服务状态', 0, {
      code: 'network_error',
    })
  }

  const data = await parseJsonSafe(res)

  if (res.status === 401 && !options.signal?.aborted && !options.skipUnauthorizedRedirect && reqGen === sessionGeneration) {
    unauthorizedHandler?.()
  }

  if (!res.ok) {
    const msg =
      (data && typeof data === 'object' && (data.message || data.error)) ||
      `请求失败 (HTTP ${res.status})`
    throw new ApiError(String(msg), res.status, {
      code: data && typeof data === 'object' ? data.error : undefined,
      retryAfterSec:
        data && typeof data === 'object' && typeof data.retry_after_sec === 'number'
          ? data.retry_after_sec
          : undefined,
      payload: data,
    })
  }

  if (options.attachServerDate && data && typeof data === 'object' && !Array.isArray(data) && data.server_time_epoch == null) {
    const rawDate = res.headers.get('Date')
    const parsedMs = rawDate ? Date.parse(rawDate) : Number.NaN
    if (Number.isFinite(parsedMs)) {
      return { ...data, server_time_epoch: parsedMs / 1000 } as T
    }
  }

  return data as T
}

export const api = {
  getAuthMe(signal?: AbortSignal) {
    return request<AuthMeResponse>('/api/auth/me', {
      signal,
      skipUnauthorizedRedirect: true,
    })
  },

  login(password: string) {
    return request<LoginResponse>('/api/auth/login', {
      method: 'POST',
      body: { password },
      skipUnauthorizedRedirect: true,
    })
  },

  logout(all = false) {
    const qs = all ? '?all=1' : ''
    return request<ActionResponse>(`/api/auth/logout${qs}`, {
      method: 'POST',
      body: {},
      skipUnauthorizedRedirect: true,
    })
  },

  getStatus(options?: { signal?: AbortSignal }) {
    return request<StatusResponse>('/api/status', options)
  },

  getPublicStatus(options?: { signal?: AbortSignal }) {
    return request<StatusResponse>('/api/public/status', {
      ...options,
      skipUnauthorizedRedirect: true,
      attachServerDate: true,
    })
  },

  getTrafficAnalytics(range: '7d' | '30d' | 'month', options?: { signal?: AbortSignal }) {
    return request<TrafficAnalyticsResponse>(
      `/api/analytics/traffic?range=${encodeURIComponent(range)}`,
      options
    )
  },

  getPublicTrafficAnalytics(range: '7d' | '30d' | 'month', options?: { signal?: AbortSignal }) {
    return request<TrafficAnalyticsResponse>(
      `/api/public/analytics/traffic?range=${encodeURIComponent(range)}`,
      { ...options, skipUnauthorizedRedirect: true }
    )
  },

  getMonthlyAnalytics(months = 6, options?: { signal?: AbortSignal }) {
    return request<MonthlyAnalyticsResponse>(
      `/api/analytics/monthly?months=${encodeURIComponent(String(months))}`,
      options
    )
  },

  getPublicMonthlyAnalytics(months = 6, options?: { signal?: AbortSignal }) {
    return request<MonthlyAnalyticsResponse>(
      `/api/public/analytics/monthly?months=${encodeURIComponent(String(months))}`,
      { ...options, skipUnauthorizedRedirect: true }
    )
  },

  getEvents(
    params: { limit?: number; offset?: number; kind?: string; q?: string },
    options?: { signal?: AbortSignal }
  ) {
    const qs = new URLSearchParams()
    if (params.limit !== undefined) qs.set('limit', String(params.limit))
    if (params.offset !== undefined) qs.set('offset', String(params.offset))
    if (params.kind) qs.set('kind', params.kind)
    if (params.q) qs.set('q', params.q)
    return request<EventsPageResponse>(`/api/events?${qs.toString()}`, options)
  },

  getLogs(
    params: { after_seq?: number; level?: string; q?: string; stream_id?: string },
    options?: { signal?: AbortSignal }
  ) {
    const qs = new URLSearchParams()
    if (params.after_seq !== undefined) qs.set('after_seq', String(params.after_seq))
    if (params.level && params.level !== 'ALL') qs.set('level', params.level)
    if (params.q) qs.set('q', params.q)
    if (params.stream_id) qs.set('stream_id', params.stream_id)
    return request<LogsResponse>(`/api/logs?${qs.toString()}`, {
      signal: options?.signal,
    })
  },

  getTelegramOutbox(
    params: { status?: string; limit?: number } = {},
    options?: { signal?: AbortSignal }
  ) {
    const qs = new URLSearchParams()
    if (params.status) qs.set('status', params.status)
    if (params.limit !== undefined) qs.set('limit', String(params.limit))
    const query = qs.toString()
    return request<TelegramOutboxResponse>(
      `/api/telegram/outbox${query ? `?${query}` : ''}`,
      options
    )
  },

  getConfig(options?: { signal?: AbortSignal }) {
    return request<ConfigResponse>('/api/config', options)
  },

  actionSwitch(account?: string) {
    return request<ActionResponse>('/api/actions/switch', {
      method: 'POST',
      body: account ? { account } : {},
    })
  },

  actionBreaker() {
    return request<ActionResponse>('/api/actions/breaker', {
      method: 'POST',
      body: { confirm: true },
    })
  },

  actionResume() {
    return request<ActionResponse>('/api/actions/resume', {
      method: 'POST',
      body: {},
    })
  },

  actionRefreshTraffic() {
    return request<ActionResponse>('/api/actions/refresh-traffic', {
      method: 'POST',
      body: {},
    })
  },

  actionRefreshBilling(account?: string) {
    return request<ActionResponse>('/api/actions/refresh-billing', {
      method: 'POST',
      body: account ? { account } : {},
    })
  },
}

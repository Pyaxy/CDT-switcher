export type GlobalState =
  | 'STEADY'
  | 'TRANSITION'
  | 'BREAKER'
  | 'DEGRADED_MULTI'
  | 'DEGRADED_ZERO'
  | 'UNKNOWN'
  | string

export type ObsStatus =
  | 'RUNNING'
  | 'STARTING'
  | 'STOPPING'
  | 'STOPPED_SC'
  | 'STOPPED_KM'
  | 'NOT_FOUND'
  | 'UNKNOWN'
  | string

export type TransitionStep = 'T1' | 'T2' | 'T3' | 'T4' | 'T5' | string

export type NavTab = 'overview' | 'state' | 'nodes' | 'analytics' | 'activity' | 'settings'

export interface AuthMeResponse {
  authenticated: boolean
  auth_required: boolean
  public_access?: boolean
  read_only: boolean
  version: string
  telegram_enabled: boolean
  billing_enabled: boolean
  billing_guard_enabled?: boolean
  realtime_traffic_enabled: boolean
  managed_by_systemd: boolean
}

export interface LoginResponse {
  ok?: boolean
  error?: string
  message?: string
  retry_after_sec?: number
}

export interface ActionResponse {
  ok: boolean
  message?: string
  error?: string
}

export interface TransitionInfo {
  step: TransitionStep | null
  from: string | null
  to: string | null
  reason?: string | null
  reason_label?: string | null
  origin_state?: GlobalState | null
  started_at?: string | null
  breaker?: boolean
  probe_ok?: number | null
  probe_required?: number | null
  nostock_attempts?: number | null
}

export interface StatusSummary {
  total_accounts: number
  eligible_accounts: number
  total_traffic_gb: number | null
  total_traffic_threshold_gb: number | null
  traffic_sampled_accounts?: number
  traffic_missing_accounts?: number
  traffic_incomplete?: boolean
  total_billing_usd: number | null
  billing_sampled_accounts?: number
  billing_missing_accounts?: number
  billing_incomplete?: boolean
  billing_enabled?: boolean
  billing_guard_enabled?: boolean
  has_stopped_km: boolean
}

export interface RealtimeTrafficInfo {
  provider: string
  gb: number | null
  updated_at: string | null
  stale: boolean
  error: string | null
}

export interface BillingInfo {
  amount: number | null
  currency: string | null
  highwater?: number | null
  threshold_usd?: number | null
  queried_at: string | null
  error: string | null
  summary?: string | null
  products?: string | Record<string, unknown> | Array<Record<string, unknown>> | null
}

export interface AccountStatus {
  key: string
  name: string
  status: ObsStatus
  observed_at: string | null
  service_probe?: { ok: boolean; checked_at: string } | null
  quota_grace_until?: string | null
  region?: string | null
  instance_id?: string | null
  eip?: string | null
  service_port?: number | null
  priority?: number | null
  eip_bound?: boolean
  duty_on?: boolean
  lock_recycling?: boolean
  backoff_until?: string | null
  traffic_gb: number | null
  traffic_updated_at: string | null
  traffic_stale: boolean
  traffic_current_month?: boolean
  traffic_error: string | null
  realtime_traffic: RealtimeTrafficInfo | null
  traffic_threshold_gb: number
  runtime_hours: number
  runtime_limit_hours: number
  billing: BillingInfo | null
  eligibility_reasons: string[]
}

export interface EventItem {
  id?: number
  ts: string
  kind: string
  message: string
}

export interface StatusResponse {
  generated_at: string | null
  server_time_epoch?: number | null
  stale_after_sec: number
  duty: string | null
  state: GlobalState
  scheduling_strategy?: string | null
  transition: TransitionInfo | null
  summary?: StatusSummary | null
  accounts: AccountStatus[]
  events: EventItem[]
}

export interface TrafficPoint {
  ts: string
  gb: number
}

export interface TrafficSeries {
  account: string
  name: string
  points: TrafficPoint[]
  gaps?: Array<{ from: string; to: string }>
}

export interface TrafficAnalyticsResponse {
  range: string
  threshold_gb: number
  series: TrafficSeries[]
}

export interface MonthlyMetricEntry {
  runtime_hours: number
  runtime_sampled?: boolean
  peak_traffic_gb: number | null
  billing_usd: number | null
}

export interface MonthlyAnalyticsResponse {
  months: string[]
  accounts: Array<{ key: string; name: string }>
  data: Record<string, Record<string, MonthlyMetricEntry>>
}

export interface EventsPageResponse {
  items: EventItem[]
  total: number
  kinds: string[]
}

export interface LogEntry {
  seq: number
  ts: string
  level: string
  logger: string
  message: string
}

export interface LogsResponse {
  items: LogEntry[]
  latest_seq: number
  stream_id?: string
  reset?: boolean
}

export interface TelegramOutboxItem {
  id: number
  recipient: string
  status: string
  attempts: number
  created_at: string
  updated_at: string
  last_error: string | null
  preview: string
}

export interface TelegramOutboxResponse {
  enabled: boolean
  counts: {
    pending: number
    sent: number
    dead: number
  }
  items: TelegramOutboxItem[]
}

export interface ConfigResponse {
  scheduling?: Record<string, unknown>
  accounts?: Record<string, Record<string, unknown>> | Array<Record<string, unknown>>
  thresholds?: Record<string, unknown>
  billing?: Record<string, unknown>
  realtime_traffic?: Record<string, unknown>
  telegram?: Record<string, unknown>
  web_ui?: Record<string, unknown>
  env_overrides?: Record<string, string>
  [key: string]: unknown
}

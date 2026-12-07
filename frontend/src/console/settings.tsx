import { useRef, useState } from 'react'
import { ArrowRight, LogOut, RefreshCw, ShieldAlert } from 'lucide-react'
import { toast } from 'sonner'
import { api } from '@/api/client'
import { AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import type { AuthMeResponse } from '@/types/api'
import { STRATEGY_LABELS } from '@/utils/format'
import { Empty, NodeMark, PageHeader, Pending } from './shared'
import { KeyValueGrid, MetricStrip, Section } from './primitives'
import { colorFor, messageOf, useRequest, type LogoutOutcome } from './state'

const labels: Record<string, [string, string?]> = {
  scheduling_strategy: ['调度策略'],
  traffic_threshold_gb: ['月度流量保护阈值', 'GB'], tmax_hours: ['月度运行时长上限', 'h'],
  auto_switch_on_service_down: ['服务中断自动切换'], quota_handover_grace_sec: ['额度交接宽限期', 's'],
  observation_failure_threshold: ['连续观测失败阈值', '次'], patrol_interval_sec: ['巡检间隔', 's'],
  traffic_interval_min: ['流量采样间隔', 'min'], traffic_stale_sec: ['流量采样过期阈值', 's'],
  start_timeout_sec: ['实例启动超时', 's'], probe_interval_sec: ['服务探测间隔', 's'],
  probe_required_success: ['连续探测成功次数', '次'], probe_timeout_sec: ['探测超时', 's'], stop_timeout_sec: ['停机确认超时', 's'],
  nostock_backoff_sec: ['库存退避序列', 's'], traffic_retention_days: ['流量历史保留', '天'], event_retention_days: ['事件历史保留', '天'],
  runtime_retention_months: ['运行记录保留', '个月'], enabled: ['启用'], guard_enabled: ['额度保护'],
  threshold_usd: ['账单阈值', 'USD'], refresh_interval_min: ['刷新间隔', 'min'], stale_sec: ['过期阈值', 's'],
  provider: ['数据来源'], base_url: ['服务地址'], api_key_configured: ['API 凭据'], interval_sec: ['采样间隔', 's'],
  max_rate_mbps: ['线路速率上限', 'Mbps'], counter_timezone: ['计量时区'],
  password_configured: ['访问密码'], password_hashed: ['密码哈希'], trust_proxy: ['反代信任'],
  allow_remote: ['非回环监听'], read_only: ['只读模式'], public_access: ['公开探针页'], session_ttl_hours: ['会话有效期', 'h'],
  trusted_hosts: ['信任域名'],
}

function valueText(value: unknown): string {
  if (value == null || value === '') return '—'
  if (typeof value === 'boolean') return value ? '已启用' : '未启用'
  if (Array.isArray(value)) return value.join(' / ') || '—'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

function formatFactValue(value: unknown, unit?: string): string {
  if (value == null || value === '') return '—'
  if (unit === 's') {
    if (typeof value === 'number' && Number.isFinite(value) && value >= 60 && value % 60 === 0) {
      return `${value / 60} min`
    }
    if (Array.isArray(value) && value.length > 0 && value.every(v => typeof v === 'number' && Number.isFinite(v) && v >= 60 && v % 60 === 0)) {
      return `${value.map(v => Number(v) / 60).join(' / ')} min`
    }
  }
  const text = valueText(value)
  return unit ? `${text} ${unit}` : text
}

function Facts({ fields, scope, overrides, columns = 2 }: {
  fields: Record<string, unknown>; scope?: string; overrides?: Record<string, string>; columns?: 1 | 2
}) {
  return <KeyValueGrid
    columns={columns}
    items={Object.entries(fields).map(([key, value]) => {
      const [name, unit] = labels[key] || [key]
      const override = overrides?.[scope + '.' + key]
      return {
        key,
        label: name,
        badge: override ? <span className="config-env-tag" title={`由环境变量 ${override} 覆盖`}>ENV</span> : undefined,
        value: formatFactValue(value, unit),
      }
    })}
  />
}

export function Settings({ auth, order, onLogout, onTelegram }: { auth: AuthMeResponse; order: string[]; onLogout: (all?: boolean) => Promise<LogoutOutcome>; onTelegram: () => void }) {
  const config = useRequest('config', signal => api.getConfig({ signal }))
  const [confirm, setConfirm] = useState(false)
  const [busy, setBusy] = useState(false)
  const trigger = useRef<HTMLButtonElement>(null)

  async function logout(all = false) {
    if (busy || !auth.auth_required) return
    setBusy(true)
    try {
      const outcome = await onLogout(all)
      setConfirm(false)
      if (outcome === 'session_expired') {
        toast.warning('当前会话已过期，未能注销其他设备，请重新登录后再执行全设备注销')
      } else {
        toast.success(outcome === 'all_revoked' ? '已注销所有设备' : '已退出登录')
      }
    } catch (error) { toast.error(messageOf(error)) }
    finally { setBusy(false) }
  }

  const data = config.data
  const rawAccounts = data?.accounts
  const accounts = Array.isArray(rawAccounts) ? rawAccounts : Object.entries(rawAccounts || {}).map(([key, value]) => ({ key, ...value } as Record<string, unknown>))
  const strategy = String(data?.scheduling?.strategy || '')
  const thresholdFields = data ? {
    scheduling_strategy: STRATEGY_LABELS[strategy] || strategy || '策略未知',
    ...(data.thresholds || {}),
  } : {}
  return <>
    <PageHeader title="系统" />
    <div className="view-stack">
      <Section title="运行环境" headerRule="none" className="settings-env-section">
        <MetricStrip
          columns={3}
          items={[
            {
              key: 'perm',
              label: '管理权限',
              mono: false,
              value: <span className="node-state" data-tone={auth.read_only ? 'amber' : 'emerald'}><i className="signal-dot" aria-hidden="true" /><strong>{auth.read_only ? '只读' : '可操作'}</strong></span>,
            },
            { key: 'systemd', label: '进程托管', value: auth.managed_by_systemd ? 'systemd' : '独立运行' },
            { key: 'auth', label: '访问认证', mono: false, value: auth.auth_required ? '密码认证' : '免密' },
          ]}
        />
      </Section>
      {auth.auth_required && <section className="settings-session-bar">
        <div className="settings-session-copy">
          <h2>登录会话</h2>
        </div>
        <div className="settings-session-actions">
          <Button variant="outline" className="action-secondary" disabled={busy} onClick={() => logout()}><LogOut size={14} />退出当前设备</Button>
          <Button ref={trigger} variant="outline" className="action-danger-fuse" disabled={busy} onClick={() => setConfirm(true)}><ShieldAlert size={14} />注销所有设备</Button>
        </div>
      </section>}
      <div className="system-section-heading">
        <h2>生效配置</h2>
        <div className="toolbar">
          <Button variant="outline" className="action-secondary" disabled={config.busy} onClick={config.reload}><RefreshCw size={14} />重载配置</Button>
        </div>
      </div>
      {config.error ? <Empty text={config.error} retry={config.reload} /> : !data ? <Pending /> : <>
        <Section title="调度策略与运行阈值" level="sub">
          <Facts fields={thresholdFields} scope="thresholds" overrides={data.env_overrides} />
        </Section>
        {accounts.length > 0 && <Section title="节点配置" level="sub">
          <Table><TableHeader><TableRow>{['节点', '实例', '区域', '弹性公网 IP', '优先级'].map(name => <TableHead key={name}>{name}</TableHead>)}</TableRow></TableHeader>
            <TableBody>{accounts.map((node, index) => {
              const key = String(node.key ?? index)
              return <TableRow key={key}><TableCell><NodeMark color={colorFor(key, order)}>{String(node.instance_name || node.name || key)}</NodeMark></TableCell>
                <TableCell className="mono-meta">{valueText(node.instance_id)}</TableCell><TableCell className="mono-meta">{valueText(node.region_id || node.region)}</TableCell>
                <TableCell className="mono-meta">{valueText(node.eip)}</TableCell><TableCell className="mono-meta">{valueText(node.priority)}</TableCell></TableRow>
            })}</TableBody>
          </Table>
        </Section>}
        <div className="settings-integrations">
          <Section title="账单采集" level="sub"><Facts columns={1} fields={data.billing || { enabled: auth.billing_enabled }} scope="billing" overrides={data.env_overrides} /></Section>
          <Section title="实时流量" level="sub"><Facts columns={1} fields={data.realtime_traffic || { enabled: auth.realtime_traffic_enabled }} scope="realtime_traffic" overrides={data.env_overrides} /></Section>
          <Section
            title="Telegram 通知"
            level="sub"
            action={auth.telegram_enabled && <Button variant="ghost" size="sm" onClick={onTelegram}>发件箱 <ArrowRight size={13} /></Button>}
          >
            <Facts columns={1} fields={data.telegram || { enabled: auth.telegram_enabled }} scope="telegram" overrides={data.env_overrides} />
          </Section>
        </div>
        {data.web_ui && <Section title="Web 控制台安全" level="sub">
          <Facts fields={data.web_ui} scope="web_ui" overrides={data.env_overrides} />
        </Section>}
      </>}
    </div>
    <AlertDialog open={confirm} onOpenChange={open => { if (!busy) setConfirm(open) }}>
      <AlertDialogContent className="operation-dialog" onCloseAutoFocus={event => { event.preventDefault(); trigger.current?.focus() }}>
        <AlertDialogHeader className="operation-heading"><AlertDialogTitle>注销所有设备</AlertDialogTitle><AlertDialogDescription className="operation-description">包括当前设备在内，所有会话均需重新登录。</AlertDialogDescription></AlertDialogHeader>
        <AlertDialogFooter className="operation-actions"><AlertDialogCancel variant="outline" className="action-secondary" disabled={busy}>取消</AlertDialogCancel><Button className="danger-solid" disabled={busy} onClick={() => logout(true)}>{busy ? '正在注销…' : '确认注销'}</Button></AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </>
}

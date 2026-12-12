import { useEffect, useMemo, useRef, useState } from 'react'
import type { FormEvent, KeyboardEvent, ReactNode } from 'react'
import { ArrowRight, Eye, EyeOff, Monitor, Moon, RefreshCw, Sun } from 'lucide-react'
import { toast } from 'sonner'
import { api, ApiError, bumpSessionGeneration } from '@/api/client'
import { AlertDialog, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Toaster } from '@/components/ui/sonner'
import type { AuthMeResponse, NavTab } from '@/types/api'
import { formatDateTime } from '@/utils/format'
import { ActivityView, TelegramView } from './activity'
import { Analytics } from './charts'
import { ChoiceMenu } from './choice-menu'
import { Nodes, NodeSheet } from './nodes'
import { Overview, type OperationRequest } from './overview'
import { Settings } from './settings'
import { SchedulerStatus } from './scheduler-status'
import { useLastPresent, useMotionInput, useSelectionMarker } from './motion'
import { Brand, Empty, Notice, Pending } from './shared'
import { messageOf, nextCandidates, nodeName, restoreFocus, useSession, useSnapshot, useTheme, type LogoutOutcome } from './state'

type ConsoleScreen = NavTab | 'telegram'
type PublicScreen = 'overview' | 'state' | 'analytics'

const navigation = [
  { id: 'overview', label: '总览' },
  { id: 'state', label: '状态' },
  { id: 'nodes', label: '节点' },
  { id: 'analytics', label: '用量' },
  { id: 'activity', label: '活动' },
  { id: 'settings', label: '系统' },
] as const

const publicNavigation = [
  { id: 'overview', label: '总览' },
  { id: 'state', label: '状态' },
  { id: 'analytics', label: '用量' },
] as const

const PUBLIC_AUTH: AuthMeResponse = {
  authenticated: false,
  auth_required: true,
  public_access: true,
  read_only: true,
  version: '',
  telegram_enabled: false,
  billing_enabled: false,
  billing_guard_enabled: false,
  realtime_traffic_enabled: false,
  managed_by_systemd: false,
}

function isAdminPath() {
  const path = window.location.pathname.toLowerCase()
  return path === '/admin' || path === '/admin/'
}

const themes = [
  { value: 'light', label: '浅色', icon: <Sun size={15} strokeWidth={1.5} aria-hidden="true" /> },
  { value: 'dark', label: '深色', icon: <Moon size={15} strokeWidth={1.5} aria-hidden="true" /> },
  { value: 'system', label: '跟随系统', icon: <Monitor size={15} strokeWidth={1.5} aria-hidden="true" /> },
] as const

function Login({ checkAuth, theme }: { checkAuth: () => Promise<void>; theme: ReactNode }) {
  const [password, setPassword] = useState('')
  const [visible, setVisible] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [deadline, setDeadline] = useState(0)
  const [now, setNow] = useState(Date.now)
  const seconds = Math.max(0, Math.ceil((deadline - now) / 1000))

  useEffect(() => {
    if (!seconds) return
    const timer = window.setTimeout(() => setNow(Date.now()), 350)
    return () => window.clearTimeout(timer)
  }, [now, seconds])

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!password || pending || seconds) return
    setPending(true)
    setError('')
    try {
      const result = await api.login(password)
      if (!result.ok) throw new ApiError(result.message || result.error || '登录失败', 400, { retryAfterSec: result.retry_after_sec })
      await checkAuth()
    } catch (error) {
      setError(messageOf(error))
      if (error instanceof ApiError && error.retryAfterSec) {
        const time = Date.now()
        setNow(time)
        setDeadline(time + error.retryAfterSec * 1000)
      }
    } finally { setPending(false) }
  }

  return <div className="login-page">
    <header className="login-header"><Brand />{theme}</header>
    <main className="login-main">
      <section className="login-card">
        <div className="login-title"><h1>登录</h1></div>
        <form onSubmit={submit}>
          <div className="login-field"><Label htmlFor="management-password">管理密码</Label>
            <div className="login-input"><Input id="management-password" autoComplete="current-password" autoFocus
              type={visible ? 'text' : 'password'} value={password} onChange={event => setPassword(event.target.value)} disabled={pending} />
              <Button variant="ghost" size="icon-sm" aria-label={visible ? '隐藏密码' : '显示密码'} type="button" onClick={() => setVisible(!visible)}>
                {visible ? <EyeOff size={16} /> : <Eye size={16} />}
              </Button>
            </div>
          </div>
          {error && <Notice tone="rose">{error}</Notice>}
          <Button className="login-submit" size="lg" type="submit" disabled={pending || seconds > 0 || !password}>
            {seconds ? seconds + ' 秒后重试' : pending ? '正在验证…' : '登录'}
          </Button>
        </form>
      </section>
    </main>
  </div>
}

function currentRoute() {
  const [id, query] = window.location.hash.slice(1).split('?')
  const screens: ConsoleScreen[] = ['overview', 'state', 'nodes', 'activity', 'analytics', 'settings', 'telegram']
  const screen = screens.find(item => item === id) ?? 'overview'
  return { screen, account: screen === 'analytics' ? new URLSearchParams(query).get('node') ?? undefined : undefined, animate: false }
}

const PUBLIC_NODE_KEY_RE = /^node-\d+$/

function currentPublicRoute() {
  const [id, query] = window.location.hash.slice(1).split('?')
  const screens: PublicScreen[] = ['overview', 'state', 'analytics']
  const screen = screens.find(item => item === id) ?? 'overview'
  const rawNode = screen === 'analytics' ? new URLSearchParams(query).get('node') : null
  const account = rawNode && PUBLIC_NODE_KEY_RE.test(rawNode) ? rawNode : undefined
  return { screen, account, animate: false }
}

function Shell({ auth, items = navigation, publicMode = false, children, active, navigate, themeNode, snapshotTime, syncedAt, stale, error, refresh, refreshing }: {
  auth: AuthMeResponse
  items?: ReadonlyArray<{ readonly id: ConsoleScreen; readonly label: string }>
  publicMode?: boolean
  children: ReactNode
  active: ConsoleScreen
  navigate: (tab: ConsoleScreen) => void
  themeNode: ReactNode
  snapshotTime?: string | null
  syncedAt?: number
  stale: boolean
  error: string
  refresh: () => void
  refreshing: boolean
}) {
  const navActive = active === 'telegram' ? 'settings' : active
  const { track, marker } = useSelectionMarker<HTMLElement>(navActive, 'underline')
  const syncStatus = error ? '正在重连' : stale ? '快照过期' : ''
  const syncTitle = [
    syncStatus, snapshotTime && '快照更新于 ' + formatDateTime(snapshotTime),
    syncedAt && '上次同步于 ' + formatDateTime(new Date(syncedAt).toISOString()),
  ].filter(Boolean).join('\n')
  const showReadOnlyNotice = !publicMode && auth.read_only
  return <div className="console-layout">
    <a className="skip-link" href="#main-content" onClick={event => {
      event.preventDefault()
      document.getElementById('main-content')?.focus()
    }}>跳至主内容</a>
    <header className="console-top">
      <div className="console-top-inner">
        <a className="brand-home" href="#overview" aria-label="CDT-switcher 总览" onClick={event => { event.preventDefault(); navigate('overview') }}><Brand /></a>
        <nav ref={track} aria-label="主导航" className="console-nav"><span ref={marker} className="selection-marker" aria-hidden="true" />{items.map(entry => <a key={entry.id}
          href={'#' + entry.id} aria-current={navActive === entry.id ? 'page' : undefined}
          onClick={event => {
            if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
            event.preventDefault()
            navigate(entry.id)
          }}>{entry.label}</a>)}</nav>
        <div className="console-tools">
          <span className="sync-status" role="status">{syncStatus}</span>
          <Button variant="ghost" size="icon" className="tool-icon-btn" onClick={refresh}
            aria-label={syncStatus ? syncStatus + '，刷新状态快照' : '刷新状态快照'} aria-busy={refreshing || undefined}
            title={syncTitle || '刷新状态快照'}><RefreshCw className="snapshot-refresh-icon" size={15} strokeWidth={1.5} /></Button>
          {themeNode}
        </div>
      </div>
    </header>
    <main className="page-frame console-page" data-view={active} id="main-content" tabIndex={-1}>
      {showReadOnlyNotice && <Notice tone="amber">只读模式</Notice>}
      {children}
    </main>
  </div>
}

const actionText = {
  switch: {
    title: '确认节点轮换',
    description: '接替节点通过 TCP 探测后才会停止原节点；若预计节点无库存，系统会自动改选其他可用备用节点。',
    explicitDescription: '接替节点通过 TCP 探测后，才会停止原节点。',
    button: '确认轮换',
  },
  resume: { title: '恢复自动调度', description: '解除保护停机或空转状态，尝试启动符合资格的节点并恢复转发。', button: '确认恢复' },
  breaker: { title: '全局保护停机', description: '所有受管实例将进入节省停机，转发服务会中断。', button: '立即停机' },
}

type WorkspaceProps = { themeNode: ReactNode; verifySession: (signal: AbortSignal) => Promise<void> }

function Workspace({ auth, onLogout, themeNode, verifySession }: WorkspaceProps & {
  auth: AuthMeResponse; onLogout: (all?: boolean) => Promise<LogoutOutcome>
}) {
  const [route, setRoute] = useState(currentRoute)
  const active = route.screen === 'telegram' && !auth.telegram_enabled ? 'activity' : route.screen
  const { snapshot, error, stale, now, refresh, refreshing, syncedAt, verified, canSubmit } = useSnapshot(active === 'state', verifySession)
  const [nodeKey, setNodeKey] = useState<string>()
  const [operation, setOperation] = useState<OperationRequest & { from?: string | null; expected?: string }>()
  const [token, setToken] = useState('')
  const [busy, setBusy] = useState(false)
  const [settling, setSettling] = useState(false)
  const settleTimer = useRef<number | undefined>(undefined)
  const detailAnchor = useRef<HTMLElement | null>(null)
  const actionAnchor = useRef<HTMLElement | null>(null)
  const previousOrder = useRef<string[]>([])
  useEffect(() => {
    const sync = () => { setRoute(currentRoute()); setNodeKey(undefined) }
    window.addEventListener('popstate', sync)
    window.addEventListener('hashchange', sync)
    return () => {
      window.removeEventListener('popstate', sync)
      window.removeEventListener('hashchange', sync)
      window.clearTimeout(settleTimer.current)
    }
  }, [])

  const keys = snapshot?.accounts.map(node => node.key).join('\0') ?? ''
  const order = useMemo(() => {
    const incoming = keys ? keys.split('\0') : []
    if (!previousOrder.current.length) previousOrder.current = incoming
    else previousOrder.current = [...previousOrder.current, ...incoming.filter(key => !previousOrder.current.includes(key))]
    return previousOrder.current
  }, [keys])
  const node = snapshot?.accounts.find(account => account.key === nodeKey)
  const duty = snapshot?.accounts.find(item => item.key === snapshot.duty)
  const moving = snapshot?.state === 'TRANSITION' || Boolean(snapshot?.transition?.step)
  const breaking = Boolean(snapshot?.transition?.breaker)
  const locked = Boolean(auth.read_only || stale || error || !snapshot || moving || busy || settling)
  // Emergency breaker can preempt any non-breaker transition (rotator.submit_intent('BREAKER'))
  const breakerLocked = Boolean(auth.read_only || stale || error || !snapshot || busy || settling || snapshot.state === 'BREAKER' || breaking)
  const candidate = snapshot && nextCandidates(snapshot)[0]
  const target = operation?.target ? snapshot?.accounts.find(account => account.key === operation.target) : candidate
  const display = useLastPresent(operation ? { request: operation, target, duty, token } : undefined)
  const confirm = display && actionText[display.request.kind]
  const opLocked = operation?.kind === 'breaker' ? breakerLocked : locked
  const routeChanged = operation?.kind === 'switch' &&
    (operation.from !== snapshot?.duty || operation.expected !== target?.key)
  const cannotSubmit = !operation || !verified || routeChanged || opLocked ||
    (operation.kind === 'resume' && snapshot?.state !== 'BREAKER' && snapshot?.state !== 'DEGRADED_ZERO') ||
    (operation.kind === 'breaker' && token !== 'CONFIRM') ||
    (operation.kind === 'switch' && (!target || target.key === snapshot?.duty || target.eligibility_reasons.length > 0 || snapshot?.state === 'BREAKER'))

  function navigate(screen: ConsoleScreen, account?: string) {
    if (screen !== route.screen || account !== route.account) {
      setRoute({ screen, account, animate: document.documentElement.dataset.input === 'pointer' })
      setNodeKey(undefined)
      const hash = '#' + screen + (account ? '?' + new URLSearchParams({ node: account }) : '')
      window.history.pushState(null, '', hash)
      window.scrollTo(0, 0)
      restoreFocus(document.getElementById('main-content'))
    }
  }
  function openNode(key: string, anchor?: HTMLElement) {
    detailAnchor.current = anchor ?? (document.activeElement instanceof HTMLElement ? document.activeElement : null)
    setNodeKey(key)
  }
  function openOperation(request: OperationRequest) {
    const isLocked = request.kind === 'breaker' ? breakerLocked : locked
    if (isLocked) return
    const element = document.activeElement
    actionAnchor.current = element instanceof HTMLElement && element.getAttribute('role') !== 'menuitem' ? element :
      document.querySelector<HTMLButtonElement>('.page-actions button')
    setToken('')
    setOperation({ ...request, from: snapshot?.duty, expected: request.target ?? candidate?.key })
  }

  async function runOperation() {
    if (!operation || cannotSubmit || !canSubmit()) return
    setBusy(true)
    try {
      // Overview auto-switch sends undefined so backend retains NoStock auto-failover;
      // Nodes/NodeSheet targeted switch sends explicit account.
      const result = operation.kind === 'switch' ? await api.actionSwitch(operation.target)
        : operation.kind === 'resume' ? await api.actionResume() : await api.actionBreaker()
      if (!result.ok) throw new Error(result.error || result.message || '操作失败')
      setOperation(undefined)
      setSettling(true)
      window.clearTimeout(settleTimer.current)
      settleTimer.current = window.setTimeout(() => setSettling(false), 2500)
      refresh(true)
      toast.success(operation.kind === 'switch' ? '轮换请求已提交' : operation.kind === 'resume' ? '恢复请求已提交' : '保护停机请求已提交')
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 401)) toast.error(messageOf(error))
    }
    finally { setBusy(false) }
  }

  function confirmOnEnter(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === 'Enter' && !cannotSubmit) void runOperation()
  }

  return <Shell auth={auth} active={active} navigate={navigate} themeNode={themeNode} snapshotTime={snapshot?.generated_at} syncedAt={syncedAt}
    stale={stale} error={error} refresh={() => refresh(false, true)} refreshing={refreshing}>
    <div key={active} className="console-view" data-route-enter={route.animate || undefined}>{active === 'analytics' ? <Analytics key={route.account ?? 'usage-default'} order={order} billing={auth.billing_enabled}
        snapshot={snapshot} initialAccount={route.account} locked={Boolean(auth.read_only || stale || error || moving || busy || settling)} onRefresh={() => refresh(true)} />
      : active === 'state' ? <SchedulerStatus snapshot={snapshot} stale={stale} now={now} error={error} retry={() => refresh()} />
      : active === 'activity' ? <ActivityView />
      : active === 'settings' ? <Settings auth={auth} order={order} onLogout={onLogout} onTelegram={() => navigate('telegram')} />
      : active === 'telegram' ? <TelegramView />
      : !snapshot ? error ? <Empty text={error} retry={() => refresh()} /> : <Pending text="正在获取调度状态…" />
      : active === 'overview' ? <Overview snapshot={snapshot} auth={auth} locked={locked} breakerLocked={breakerLocked} stale={stale} now={now}
        onAction={openOperation} onNode={openNode} onStatus={() => navigate('state')} onNodes={() => navigate('nodes')}
        onUsage={() => navigate('analytics')} onActivity={() => navigate('activity')} />
      : <Nodes snapshot={snapshot} auth={auth} locked={locked} stale={stale} onDetail={openNode}
          onSwitch={target => openOperation({ kind: 'switch', target })} />}</div>
    <NodeSheet node={node} current={node?.key === snapshot?.duty && !stale} auth={auth} locked={locked}
      breaker={snapshot?.state === 'BREAKER'} stale={stale} maxAge={snapshot?.stale_after_sec || 180}
      now={now} refresh={() => refresh(true)} onSwitch={target => openOperation({ kind: 'switch', target })}
      onUsage={account => navigate('analytics', account)} onClose={() => setNodeKey(undefined)} focusBack={() => restoreFocus(detailAnchor.current)} />
    <AlertDialog open={Boolean(operation)} onOpenChange={open => { if (!open && !busy) setOperation(undefined) }}>
      <AlertDialogContent className="operation-dialog" onCloseAutoFocus={event => { event.preventDefault(); restoreFocus(actionAnchor.current) }}>
        {display && confirm && <>
          <AlertDialogHeader className="operation-heading">
            <AlertDialogTitle>{display.request.target ? '切换到目标节点' : confirm.title}</AlertDialogTitle>
          </AlertDialogHeader>
          {display.request.kind === 'switch' && display.target &&
            <dl className="confirm-route">
              <div><dt>原节点</dt><dd>{nodeName(display.duty, '暂无当班')}</dd></div>
              <ArrowRight size={17} aria-hidden="true" />
              <div><dt>{display.request.target ? '接替节点' : '预计接替'}</dt><dd>{nodeName(display.target)}</dd></div>
            </dl>}
          <AlertDialogDescription className="operation-description">
            {routeChanged ? '当班或预计接替节点已变化，请取消后重新发起轮换。'
              : stale || error ? '暂时无法确认调度状态，请等待同步恢复。'
              : !verified && refreshing ? '正在核对最新状态…'
              : display.request.kind === 'switch' && !display.duty
              ? '调度器将启动符合接管条件的节点并探测 TCP 端口。'
              : display.request.kind === 'switch' && display.request.target
                ? actionText.switch.explicitDescription
                : confirm.description}
          </AlertDialogDescription>
          {display.request.kind === 'breaker' && <div className="confirm-field"><Label htmlFor="breaker-token">输入 <code>CONFIRM</code> 确认操作</Label><Input id="breaker-token" className="mono-meta" placeholder="CONFIRM" autoComplete="off" value={display.token}
            onChange={event => setToken(event.target.value)} onKeyDown={confirmOnEnter} /></div>}
          <AlertDialogFooter className="operation-actions"><AlertDialogCancel variant="outline" className="action-secondary" disabled={busy}>取消</AlertDialogCancel>
            <Button className={display.request.kind === 'breaker' ? 'danger-solid' : 'action-primary'} disabled={cannotSubmit} onClick={runOperation}>{busy ? '提交中…' : confirm.button}</Button>
          </AlertDialogFooter>
        </>}
      </AlertDialogContent>
    </AlertDialog>
  </Shell>
}

function PublicWorkspace({ themeNode, verifySession }: WorkspaceProps) {
  const [route, setRoute] = useState(currentPublicRoute)
  const active = route.screen
  const { snapshot, error, stale, now, refresh, refreshing, syncedAt } = useSnapshot(active === 'state', verifySession, true)
  const previousOrder = useRef<string[]>([])

  useEffect(() => {
    const sync = () => {
      const rawHash = window.location.hash.slice(1)
      const [id, query] = rawHash.split('?')
      const next = currentPublicRoute()
      const expectedHash = next.screen === 'analytics' && next.account
        ? `analytics?node=${next.account}`
        : next.screen
      if ((id && id !== next.screen) || (query !== undefined && rawHash !== expectedHash)) {
        window.history.replaceState(null, '', '#' + expectedHash)
      }
      setRoute(next)
    }
    sync()
    window.addEventListener('popstate', sync)
    window.addEventListener('hashchange', sync)
    return () => {
      window.removeEventListener('popstate', sync)
      window.removeEventListener('hashchange', sync)
    }
  }, [])

  const keys = snapshot?.accounts.map(node => node.key).join('\0') ?? ''
  const order = useMemo(() => {
    const incoming = keys ? keys.split('\0') : []
    if (!previousOrder.current.length) previousOrder.current = incoming
    else previousOrder.current = [...previousOrder.current, ...incoming.filter(key => !previousOrder.current.includes(key))]
    return previousOrder.current
  }, [keys])

  function navigate(screen: ConsoleScreen, account?: string) {
    const target: PublicScreen = screen === 'state' || screen === 'analytics' ? screen : 'overview'
    if (target !== route.screen || account !== route.account) {
      setRoute({ screen: target, account, animate: document.documentElement.dataset.input === 'pointer' })
      const hash = '#' + target + (target === 'analytics' && account ? '?' + new URLSearchParams({ node: account }) : '')
      window.history.pushState(null, '', hash)
      window.scrollTo(0, 0)
      restoreFocus(document.getElementById('main-content'))
    }
  }

  const noop = () => {}

  return <Shell auth={PUBLIC_AUTH} items={publicNavigation} publicMode active={active} navigate={navigate} themeNode={themeNode}
    snapshotTime={snapshot?.generated_at} syncedAt={syncedAt} stale={stale} error={error} refresh={() => refresh(false, true)} refreshing={refreshing}>
    <div key={active} className="console-view" data-route-enter={route.animate || undefined}>
      {active === 'analytics'
        ? <Analytics key={route.account ?? 'usage-default'} publicMode order={order} billing={false}
            snapshot={snapshot} initialAccount={route.account} locked onRefresh={noop} />
        : active === 'state'
          ? <SchedulerStatus snapshot={snapshot} publicMode stale={stale} now={now} error={error} retry={() => refresh()} />
          : !snapshot
            ? error ? <Empty text={error} retry={() => refresh()} /> : <Pending text="正在获取调度状态…" />
            : <Overview snapshot={snapshot} auth={PUBLIC_AUTH} publicMode locked breakerLocked stale={stale} now={now}
                onAction={noop} onNode={key => navigate('analytics', key)} onStatus={() => navigate('state')}
                onNodes={noop} onUsage={() => navigate('analytics')} onActivity={noop} />}
    </div>
  </Shell>
}

export function App() {
  useMotionInput()
  const session = useSession()
  const { theme, setTheme } = useTheme()
  const [adminRoute, setAdminRoute] = useState(isAdminPath)
  const handledExpiredRef = useRef(0)
  useEffect(() => {
    const syncPath = () => setAdminRoute(isAdminPath())
    window.addEventListener('popstate', syncPath)
    return () => window.removeEventListener('popstate', syncPath)
  }, [])
  const isLight = theme === 'light'
  const themeNode = <ChoiceMenu label="切换外观" value={theme} onChange={setTheme} choices={themes} align="end" iconOnly
    triggerIcon={isLight ? <Moon size={15} strokeWidth={1.5} aria-hidden="true" /> : <Sun size={15} strokeWidth={1.5} aria-hidden="true" />}
    className="tool-icon-btn" />
  // In public_access mode, /admin is the login entry; once authenticated, / directly renders the full admin console.
  const usePublicProbe = Boolean(session.auth?.public_access && !session.ready && !adminRoute)
  // Workspaces revalidate in place. Only the login/boot screen needs a full check.
  useEffect(() => {
    if (session.ready || usePublicProbe) return
    const restore = (event: PageTransitionEvent) => {
      if (event.persisted) {
        bumpSessionGeneration()
        void session.checkAuth()
      }
    }
    window.addEventListener('pageshow', restore)
    return () => window.removeEventListener('pageshow', restore)
  }, [session.ready, session.checkAuth, usePublicProbe])
  useEffect(() => {
    if (session.auth?.public_access && session.ready && adminRoute) {
      window.history.replaceState(null, '', '/' + window.location.hash)
      setAdminRoute(false)
    }
  }, [session.auth?.public_access, session.ready, adminRoute])
  useEffect(() => {
    if (session.expiredCount > handledExpiredRef.current) {
      handledExpiredRef.current = session.expiredCount
      if (session.auth?.public_access && !session.ready && !adminRoute) {
        toast.info('登录已过期，已切换为公开视图')
      }
    }
  }, [session.expiredCount, session.auth?.public_access, session.ready, adminRoute])
  useEffect(() => {
    if (!session.auth) return
    document.title = usePublicProbe ? 'CDT-switcher 状态' : 'CDT-switcher 控制台'
  }, [session.auth, usePublicProbe])
  return <>
    {session.checking ? <div className="boot-screen"><Brand /><Pending text="正在连接服务…" /></div>
      : session.authError ? <div className="boot-screen"><Brand /><Empty text={session.authError} retry={session.checkAuth} /></div>
      : usePublicProbe ? <PublicWorkspace verifySession={session.verifySession} themeNode={themeNode} />
      : !session.ready || !session.auth ? <Login checkAuth={session.notifyLogin} theme={themeNode} />
        : <Workspace verifySession={session.verifySession} auth={session.auth} onLogout={session.logout} themeNode={themeNode} />}
    <Toaster theme={theme} position="bottom-right" />
  </>
}

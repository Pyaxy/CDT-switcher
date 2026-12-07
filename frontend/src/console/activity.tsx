import { useEffect, useRef, useState } from 'react'
import { ArrowDownToLine, ChevronLeft, ChevronRight, Clipboard, RefreshCw, Search } from 'lucide-react'
import { toast } from 'sonner'
import { api } from '@/api/client'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import type { LogEntry } from '@/types/api'
import { formatDateTime } from '@/utils/format'
import { ChoiceMenu } from './choice-menu'
import { Empty, EventKind, EventTime, LogEmpty, Notice, PageHeader, Pending, Segmented, StatusBadge } from './shared'
import { Section } from './primitives'
import { messageOf, useRequest } from './state'

const activityTabs = [['events', '事件'], ['logs', '实时日志']] as const
const pageSize = 20

async function copy(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    toast.success('已复制')
  } catch { toast.error('浏览器未授予剪贴板权限') }
}

function SearchInput({ label, value, onChange }: { label: string; value: string; onChange: (text: string) => void }) {
  return <label className="search-control"><Search size={14} /><Input aria-label={label} placeholder={label} value={value} onChange={event => onChange(event.target.value)} /></label>
}

function useDebounced(value: string) {
  const [result, setResult] = useState(value)
  useEffect(() => {
    const timer = window.setTimeout(() => setResult(value.trim()), 260)
    return () => window.clearTimeout(timer)
  }, [value])
  return result
}

function Events() {
  const [filter, setFilter] = useState('')
  const [search, setSearch] = useState('')
  const [offset, setOffset] = useState(0)
  const [kinds, setKinds] = useState<string[]>([])
  const query = useDebounced(search)
  const result = useRequest(JSON.stringify([filter, query, offset]), signal => api.getEvents({ limit: pageSize, offset, kind: filter, q: query }, { signal }))
  useEffect(() => {
    if (result.data?.kinds?.length) setKinds(previous => Array.from(new Set([...previous, ...result.data!.kinds])))
  }, [result.data])
  const pages = Math.max(1, Math.ceil((result.data?.total ?? 0) / pageSize))
  const page = Math.floor(offset / pageSize) + 1
  return <Section className="events-board">
    <div className="table-tools">
      <SearchInput label="搜索事件" value={search} onChange={value => { setSearch(value); setOffset(0) }} />
      <div className="toolbar">
        <ChoiceMenu label="事件类型" value={filter}
          choices={[{ value: '', label: '全部类型' }, ...kinds.map(kind => ({ value: kind, label: kind }))]}
          onChange={value => { setFilter(value); setOffset(0) }} />
        <Button size="icon" variant="outline" className="action-secondary" aria-label="刷新事件" title="刷新事件" onClick={result.reload} disabled={result.busy}><RefreshCw size={14} /></Button>
      </div>
    </div>
    {result.error ? <Empty text={result.error} retry={result.reload} /> : !result.data ? <Pending /> : result.data.items.length ? <>
      <ol className="event-feed">
        {result.data.items.map((event, index) => {
          const id = String(event.id ?? event.ts + index)
          const datetime = formatDateTime(event.ts)
          const previousDate = index > 0 ? formatDateTime(result.data!.items[index - 1].ts).slice(0, 10) : ''
          return <li key={id}>
            {datetime.slice(0, 10) !== previousDate && <div className="event-date-heading">{datetime.slice(0, 10)}</div>}
            <div className="feed-row">
              <EventTime iso={event.ts} date={false} />
              <div className="feed-item">
                <EventKind kind={event.kind} />
                <p>{event.message}</p>
                <Button className="event-copy" variant="ghost" size="icon-sm" aria-label={'复制事件 · ' + event.kind} title="复制事件"
                  onClick={() => copy(datetime + ' [' + event.kind + '] ' + event.message)}><Clipboard size={14} /></Button>
              </div>
            </div>
          </li>
        })}
      </ol>
      {pages > 1 && <div className="pagination"><span>共 {result.data.total} 条事件</span><div>
        <Button variant="outline" size="icon-sm" aria-label="上一页" disabled={page <= 1} onClick={() => setOffset(Math.max(0, offset - pageSize))}><ChevronLeft size={15} /></Button>
        <span>{page} / {pages}</span>
        <Button variant="outline" size="icon-sm" aria-label="下一页" disabled={page >= pages} onClick={() => setOffset(offset + pageSize)}><ChevronRight size={15} /></Button>
      </div></div>}
    </> : <Empty text="没有符合条件的事件" />}
  </Section>
}

function Logs() {
  const [level, setLevel] = useState('ALL')
  const [search, setSearch] = useState('')
  const [revision, setRevision] = useState(0)
  const [follow, setFollow] = useState(true)
  const [logs, setLogs] = useState<LogEntry[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [reset, setReset] = useState(false)
  const list = useRef<HTMLDivElement>(null)
  const query = useDebounced(search)
  useEffect(() => {
    let active = true
    let busy = false
    let cursor = 0
    let stream: string | undefined
    let timer: number | undefined
    let controller: AbortController | undefined
    setLogs([])
    setReset(false)
    setLoading(true)

    function schedule() {
      window.clearTimeout(timer)
      if (active && !document.hidden) timer = window.setTimeout(refresh, 3000)
    }

    async function refresh() {
      if (!active || busy || document.hidden) return
      window.clearTimeout(timer)
      busy = true
      controller = new AbortController()
      try {
        const data = await api.getLogs({ after_seq: cursor, level, q: query, stream_id: stream }, { signal: controller.signal })
        if (!active) return
        const restarted = Boolean(data.reset || (stream && data.stream_id && stream !== data.stream_id))
        cursor = restarted ? data.latest_seq : Math.max(cursor, data.latest_seq)
        stream = data.stream_id || stream
        if (restarted) setReset(true)
        if (restarted || data.items.length) setLogs(previous => (restarted ? data.items : [...previous, ...data.items]).slice(-1000))
        setError('')
      } catch (error) { if (active) setError(messageOf(error)) }
      finally {
        busy = false
        if (active) setLoading(false)
        schedule()
      }
    }
    function visibility() {
      if (document.hidden) window.clearTimeout(timer)
      else void refresh()
    }
    document.addEventListener('visibilitychange', visibility)
    void refresh()
    return () => {
      active = false
      controller?.abort()
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', visibility)
    }
  }, [level, query, revision])

  useEffect(() => {
    if (follow && list.current) list.current.scrollTop = list.current.scrollHeight
  }, [follow, logs])

  const plainText = () => logs.map(log => formatDateTime(log.ts) + ' [' + log.level + '] ' + log.logger + ' ' + log.message).join('\n')
  function download() {
    const blob = new Blob([plainText()], { type: 'text/plain;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = 'cdt-switcher-' + new Date().toISOString().slice(0, 10) + '.log'
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  return <Section>
    <div className="table-tools">
      <SearchInput label="搜索日志" value={search} onChange={setSearch} />
      <div className="toolbar">
        <span className="log-live-indicator"><i aria-hidden="true" />每 3s 同步</span>
        <ChoiceMenu label="日志级别" value={level} onChange={setLevel}
          choices={['ALL', 'INFO', 'WARNING', 'ERROR'].map(item => ({ value: item, label: item === 'ALL' ? '全部级别' : item }))} />
        <label className="inline-check"><input type="checkbox" checked={follow} onChange={event => setFollow(event.target.checked)} />自动滚动</label>
        <Button size="icon" variant="outline" className="action-secondary" aria-label="刷新日志" title="刷新日志" onClick={() => setRevision(value => value + 1)}><RefreshCw size={14} /></Button>
        <Button size="icon" variant="outline" className="action-secondary" aria-label="复制日志" title="复制日志" disabled={!logs.length} onClick={() => copy(plainText())}><Clipboard size={14} /></Button>
        <Button size="icon" variant="outline" className="action-secondary" aria-label="下载日志" title="下载日志" disabled={!logs.length} onClick={download}><ArrowDownToLine size={14} /></Button>
      </div>
    </div>
    {reset && <Notice tone="amber">检测到服务重启，日志游标已重置。</Notice>}
    {error && <Notice tone="rose">{error}</Notice>}
    {loading ? <Pending /> : !logs.length ? <LogEmpty /> :
      <div className="log-list" ref={list} role="region" aria-label="日志内容" tabIndex={0}>
        {logs.map(log => {
          const shortLevel = log.level === 'WARNING' ? 'WARN' : log.level === 'ERROR' ? 'ERR' : log.level
          return <div key={log.seq} className="log-row">
            <EventTime iso={log.ts} seconds /><span className="log-level-token" data-tone={log.level === 'ERROR' ? 'rose' : log.level === 'WARNING' ? 'amber' : 'slate'}>{shortLevel}</span>
            <span className="logger-name">{log.logger}</span><span>{log.message}</span>
          </div>
        })}
      </div>}
  </Section>
}

export function TelegramView() {
  const [filter, setFilter] = useState('')
  const result = useRequest('telegram-' + filter, signal => api.getTelegramOutbox({ status: filter, limit: 100 }, { signal }))
  const names: Record<string, string> = { pending: '待发送', sent: '已发送', dead: '发送失败' }
  return <><PageHeader title="Telegram 发件箱" controls={<div className="toolbar">
    <ChoiceMenu label="发送状态" value={filter} onChange={setFilter}
      choices={[{ value: '', label: '全部状态' }, ...Object.entries(names).map(([value, label]) => ({ value, label }))]} />
    <Button size="icon" variant="outline" className="action-secondary" aria-label="刷新发件箱" onClick={result.reload} disabled={result.busy}><RefreshCw size={14} /></Button>
  </div>} /><Section>
    {result.error ? <Empty text={result.error} retry={result.reload} /> : result.data ? <>
      <div className="queue-counts">{Object.entries(result.data.counts).map(([id, count]) => <div key={id}><span>{names[id] || id}</span><strong>{count}</strong></div>)}</div>
      <Table><TableHeader><TableRow><TableHead>状态</TableHead><TableHead>收件人</TableHead><TableHead>消息</TableHead><TableHead>尝试</TableHead><TableHead>更新时间</TableHead></TableRow></TableHeader>
        <TableBody>{result.data.items.map(item => <TableRow key={item.id}><TableCell><StatusBadge tone={item.status === 'dead' ? 'rose' : item.status === 'sent' ? 'emerald' : 'amber'}>{names[item.status] || item.status}</StatusBadge></TableCell>
          <TableCell>{item.recipient}</TableCell><TableCell className="event-message">{item.preview}{item.last_error && <div className="text-warn">{item.last_error}</div>}</TableCell>
          <TableCell>{item.attempts}</TableCell><TableCell><EventTime iso={item.updated_at} /></TableCell></TableRow>)}</TableBody>
      </Table>
      {!result.data.items.length && <Empty text={result.data.enabled ? '没有符合条件的消息' : 'Telegram 未启用'} />}
    </> : <Pending />}
  </Section></>
}

export function ActivityView() {
  const [tab, setTab] = useState<(typeof activityTabs)[number][0]>('events')
  return <>
    <PageHeader title="活动" />
    <div className="activity-stack">
      <Segmented value={tab} label="活动分类" options={activityTabs} onChange={setTab} variant="underlined" />
      {tab === 'events' ? <Events /> : <Logs />}
    </div>
  </>
}

import {
  CheckCircle2, ClipboardList, Files, ListChecks, LogOut, Plus, RefreshCw, Search,
  Server, ShieldCheck, WifiOff,
} from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'

import mark from '../../design/taskmind-mark.svg'
import Composer from './Composer'
import JobDetail, { type Action } from './JobDetail'
import {
  dateLabel, emptyDraft, statusText, type Account, type Bridge, type Draft, type Grant, type Job,
} from './types'

interface Props {
  account: Account
  bridge: Bridge
  endSession: (expired: boolean) => void
  draft: Draft
  setDraft: (draft: Draft) => void
}

const filters = [
  { key: 'all', icon: ClipboardList, text: '全部任务' },
  { key: 'pending', icon: ListChecks, text: '待审批' },
  { key: 'completed', icon: Files, text: '交付物' },
] as const

type Filter = typeof filters[number]['key']
type Connection = 'loading' | 'online' | 'offline'

function usePrivateSpace({ bridge, endSession, setDraft }: Props) {
  const [connection, setConnection] = useState<Connection>('loading')
  const [jobs, setJobs] = useState<Job[]>([])
  const [grants, setGrants] = useState<Grant[]>([])
  const [writer, setWriter] = useState<string>()
  const [selected, setSelected] = useState<string>()
  const [detail, setDetail] = useState<Job>()
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const ending = useRef(endSession)
  ending.current = endSession
  const revision = useRef(0)
  const writing = useRef(false)
  const reading = useRef(false)
  const choice = useRef<string>()
  const decisions = useRef(new Map<string, string>())

  const expired = useCallback((error: unknown) => {
    if (!/登录已失效|会话已过期/.test(String(error))) return false
    ++revision.current
    ending.current(true)
    return true
  }, [])

  const refresh = useCallback(async () => {
    if (writing.current) return
    const turn = ++revision.current
    const id = choice.current
    reading.current = true
    setRefreshing(true)
    try {
      const [list, agents, devices, current] = await Promise.all([
        bridge.rpc('job.list', {}) as Promise<{ jobs: Job[] }>,
        bridge.rpc('agent.list', {}) as Promise<{ agents: { id: string; version: string }[] }>,
        bridge.rpc('device.list', {}) as Promise<{ grants: Grant[] }>,
        id ? bridge.rpc('job.get', { job_id: id }) as Promise<{ job: Job }> : undefined,
      ])
      if (turn !== revision.current) return
      setWriter(agents.agents.find(a => a.id === 'writer')?.version)
      setGrants(devices.grants.filter(g => g.state === 'available'))
      setJobs(list.jobs)
      setDetail(current?.job)
      setConnection('online')
    } catch (error) {
      if (turn === revision.current && !expired(error)) setConnection('offline')
    } finally {
      if (turn === revision.current) {
        reading.current = false
        setRefreshing(false)
      }
    }
  }, [bridge, expired])

  useEffect(() => {
    void refresh()
    const poll = window.setInterval(() => {
      if (!reading.current && !document.hidden) void refresh()
    }, 8000)
    window.addEventListener('focus', refresh)
    return () => {
      ++revision.current
      window.clearInterval(poll)
      window.removeEventListener('focus', refresh)
    }
  }, [refresh])

  function open(id?: string) {
    if (writing.current) return
    setSelected(id)
    choice.current = id
    setDetail(undefined)
    setMessage('')
    void refresh()
  }

  async function write(method: string, params: Record<string, unknown>) {
    if (writing.current || connection !== 'online') return
    const turn = ++revision.current
    writing.current = true
    setRefreshing(false)
    setBusy(true)
    setMessage('')
    try {
      if (method === 'download') {
        const saved = await bridge.download(String(params.id))
        if (turn === revision.current && saved) setMessage('交付物已保存。')
        return
      }
      const { job } = await bridge.rpc(method, params) as { job: Job }
      if (turn !== revision.current) return
      if (method === 'job.submit') setDraft(emptyDraft)
      choice.current = job.id
      setSelected(job.id)
      setDetail(job)
      setJobs(previous => [job, ...previous.filter(item => item.id !== job.id)])
    } catch (error) {
      if (turn !== revision.current || expired(error)) return
      const refused = String(error).includes('服务器拒绝了操作')
      if (method === 'download' && String(error).includes('保存失败')) {
        setMessage('保存失败，请选择可写目录中的新文件名。')
        return
      }
      if (!refused) setConnection('offline')
      setMessage(refused ? '服务器拒绝了操作，请刷新并核对任务状态。'
        : '操作结果未确认。请重新连接并核对记录，系统不会自动重试。')
    } finally {
      if (turn === revision.current) {
        writing.current = false
        reading.current = false
        setBusy(false)
        void refresh()
      }
    }
  }

  function act(action: Action) {
    if (!detail) return
    const job_id = detail.id
    if (action === 'download' && detail.artifact_id) {
      return write('download', { id: detail.artifact_id })
    }
    if (action === 'cancel') return write('job.cancel', { job_id })
    const key = job_id + ':' + action
    if (!decisions.current.has(key)) decisions.current.set(key, crypto.randomUUID())
    return write('job.decide', { job_id, request_key: decisions.current.get(key), decision: action })
  }

  return { expired, connection, jobs, selected, detail, grants, writer, busy, refreshing, message, open, refresh, write, act }
}

export default function Workspace(props: Props) {
  const { account, draft, setDraft, endSession } = props
  const space = usePrivateSpace(props)
  const [filter, setFilter] = useState<Filter>('all')
  const [query, setQuery] = useState('')
  const online = space.connection === 'online'
  const offline = space.connection === 'offline'
  const visible = space.jobs.filter(job =>
    (filter === 'all' || job.status === filter) &&
    job.title.toLowerCase().includes(query.trim().toLowerCase()))

  return (
    <div className="server-ui server-workspace">
      <aside>
        <div className="server-brand">
          <img src={mark} width="26" alt="" />TaskMind <small>服务器</small>
        </div>
        <button className="server-primary" disabled={space.busy} onClick={() => {
          setFilter('all')
          setQuery('')
          space.open()
        }}><Plus size={16} />新建任务{draft.title || draft.description || draft.file ? ' · 草稿' : ''}</button>
        <nav aria-label="任务筛选">
          {filters.map(({ key, text, icon: Icon }) => (
            <button key={key} aria-pressed={filter === key} onClick={() => setFilter(key)}>
              <Icon size={16} />{text}
              <span>{space.jobs.filter(job => key === 'all' || job.status === key).length}</span>
            </button>
          ))}
        </nav>
        <label className="server-search">
          <Search size={15} /><input type="search" value={query} aria-label="搜索任务"
            placeholder="搜索最近 100 条任务" onChange={e => setQuery(e.target.value)} />
        </label>
        <section aria-label="任务列表">
          {visible.map(job =>
            <button key={job.id} disabled={space.busy} aria-pressed={job.id === space.selected}
              onClick={() => space.open(job.id)}>
              <span>{job.title}</span>
              <small>{statusText[job.status]}<time>{dateLabel(job.created_at)}</time></small>
            </button>)}
          {!visible.length && <p>{space.connection === 'loading' ? '正在读取…'
            : offline ? '暂时无法读取任务' : query ? '未找到匹配任务'
            : filter === 'completed' ? '暂无交付物' : filter === 'pending' ? '暂无待审批任务' : '暂无任务'}</p>}
        </section>
        <div className="server-user">
          <span>{account.username.slice(0, 1).toUpperCase()}</span>
          <div><strong>{account.username}</strong><small>私有工作区</small></div>
          <button aria-label="退出登录" title="退出登录并清除本窗口草稿" onClick={() => endSession(false)}>
            <LogOut size={16} />
          </button>
        </div>
      </aside>
      <main>
        <header>
          <Server size={15} /><span title={account.origin}>{account.origin}</span>
          {online && <small><CheckCircle2 size={14} />已连接</small>}
          <button aria-label="刷新任务" title="刷新任务" disabled={space.busy || space.refreshing}
            onClick={() => space.refresh()}><RefreshCw size={15} /></button>
        </header>
        {offline && <div className="server-banner" role="alert">
          <WifiOff size={16} />连接中断，当前记录可能不是最新。未提交的内容保留在本窗口。
          <button disabled={space.refreshing} onClick={() => space.refresh()}>重新连接</button>
        </div>}
        {space.message && <div className="server-banner" role="status">{space.message}</div>}
        <div className="server-sheet" key={space.selected ?? 'compose'}>
          {space.selected
            ? space.detail
              ? <JobDetail job={space.detail} enabled={online && !space.busy} act={space.act}
                  bridge={props.bridge} account={account} expired={space.expired} />
              : <p>{offline ? '重新连接后可查看详情。' : '正在读取任务…'}</p>
            : <Composer draft={draft} change={setDraft} busy={space.busy} connected={online}
                grants={space.grants} writer={space.writer} bridge={props.bridge} expired={space.expired}
                submit={params => space.write('job.submit', params)} />}
          <div className="server-privacy"><ShieldCheck size={14} />仅显示当前账号的任务和交付物</div>
        </div>
      </main>
    </div>
  )
}

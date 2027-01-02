import {
  CheckCircle2, ClipboardList, Files, ListChecks, Laptop, LogOut, Plus, RefreshCw, Search,
  Server, ShieldCheck, Users, WifiOff,
} from 'lucide-react'
import { useState } from 'react'

import mark from '../../design/taskmind-mark.svg'
import Composer from './Composer'
import JobDetail from './JobDetail'
import { DevicePanel, WorkerPanel } from './Operations'
import TeamPanel from './TeamPanel'
import { dateLabel, grantsFor, roles, statusText, type Panel, type Team } from './types'
import { useWorkspace, type Props } from './useWorkspace'

const filters = [
  { key: 'all', icon: ClipboardList, text: '全部任务' },
  { key: 'pending', icon: ListChecks, text: '待审批' },
  { key: 'completed', icon: Files, text: '交付物' },
] as const

type Filter = typeof filters[number]['key']

export default function Workspace(props: Props) {
  const { account, draft, setDraft, endSession, switchSpace } = props
  const space = useWorkspace(props)
  const { team, teams, bridge, busy, write, snapshot, expired } = space
  const directory = teams ?? (team ? [team] : [])
  const [panel, setPanel] = useState<Panel>('tasks')
  const [target, setTarget] = useState<{ team?: Team }>()
  const canRun = !team || team.role === 'runner' || team.role === 'owner'
  const hasDraft = !!(draft.title || draft.description || draft.file || draft.schedule || draft.grantId)

  function choose(next?: Team) {
    if (busy || next?.workspace_id === team?.workspace_id) return
    if (hasDraft) setTarget({ team: next })
    else switchSpace(next)
  }

  const [filter, setFilter] = useState<Filter>('all')
  const [query, setQuery] = useState('')
  const online = space.connection === 'online'
  const offline = space.connection === 'offline'
  const visible = space.jobs.filter(job =>
    (filter === 'all' || job.status === filter) &&
    job.title.toLowerCase().includes(query.trim().toLowerCase()))

  const controls = { bridge, expired, write, snapshot, enabled: online && !busy }
  function content() {
    if (panel === 'devices' && !team) return <DevicePanel {...controls} grants={space.grants} />
    if (panel === 'teams' && teams) return <TeamPanel {...controls} key={team?.role} team={team}
      teams={teams} account={account} choose={choose} />
    if (panel === 'cluster' && !team && account.is_admin) return <WorkerPanel {...controls} />
    if (space.selected) return space.detail
      ? <JobDetail {...controls} job={space.detail} act={space.act} team={team}
          grants={grantsFor(space.grants, 'save')} account={account} />
      : <p>{offline ? '重新连接后可查看详情。' : '正在读取任务…'}</p>
    if (!canRun && team) return <article>
      <h1>{team.name}</h1>
      <p>当前角色为{roles[team.role]}。请从左侧选择任务查看详情。</p>
    </article>
    return <Composer draft={draft} change={setDraft} busy={busy} connected={online}
      grants={grantsFor(space.grants, 'read')} writer={space.writer} bridge={bridge}
      teamName={team?.name} expired={expired} submit={params => write('job.submit', params)} />
  }

  return (
    <div className="server-ui server-workspace">
      <aside>
        <div className="server-brand">
          <img src={mark} width="26" alt="" />TaskMind <small>服务器</small>
        </div>
        {!!directory.length && <select aria-label="切换工作区" className="server-switch"
          disabled={busy} value={team?.workspace_id ?? ''} onChange={event => {
            const id = event.target.value
            choose(directory.find(t => t.workspace_id === id))
          }}>
          <option value="">私有工作区</option>
          {directory.map(t => <option key={t.workspace_id} value={t.workspace_id}>
            {t.organization} · {t.name} · {t.workspace_id.slice(0, 8)}
          </option>)}
        </select>}
        {canRun && <button className="server-primary" disabled={busy} onClick={() => {
          setPanel('tasks')
          setFilter('all')
          setQuery('')
          space.open()
        }}><Plus size={16} />新建任务{hasDraft ? ' · 草稿' : ''}</button>}
        <nav aria-label="任务筛选">
          {filters.map(({ key, text, icon: Icon }) => (
            <button key={key} disabled={busy} aria-pressed={filter === key} onClick={() => { setPanel('tasks'); setFilter(key) }}>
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
            <button key={job.id} disabled={space.busy} aria-pressed={panel === 'tasks' && job.id === space.selected}
              onClick={() => { setPanel('tasks'); space.open(job.id) }}>
              <span>{job.title}</span>
              <small>{statusText[job.status]}<time>{dateLabel(job.created_at)}</time></small>
            </button>)}
          {!visible.length && <p>{space.connection === 'loading' ? '正在读取…'
            : offline ? '暂时无法读取任务' : query ? '未找到匹配任务'
            : filter === 'completed' ? '暂无交付物' : filter === 'pending' ? '暂无待审批任务' : '暂无任务'}</p>}
        </section>
        <div className="server-user">
          <span>{account.username.slice(0, 1).toUpperCase()}</span>
          <div><strong>{account.username}</strong><small>{team ? roles[team.role] : '私有工作区'}</small></div>
          <button aria-label="退出登录" title="退出登录并清除本窗口草稿" onClick={() => endSession(false)}>
            <LogOut size={16} />
          </button>
        </div>
      </aside>
      <main>
        <header>
          <Server size={15} /><span title={account.origin}>{account.origin}</span>
          {!team && <button disabled={busy} aria-pressed={panel === 'devices'}
            onClick={() => setPanel(panel === 'devices' ? 'tasks' : 'devices')}><Laptop size={15} />设备授权</button>}
          {teams && <button disabled={busy} aria-pressed={panel === 'teams'}
            onClick={() => setPanel(panel === 'teams' ? 'tasks' : 'teams')}><Users size={15} />团队管理</button>}
          {!team && account.is_admin && teams && <button disabled={busy} aria-pressed={panel === 'cluster'}
            onClick={() => setPanel(panel === 'cluster' ? 'tasks' : 'cluster')}><Server size={15} />执行节点</button>}
          {online && <small><CheckCircle2 size={14} />已连接</small>}
          <button aria-label="刷新任务" title="刷新任务" disabled={space.busy || space.refreshing}
            onClick={() => space.refresh()}><RefreshCw size={15} /></button>
        </header>
        {target && <div className="server-banner" role="alert">
          切换到{target.team ? '「' + target.team.organization + ' · ' + target.team.name + ' · ' + target.team.workspace_id.slice(0, 8) + '」' : '私有工作区'}会丢弃本窗口的草稿。
          <button disabled={busy} onClick={() => setTarget(undefined)}>取消</button>
          <button disabled={busy} onClick={() => switchSpace(target.team)}>丢弃草稿并切换</button>
        </div>}
        {offline && <div className="server-banner" role="alert">
          <WifiOff size={16} />连接中断，当前记录可能不是最新。未提交的内容保留在本窗口。
          <button disabled={space.refreshing} onClick={() => space.refresh()}>重新连接</button>
        </div>}
        {space.message && <div className="server-banner" role="status">{space.message}</div>}
        <div className="server-sheet" key={panel === 'tasks' ? space.selected ?? 'compose' : panel}>
          {content()}
          {(team || panel === 'tasks') && <div className="server-privacy"><ShieldCheck size={14} />{team
            ? team.name + ' · 今日已提交 ' + team.used + ' / ' + team.quota
            : '仅显示当前账号的任务和交付物'}</div>}
        </div>
      </main>
    </div>
  )
}

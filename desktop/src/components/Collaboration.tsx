import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { Check, ChevronRight, Circle, LoaderCircle, UsersRound } from 'lucide-react'

import {
  cancelAgent, configureAgents, getAgents, type AgentJob,
} from '../api/subagents'
import './Collaboration.css'

const statuses = { queued: '等待中', running: '执行中', completed: '已完成', cancelled: '已取消', failed: '失败' }
const roles = {
  write: { draft: '起草', review: '独立审阅' },
  compare: { draft: '独立核对 A', review: '独立核对 B' },
}
const pending = (job: AgentJob) => job.status === 'running' || job.status === 'queued'
const message = (err: unknown) => err instanceof Error ? err.message : '操作失败，请刷新后重试。'

function useAgents(id?: string, runId?: string, running = false) {
  return useQuery({
    queryKey: ['subagent', id ?? null, runId ?? null, running],
    queryFn: () => getAgents(id, runId),
    retry: false, gcTime: 0, refetchOnMount: 'always',
    refetchInterval: q => id && !q.state.error && (running || q.state.data?.jobs.some(pending)) ? 1000 : false,
  })
}

type Choice = 'off' | 'auto' | 'full'

export function CollaborationSettings() {
  const client = useQueryClient()
  const { data, error, refetch } = useAgents()
  const [draft, setDraft] = useState<Choice>()
  const [busy, setBusy] = useState(false)
  const [problem, setProblem] = useState('')
  if (error) return <p role="alert">请在已连接的桌面主窗口打开设置。 <button className="btn" onClick={() => void refetch()}>重试</button></p>
  if (!data) return <p role="status">正在读取设置…</p>
  const current = !data.enabled ? 'off' : data.full ? 'full' : 'auto'
  const mode = draft ?? current
  async function save() {
    if (busy || mode === current) return
    setBusy(true)
    setProblem('')
    try {
      await configureAgents(mode !== 'off', mode === 'full')
      await client.invalidateQueries({ queryKey: ['subagent'] })
      setDraft(undefined)
    } catch (err) { setProblem(message(err)) }
    finally { setBusy(false) }
  }
  return <section className="team-settings">
    <label htmlFor="team-policy">任务分工</label>
    <select id="team-policy" value={mode} disabled={busy} aria-describedby="team-description"
      onChange={e => { setDraft(e.target.value as Choice); setProblem('') }}>
      <option value="auto">按需协作（默认）</option>
      <option value="off">由主助手独立处理</option>
      <option value="full">允许助手自主委派</option>
    </select>
    {mode !== current && <button className="btn btn-sm" disabled={busy} onClick={() => void save()}>
      {mode === 'off' ? '关闭并取消未完成的子任务' : '保存'}
    </button>}
    <p id="team-description">{mode === 'auto'
      ? '在对话里提出分工写作、交叉核对等要求时，两位助手各自处理材料，主助手汇总。通常共调用模型 3 次。'
      : mode === 'off' ? '关闭后，当前工作区未完成的子任务将被取消。已经完成的结果仍保留。'
        : '主助手可自行把材料交给其他助手，也可以安排后台任务。每次委派都可能产生额外模型费用。'}</p>
    {problem && <p role="alert">{problem}</p>}
  </section>
}

/** Subtasks belong to the original run. Do not fetch another conversation's material. */
export function CollaborationProgress({ id, runId, running }: { id: string; runId: string; running: boolean }) {
  const { data, error, refetch } = useAgents(id, runId, running)
  const [stopping, setStopping] = useState('')
  const [expanded, setExpanded] = useState(false)
  const [problem, setProblem] = useState('')
  const jobs = data?.jobs.filter(job => job.parent_run_id === runId) ?? []
  if (!jobs.length) return null
  const done = jobs.filter(job => job.status === 'completed').length
  const working = jobs.some(pending)
  const label = working ? '正在协作' : done < jobs.length ? '协作未全部完成'
    : running && jobs.every(job => job.role) ? '正在汇总' : '协作完成'
  async function stop(job: AgentJob) {
    setStopping(job.job_id)
    setProblem('')
    try {
      await cancelAgent(id, job.job_id)
      await refetch()
    } catch (cause) { setProblem(message(cause)) }
    finally { setStopping('') }
  }
  return <section aria-label="协作进度" className="team-progress">
    {working || running ? <div role="status" className="team-status">
      <UsersRound size={15} aria-hidden />{label} · {done}/{jobs.length}
    </div> : <button type="button" className="team-status" aria-expanded={expanded}
      onClick={() => setExpanded(value => !value)}>
      <UsersRound size={15} aria-hidden />{label} · {done}/{jobs.length}
      <ChevronRight className="team-chevron" size={13} aria-hidden />
    </button>}
    {(working || running || expanded) && jobs.slice().sort((a, b) => (a.role ?? '').localeCompare(b.role ?? '')).map(job =>
      <div key={job.job_id} className="team-line">
        <details className="team-row">
          <summary>
            <ChevronRight className="team-chevron" size={14} aria-hidden />
            <span className="team-title">{job.role ? roles[job.mode ?? 'write'][job.role] : job.task}</span>
            <span className="team-state">{job.status === 'completed' ? <Check size={13} aria-hidden /> : job.status === 'running'
              ? <LoaderCircle size={13} aria-hidden /> : <Circle size={8} aria-hidden />}{statuses[job.status]}</span>
          </summary>
          {job.output ? <pre>{job.output}</pre> :
            <p>{job.error || (pending(job) ? '正在等待结果。' : '没有生成可用正文。')}</p>}
          {pending(job) && <button type="button" className="btn btn-sm" disabled={!!stopping}
            onClick={() => void stop(job)}>{stopping === job.job_id ? '取消中…' : '取消子任务'}</button>}
        </details>
      </div>)}
    {(problem || error) && <p role="alert">{problem || '无法更新协作进度。'}
      <button className="btn btn-sm" onClick={() => { setProblem(''); void refetch() }}>刷新</button></p>}
  </section>
}

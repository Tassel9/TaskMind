import { Check, ChevronDown, Download, FileText, History, Laptop, X } from 'lucide-react'
import { useEffect, useState } from 'react'

import { dateLabel, statusText, type Account, type Bridge, type Job } from './types'

export type Action = 'approve' | 'deny' | 'cancel' | 'download'

interface HistoryProps {
  account: Account
  job: Job
  bridge: Bridge
  expired: (error: unknown) => boolean
}

interface Audit {
  job_id: string
  user_id: string
  workspace_id: string
  version: string
  input_digest: string | null
  draft_digest: string | null
  tokens: number | null
  decided_by: string | null
  artifact_id: string | null
  events: { seq: number; created_at: number; status: Job['status']; actor: string }[]
}

function ExecutionHistory({ account, job, bridge, expired }: HistoryProps) {
  const [open, setOpen] = useState(false)
  const [audit, setAudit] = useState<Audit>()
  const [failed, setFailed] = useState(false)
  // Refresh alongside the job while expanded. An unrelated or late reply
  // never gets displayed in a different user's task.
  useEffect(() => {
    if (!open) return
    let active = true
    bridge.rpc('job.audit', { job_id: job.id }).then(value => {
      if (!active) return
      const record = value as Audit
      if (record?.job_id !== job.id || record.user_id !== account.user_id ||
          record.workspace_id !== account.workspace_id || !Array.isArray(record.events)) {
        setFailed(true)
        return
      }
      setFailed(false)
      setAudit(record)
    }, error => {
      if (active && !expired(error)) setFailed(true)
    })
    return () => { active = false }
  }, [account, job, bridge, expired, open])

  return (
    <section className="server-audit">
      <button aria-expanded={open} onClick={() => setOpen(!open)}>
        <History size={15} />执行记录<ChevronDown size={15} />
      </button>
      {open && (failed
        ? <p role="alert">执行记录暂时不可用，请刷新任务后再试。</p>
        : !audit ? <p>正在读取执行记录…</p> : <>
          <ol>
            {audit.events.map(event => <li key={event.seq}>
              <time>{new Date(event.created_at * 1000).toLocaleString('zh-CN', { hour12: false })}</time>
              <strong>{statusText[event.status] ?? event.status}</strong>
              <span>{event.actor === 'server' ? '服务器' : event.actor === account.user_id ? account.username : event.actor}</span>
            </li>)}
          </ol>
          <dl>
            <div><dt>Agent 版本</dt><dd>{audit.version}</dd></div>
            {audit.input_digest && <div><dt>输入摘要</dt><dd><code>{audit.input_digest}</code></dd></div>}
            {audit.draft_digest && <div><dt>草稿摘要</dt><dd><code>{audit.draft_digest}</code></dd></div>}
            {audit.tokens !== null && <div><dt>Token 用量</dt><dd>{audit.tokens}</dd></div>}
            {audit.decided_by && <div><dt>审批人</dt><dd>
              {audit.decided_by === account.user_id ? account.username : audit.decided_by}
            </dd></div>}
            {audit.artifact_id && <div><dt>交付编号</dt><dd><code>{audit.artifact_id}</code></dd></div>}
          </dl>
        </>)}
    </section>
  )
}

interface Props extends HistoryProps {
  enabled: boolean
  act: (action: Action) => void
}

export default function JobDetail({ job, enabled, act, ...history }: Props) {
  const pending = job.status === 'pending'
  return (
    <article className="server-detail">
      <div className="server-eyebrow">
        <strong>{statusText[job.status]}</strong>
        <span>{dateLabel(job.created_at)} 提交</span>
      </div>
      <h1>{job.title}</h1>
      {job.description && <p className="server-brief">{job.description}</p>}
      <dl>
        <div><dt>执行时间</dt><dd>{dateLabel(job.run_at)}</dd></div>
        <div><dt>Agent 版本</dt><dd>{job.version}</dd></div>
        {job.filename && <div><dt>上传附件</dt><dd><FileText size={14} /> {job.filename}</dd></div>}
        {job.grant_id && <div><dt>文件来源</dt><dd><Laptop size={14} /> 已授权设备</dd></div>}
      </dl>
      {job.status === 'waiting_device' && <p>任务正在等待指定设备返回文件。</p>}
      {job.status === 'review' && <p>执行结果需要核实，请联系服务器管理员。</p>}
      {job.error && <p role="alert">{job.error}</p>}
      <ExecutionHistory job={job} {...history} />
      {job.draft && <section>
        <h2>{job.status === 'completed' ? '交付内容' : '任务草稿'}</h2>
        <pre>{job.draft}</pre>
      </section>}
      {pending && <p>{job.draft
        ? '批准后，服务器会把以上内容发布为可下载的交付物。'
        : '草稿尚未读取，请刷新任务后再审批。'}
        {job.expires_at && ' 审批截止时间为 ' + dateLabel(job.expires_at) + '。'}
      </p>}
      <footer>
        {(job.status === 'queued' || job.status === 'reserving' || job.status === 'waiting_device') &&
          <button disabled={!enabled} onClick={() => act('cancel')}>取消任务</button>}
        {pending && <>
          <button disabled={!enabled} onClick={() => act('deny')}><X size={15} />拒绝</button>
          <button className="server-primary" disabled={!enabled || !job.draft}
            onClick={() => act('approve')}><Check size={15} />批准并发布</button>
        </>}
        {job.status === 'completed' && job.artifact_id &&
          <button className="server-primary" disabled={!enabled} onClick={() => act('download')}>
            <Download size={15} />下载交付物
          </button>}
      </footer>
    </article>
  )
}

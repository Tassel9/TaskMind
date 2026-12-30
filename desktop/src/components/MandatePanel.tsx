import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'

import { listConnections, type Grant, type ProviderId } from '../api/connections'
import {
  createMandate, listMandates, mandateKey, updateMandate,
  type Mandate, type Review, type Schedule,
} from '../api/mandates'
import { toast } from '../stores/toasts'
import { Button } from './ui'
import './FollowUp.css'

const local = { networkMode: 'always', retry: false, gcTime: 0 } as const
const format = (v: string | number): string => new Date(v).toLocaleString('zh-CN', { hour12: false })
const endLabels: Record<string, string> = {
  satisfied: '已核实，静默结束', stopped: '已停止', handled: '你已确认处理',
  missed: '已错过补查窗口', dispatched: '已交给桌面', revoked: '授权已撤销或连接已失效',
  expired: '授权已过期', rescheduled: '已改约',
}
const stateLabels = { scheduled: '等待到期', checking: '正在核对', pending: '等待桌面领取', finished: '已结束' }

function localTime(ms: number): string {
  if (!Number.isFinite(ms)) return ''
  return new Date(ms - new Date(ms).getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

function ScheduleEditor({ grant, provider, original, close }: {
  grant: Grant
  provider: ProviderId
  original?: Mandate
  close: () => void
}): React.JSX.Element {
  const cache = useQueryClient()
  const previous = original?.timing
  const first = Date.now() + 60 * 60000
  const [relative, setRelative] = useState(!!previous)
  const [due, setDue] = useState(localTime(original ? Date.parse(original.due_at) : first))
  const [meeting, setMeeting] = useState(localTime(previous ? Date.parse(previous.review_at) : first + 120 * 60000))
  const [cutoff, setCutoff] = useState(previous?.request_cutoff ? localTime(Date.parse(previous.request_cutoff)) : '')
  const [review, setReview] = useState(previous?.review_minutes ?? 60)
  const [draft, setDraft] = useState(previous?.draft_minutes ?? 30)
  const [processing, setProcessing] = useState(previous?.request_minutes ?? 10)
  const [lead, setLead] = useState(previous?.notice_minutes ?? 15)
  const [windowMinutes, setWindowMinutes] = useState(60)
  const source = Date.parse(meeting) - (review + draft) * 60000
  const decision = cutoff ? Math.min(source, Date.parse(cutoff) - processing * 60000) : source
  const when = relative ? decision - lead * 60000 : Date.parse(due)
  const until = Math.min(Date.parse(grant.expires_at), when + windowMinutes * 60000,
    relative ? decision : Infinity)
  const keyTime = relative ? meeting : due
  const valid = when > Date.now() && until > when && localTime(Date.parse(keyTime)) === keyTime
    && (!relative || !cutoff || localTime(Date.parse(cutoff)) === cutoff)
  const save = useMutation({
    ...local,
    mutationFn: (schedule: Schedule) => original
      ? updateMandate(original, 'reschedule', schedule) : createMandate(grant.id, schedule),
    onSuccess: () => { toast.success(original ? '跟进时间已更新。' : '已设置一次条件提醒。'); close() },
    onSettled: () => cache.invalidateQueries({ queryKey: mandateKey }),
  })
  const field = (label: string, value: number, set: (n: number) => void, min = 0) => (
    <label>{label}（分钟）
      <input required type="number" min={min} max={43200} value={value}
        onChange={e => set(Number(e.target.value))} />
    </label>
  )
  return (
    <form className="follow-form" onSubmit={e => {
      e.preventDefault()
      if (!valid || save.isPending) return
      const schedule: Schedule = {
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        until: new Date(until).toISOString(),
      }
      if (relative) {
        const details: Review = {
          role: 'owner', review_at: new Date(meeting).toISOString(),
          review_minutes: review, draft_minutes: draft, notice_minutes: lead,
          request_cutoff: cutoff ? new Date(cutoff).toISOString() : null,
          request_minutes: cutoff ? processing : 0,
        }
        schedule.review = details
      } else schedule.due_at = new Date(when).toISOString()
      save.mutate(schedule)
    }}>
      <strong>{provider === 'gmail' ? '到时还没查到对应回复' : '到时还没查到非空文件'}，提醒我一次</strong>
      <p>已核实就静默结束。无法核实时单独提示。仅在本机核对，提醒需要桌面端在线。</p>
      {provider === 'workspace' && (
        <label className="follow-check"><input type="checkbox" checked={relative}
          onChange={e => setRelative(e.target.checked)} />我负责交付，按评审时间倒推</label>
      )}
      <div className="follow-fields">
        {relative ? <>
          <label>评审开始<input required type="datetime-local" value={meeting} onChange={e => setMeeting(e.target.value)} /></label>
          {field('审核', review, setReview)}
          {field('成稿', draft, setDraft)}
          <label>加急申请截止（可选）<input type="datetime-local" value={cutoff} onChange={e => setCutoff(e.target.value)} /></label>
          {cutoff && field('加急办理', processing, setProcessing)}
          {field('决策前提前提醒', lead, setLead, 1)}
        </> : <label>核对时间<input type="datetime-local" required value={due} onChange={e => setDue(e.target.value)} /></label>}
        {field('最长补查时间', windowMinutes, setWindowMinutes, 1)}
      </div>
      {relative && Number.isFinite(decision) &&
        <p>材料最晚 {format(source)} 就绪，最晚决策时间为 {format(decision)}。</p>}
      {valid ? <p>按本机时间 {format(when)} 核对，最迟补查到 {format(until)}。</p>
        : <p role="alert">请指定授权期内的未来时间，并留出补查时间。</p>}
      {save.isError && <p role="alert">{save.error.message}</p>}
      <div className="follow-actions">
        <Button variant="primary" type="submit" disabled={!valid || save.isPending}>
          {original ? '确认改约' : '确认跟进'}
        </Button>
        <Button type="button" disabled={save.isPending} onClick={close}>取消</Button>
      </div>
    </form>
  )
}

function Row({ row, grant, usable }: {
  row: Mandate; grant?: Grant; usable: boolean
}): React.JSX.Element {
  const client = useQueryClient()
  const [editing, setEditing] = useState(false)
  const finish = useMutation({
    ...local, mutationFn: (action: 'stop' | 'handled') => updateMandate(row, action),
    onSettled: () => client.invalidateQueries({ queryKey: mandateKey }),
  })
  const text = endLabels[row.stop_reason ?? ''] ?? stateLabels[row.state]
  return (
    <article className="follow-entry">
      <div className="follow-actions">
        <strong>{text}</strong>
        <span>{format(row.due_at)}{row.late && ' · 迟到补查'}</span>
      </div>
      {row.timing && <p>评审 {format(row.timing.review_at)} · 材料截止 {format(row.timing.source_due)}
        {' · '}最晚决策 {format(row.timing.decision_at)}</p>}
      {row.state !== 'finished' && <p>补查至 {format(row.until)} · 约定第 {row.version} 版</p>}
      {row.observed_at && <p>{format(row.observed_at)} 核对 · {row.reason}</p>}
      {row.delivery === 'acknowledged' && <p>桌面已确认接收提醒</p>}
      {row.delivery === 'unknown' && <p>未收到桌面回执，送达未知，已暂停重发。</p>}
      {row.state !== 'finished' && (editing && grant && usable
        ? <ScheduleEditor grant={grant} provider={row.provider} original={row} close={() => setEditing(false)} />
        : <div className="follow-actions">
            <Button size="sm" disabled={finish.isPending} onClick={() => finish.mutate('handled')}>已处理</Button>
            {usable && grant && <Button size="sm" disabled={finish.isPending} onClick={() => setEditing(true)}>改约</Button>}
            <Button size="sm" variant="ghost" disabled={finish.isPending} onClick={() => finish.mutate('stop')}>停止跟进</Button>
          </div>)}
      {finish.isError && <p role="alert">{finish.error.message}</p>}
    </article>
  )
}

export function GrantMandates({ grant, provider, usable }: {
  grant: Grant; provider: ProviderId; usable: boolean
}): React.JSX.Element {
  const [creating, setCreating] = useState(false)
  const list = useQuery({ ...local, queryKey: mandateKey, queryFn: listMandates, refetchInterval: 8000 })
  const rows = list.data?.filter(m => m.grant_id === grant.id && m.state !== 'finished') ?? []
  return (
    <div className="follow-up">
      {rows.map(row => <Row key={row.id + row.version} row={row} grant={grant} usable={usable} />)}
      {list.isError && <p role="alert">{list.error.message}</p>}
      {creating && usable
        ? <ScheduleEditor grant={grant} provider={provider} close={() => setCreating(false)} />
        : <Button size="sm" disabled={!usable || list.isPending || list.isError}
            onClick={() => setCreating(true)}>设置条件提醒</Button>}
    </div>
  )
}

export function MandateHistory(): React.JSX.Element {
  const list = useQuery({ ...local, queryKey: mandateKey, queryFn: listMandates, refetchInterval: 5000 })
  const accounts = useQuery({ ...local, queryKey: ['connections'], queryFn: listConnections })
  const grants = new Map(accounts.data?.connections.flatMap(c => c.grants.map(g =>
    [g.id, { grant: g, usable: c.status === 'connected' && Date.parse(g.expires_at) > Date.now() }] as const)))
  const rows = [...(list.data ?? [])].sort((a, b) => {
    const done = Number(a.state === 'finished') - Number(b.state === 'finished')
    return done || (a.state === 'finished' ? -1 : 1) * (Date.parse(a.due_at) - Date.parse(b.due_at))
  })
  return (
    <div className="follow-up">
      <p>在「设置 → 连接」指定文件或邮件，允许后台核对后单独设置条件提醒。</p>
      {list.isError && <p role="alert">{list.error.message}</p>}
      {list.isPending && <p>正在读取跟进记录…</p>}
      {list.isSuccess && !rows.length && <p>还没有跟进记录。</p>}
      {rows.map(row => {
        const item = grants.get(row.grant_id)
        return <section className="follow-card" key={row.id + row.version}>
          <strong><bdi>{item?.grant.label ?? (row.provider === 'gmail' ? 'Gmail 会话' : '工作区文件')}</bdi></strong>
          <Row row={row} grant={item?.grant} usable={!!item?.usable} />
        </section>
      })}
    </div>
  )
}

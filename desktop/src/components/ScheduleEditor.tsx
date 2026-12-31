import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'

import { isMailProvider, type Grant, type ProviderId } from '../api/connections'
import type { TaskRef } from '../api/dependencies'
import {
  createDelivery, createMandate, mandateKey, previewDelivery, updateMandate,
  type BudgetInput, type DeliveryPreview, type Mandate, type Schedule, type Review,
} from '../api/mandates'
import { BudgetFields } from './MandateBudget'
import { toast } from '../stores/toasts'
import { Button } from './ui'
import './FollowUp.css'

const local = { networkMode: 'always', retry: false, gcTime: 0 } as const
const format = (v: number): string => new Date(v).toLocaleString('zh-CN', { hour12: false })

/** 用户主动进入后读取本次复核的范围。范围刷新时清空旧版勾选。 */
export function DeliveryFollowup({ target, close }: { target: TaskRef; close: () => void }): React.JSX.Element {
  const scope = useQuery({
    ...local, queryKey: ['delivery-preview', target], queryFn: () => previewDelivery(target),
    refetchOnReconnect: false, refetchOnWindowFocus: false,
  })
  if (scope.isSuccess) {
    const preview = scope.data.preview
    return <ScheduleEditor key={preview.scope_id} provider="delivery" preview={preview} close={close} />
  }
  return <div className="follow-actions">
    {scope.isError ? <p role="alert">{scope.error.message} 请在交付依赖中确认当前版本。</p>
      : <p role="status">正在确认任务及上游版本…</p>}
    <Button size="sm" type="button" onClick={close}>取消</Button>
  </div>
}

export function localTime(ms: number): string {
  if (!Number.isFinite(ms)) return ''
  return new Date(ms - new Date(ms).getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

type EditorProps = { close: () => void } & (
  | { provider: ProviderId; grant: Grant; original?: Mandate; preview?: never }
  | { provider: 'delivery'; preview: DeliveryPreview; original?: never; grant?: never }
  | { provider: 'delivery'; original: Mandate; preview?: never; grant?: never }
)

export function ScheduleEditor({ grant, provider, original, preview, close }: EditorProps): React.JSX.Element {
  const cache = useQueryClient()
  const delivery = provider === 'delivery'
  const mail = isMailProvider(provider)
  const previous = original?.timing
  const [budget, setBudget] = useState<BudgetInput>()
  const [allowed, setAllowed] = useState<string[]>([])
  const [allowMark, setAllowMark] = useState(false)
  const dependents = preview?.dependents ?? []
  const required = [...(preview?.items ?? []), ...dependents]
  const authorized = !delivery || (allowMark && (!preview || (
    preview.items.length > 0 && required.every(item => allowed.includes(item.task_id))
  )))
  const consent = (id: string) => (
    <input type="checkbox" checked={allowed.includes(id)} onChange={e => {
      const checked = e.target.checked
      setAllowed(ids => checked ? [...ids, id] : ids.filter(value => value !== id))
    }} />
  )
  const first = Date.now() + 60 * 60000
  const [relative, setRelative] = useState(!!previous)
  const [due, setDue] = useState(localTime(original ? Date.parse(original.due_at) : first))
  const [meeting, setMeeting] = useState(localTime(previous ? Date.parse(previous.review_at) : first + 120 * 60000))
  const [cutoff, setCutoff] = useState(previous?.request_cutoff ? localTime(Date.parse(previous.request_cutoff)) : '')
  const [review, setReview] = useState(previous?.review_minutes ?? 60)
  const [draft, setDraft] = useState(previous?.draft_minutes ?? 30)
  const [processing, setProcessing] = useState(previous?.request_minutes ?? 10)
  const [lead, setLead] = useState(previous?.notice_minutes ?? 15)
  const [windowMinutes, setWindowMinutes] = useState(() => original
    ? Math.max(1, Math.floor((Date.parse(original.until) - Date.parse(original.due_at)) / 60000))
    : 60)
  const source = Date.parse(meeting) - (review + draft) * 60000
  const decision = cutoff ? Math.min(source, Date.parse(cutoff) - processing * 60000) : source
  const when = relative ? decision - lead * 60000 : Date.parse(due)
  const until = Math.min(grant ? Date.parse(grant.expires_at) : Infinity, when + windowMinutes * 60000,
    relative ? decision : Infinity)
  const keyTime = relative ? meeting : due
  const now = Date.now()
  const valid = when > now && until > when && (!delivery || until <= now + 30 * 86400000)
    && localTime(Date.parse(keyTime)) === keyTime
    && (!relative || !cutoff || localTime(Date.parse(cutoff)) === cutoff)
  const invalidTime = relative && decision <= now ? '已错过最晚决策时间，请确认评审和加急期限。'
    : when <= now ? '核对时点已过，请选择仍在有效期内的未来时间。'
      : delivery ? '请指定未来时间，并在 30 天内留出补查时间。' : '请指定授权期内的未来时间，并留出补查时间。'
  const save = useMutation({
    ...local,
    mutationFn: (schedule: Schedule) => {
      if (original) return updateMandate(original, 'reschedule', schedule)
      if (preview) return createDelivery(preview, required.map(item => item.task_id), schedule, budget)
      return createMandate(grant.id, schedule, budget)
    },
    onSuccess: () => {
      toast.success(original ? '跟进时间已更新。' : delivery ? '已设置一次交付复核。' : '已设置一次条件提醒。')
      close()
    },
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
      if (!valid || !authorized || save.isPending) return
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
      <strong>{delivery ? '交付版本变动或无法核实时，提醒我一次'
        : (mail ? '到时还没查到对应回复' : '到时还没查到非空文件') + '，提醒我一次'}</strong>
      {delivery ? <>
        <p>本机核对输入和交付版本。版本有效时静默结束。不会调用模型、重算、写稿或发布。请保持桌面端在线。</p>
        {preview && <fieldset className="follow-scope">
          <legend>逐项授权本次后台读取</legend>
          {preview.items.map(item => <label key={item.task_id}>
            {consent(item.task_id)}
            <span>
              <strong>{item.task_id === preview.target.task_id ? '交付' : '上游'} · <bdi>{item.path}</bdi></strong>
              <small>任务 {item.task_id.slice(0, 10)} · 第 {item.expected_revision} 版 · 交付版本 {item.version.slice(0, 12)}</small>
              {item.input_path && <small>含源表 <bdi>{item.input_path}</bdi> · 输入版本 {item.input_version?.slice(0, 12) ?? '未知'}</small>}
            </span>
          </label>)}
          {dependents.length > 0 && <p>其他引用同一结果的任务也可能需要复核。以下授权只允许标记，不读取文件内容。</p>}
          {dependents.map(item => <label key={item.task_id}>
            {consent(item.task_id)}
            <span>允许标记 <bdi>{item.path}</bdi><small>任务 {item.task_id.slice(0, 10)} · 第 {item.expected_revision} 版</small></span>
          </label>)}
        </fieldset>}
      </> : <p>已核实就静默结束。无法核实时单独提示。仅在本机核对，提醒需要桌面端在线。</p>}
      {!mail && (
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
        : <p role="alert">{invalidTime}{original && ' 原约定保持不变。'}</p>}
      {delivery && <label className="follow-check">
        <input type="checkbox" checked={allowMark} onChange={e => setAllowMark(e.target.checked)} />
        <span>{original ? '沿用本次复核范围，按新期限授权后台读取与标记。' : '允许确认换版后将受影响的任务标为待复核。'}
          授权在本次跟进结束或补查截止时失效。</span>
      </label>}
      {!original && <BudgetFields value={budget} onChange={setBudget} />}
      {save.isError && <p role="alert">{save.error.message}</p>}
      <div className="follow-actions">
        <Button variant="primary" type="submit" disabled={!valid || !authorized || save.isPending}>
          {original ? '确认改约' : delivery ? '确认授权并跟进' : '确认跟进'}
        </Button>
        <Button type="button" disabled={save.isPending} onClick={close}>取消</Button>
      </div>
    </form>
  )
}

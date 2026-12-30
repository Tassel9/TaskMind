import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'

import { listConnections, type Grant, type ProviderId } from '../api/connections'
import type { TaskRef } from '../api/dependencies'
import {
  listMandates, mandateKey, openMandate, updateMandate,
  type Mandate, type ReminderLink,
} from '../api/mandates'
import { DeliveryFollowup, ScheduleEditor } from './ScheduleEditor'
import { toast } from '../stores/toasts'
import { Button } from './ui'
import './FollowUp.css'

const local = { networkMode: 'always', retry: false, gcTime: 0 } as const
const format = (v: string | number): string => new Date(v).toLocaleString('zh-CN', { hour12: false })
const endLabels: Record<string, string> = {
  satisfied: '已核实，静默结束', stopped: '已停止', handled: '你已确认处理',
  missed: '已错过补查窗口', dispatched: '已交给桌面', revoked: '授权已撤销或连接已失效',
  expired: '授权已过期', rescheduled: '已改约',
  disabled: '交付复核已停用',
}
const stateLabels = { scheduled: '等待到期', checking: '正在核对', pending: '等待桌面领取', finished: '已结束' }


function Row({ row, grant, usable, onOpenConversation, onInspect }: {
  row: Mandate; grant?: Grant; usable: boolean
} & FollowupProps): React.JSX.Element {
  const client = useQueryClient()
  const [editor, setEditor] = useState<'reschedule' | 'new' | null>(null)
  const close = () => setEditor(null)
  const active = row.state !== 'finished'
  const delivery = row.provider === 'delivery'
  const canHandle = active || (row.stop_reason === 'dispatched' && !row.handled_at)
  const canOpen = delivery && usable && !!row.target && (active || row.stop_reason === 'dispatched' || row.stop_reason === 'satisfied')
  const finish = useMutation({
    ...local, mutationFn: (action: 'stop' | 'handled' | 'revoke') => updateMandate(row, action),
    onSettled: () => client.invalidateQueries({ queryKey: mandateKey }),
  })
  const open = useMutation({
    ...local,
    mutationFn: (_mode: 'task' | 'chat') => openMandate({ mandate_id: row.id, version: row.version }),
    onSuccess: ({ target }, mode) => {
      if (!target) toast.info('当前无法打开关联任务，请在交付依赖中重新确认。')
      else if (mode === 'task') onInspect?.(target)
      else onOpenConversation?.(target.conversation_id)
    },
    onSettled: () => client.invalidateQueries({ queryKey: mandateKey }),
  })
  const text = endLabels[row.stop_reason ?? ''] ?? stateLabels[row.state]
  const receipt = row.channel === 'system' ? '系统报告已展示提醒' :
    row.channel === 'foreground' ? '应用内已显示提醒' : '桌面已确认接收提醒'
  const fact = delivery && row.status ? {
    satisfied: '版本有效', unsatisfied: '交付需要复核', unknown: '暂时无法核实',
  }[row.status] : null
  return (
    <article className="follow-entry">
      <div className="follow-actions">
        <strong>{text}</strong>
        <span>{format(row.due_at)}{row.late && ' · 迟到补查'}</span>
      </div>
      {row.timing && <p>评审 {format(row.timing.review_at)} · 材料截止 {format(row.timing.source_due)}
        {' · '}最晚决策 {format(row.timing.decision_at)}</p>}
      <p>补查至 {format(row.until)} · 约定第 {row.version} 版</p>
      {row.observed_at && <p>{format(row.observed_at)} 核对 · {fact && <strong>{fact} · </strong>}{row.reason}</p>}
      {!!row.affected?.length ? <div>
        <strong>涉及输入与交付</strong>
        {row.affected.map(item => <p key={item.task_id}>
          {row.changed_task_ids?.includes(item.task_id) ? '版本有变' : '关联待复核'} ·{' '}
          {item.input_path && <><bdi>{item.input_path}</bdi> → </>}<bdi>{item.path}</bdi>
        </p>)}
      </div> : !!row.affected_task_ids?.length &&
        <p>受影响的任务 · {row.affected_task_ids.map(id => id.slice(0, 10)).join('、')}</p>}
      {row.delivery === 'acknowledged' && <p>{receipt}{row.acknowledged_at && ' · 回执 ' + format(row.acknowledged_at)}</p>}
      {row.delivery === 'unknown' && <p>未收到桌面回执，送达未知，已暂停重发。</p>}
      {row.opened_at && <p>已打开跟进 · {format(row.opened_at)}</p>}
      {row.handled_at && <p>你已确认处理 · {format(row.handled_at)}</p>}
      <div className="follow-actions">
        {canOpen && onInspect && <Button size="sm" variant="primary"
          disabled={open.isPending} onClick={() => open.mutate('task')}>查看交付任务</Button>}
        {canOpen && onOpenConversation && <Button size="sm"
          disabled={open.isPending} onClick={() => open.mutate('chat')}>打开原任务会话</Button>}
        {canHandle && <Button size="sm" disabled={finish.isPending} onClick={() => finish.mutate('handled')}>已处理</Button>}
        {usable && editor !== (active ? 'reschedule' : 'new') && (delivery ? !!row.target : !!grant) &&
          <Button size="sm" disabled={finish.isPending} onClick={() => setEditor(active ? 'reschedule' : 'new')}>
            {active ? '改约' : '再约一次'}
          </Button>}
        {active && <>
          <Button size="sm" variant="ghost" disabled={finish.isPending} onClick={() => finish.mutate('stop')}>停止跟进</Button>
          {delivery && <Button size="sm" variant="ghost" disabled={finish.isPending}
            onClick={() => finish.mutate('revoke')}>撤销复核授权</Button>}
        </>}
      </div>
      {usable && editor === 'reschedule' && active && (row.provider === 'delivery'
        ? <ScheduleEditor provider="delivery" original={row} close={close} />
        : grant && <ScheduleEditor grant={grant} provider={row.provider} original={row} close={close} />)}
      {usable && editor === 'new' && !active && (row.provider === 'delivery'
        ? row.target && <DeliveryFollowup target={row.target} close={close} />
        : grant && <ScheduleEditor grant={grant} provider={row.provider} close={close} />)}
      {finish.isError && <p role="alert">{finish.error.message}</p>}
      {open.isError && <p role="alert">{open.error.message}</p>}
    </article>
  )
}

export function GrantMandates({ grant, provider, usable }: {
  grant: Grant; provider: ProviderId; usable: boolean
}): React.JSX.Element {
  const [creating, setCreating] = useState(false)
  const list = useQuery({ ...local, queryKey: mandateKey, queryFn: listMandates, refetchInterval: 8000 })
  const rows = list.data?.mandates.filter(m => m.grant_id === grant.id && m.provider === provider && m.state !== 'finished') ?? []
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

export interface FollowupProps {
  focus?: ReminderLink
  onOpenConversation?: (id: string) => void
  onInspect?: (target: TaskRef) => void
}

export function MandateHistory({ focus, onOpenConversation, onInspect }: FollowupProps): React.JSX.Element {
  const list = useQuery({ ...local, queryKey: mandateKey, queryFn: listMandates, refetchInterval: 5000 })
  const focused = useRef<HTMLElement>(null)
  const accounts = useQuery({ ...local, queryKey: ['connections'], queryFn: listConnections })
  const grants = new Map(accounts.data?.connections.flatMap(c => c.grants.map(g =>
    [g.id, { grant: g, usable: c.status === 'connected' && Date.parse(g.expires_at) > Date.now() }] as const)))
  const rows = [...(list.data?.mandates ?? [])].sort((a, b) => {
    const done = Number(a.state === 'finished') - Number(b.state === 'finished')
    return done || (a.state === 'finished' ? -1 : 1) * (Date.parse(a.due_at) - Date.parse(b.due_at))
  })
  const current = rows.find(row => row.id === focus?.mandate_id && row.version === focus.version)
  const hasFocus = !!current
  useEffect(() => {
    if (!hasFocus || !focused.current) return
    focused.current.focus({ preventScroll: true })
    focused.current.scrollIntoView?.({ block: 'center' })
  }, [focus, hasFocus])
  return (
    <div className="follow-up">
      <p>在「设置 → 连接」设置文件或邮件提醒。{list.data?.delivery_enabled && '在「交付依赖」为已核验的任务设置到点复核。'}</p>
      {focus && list.isSuccess && !current && <p role="status">原约定已变更或不再可用，请查看最新记录。</p>}
      {list.isError && <p role="alert">{list.error.message}</p>}
      {list.isPending && <p>正在读取跟进记录…</p>}
      {list.isSuccess && !rows.length && <p>还没有跟进记录。</p>}
      {rows.map(row => {
        const item = grants.get(row.grant_id)
        const delivery = row.provider === 'delivery'
        const label = delivery ? '交付复核' + (row.path ? ' · ' + row.path : '')
          : item?.grant.label ?? (row.provider === 'gmail' ? 'Gmail 会话' : '工作区文件')
        return <section className="follow-card" key={row.id + row.version} tabIndex={-1}
          ref={current === row ? focused : null} aria-current={current === row || undefined}>
          <strong><bdi>{label}</bdi></strong>
          <Row row={row} grant={item?.grant} usable={delivery ? !!list.data?.delivery_enabled : !!item?.usable}
            onOpenConversation={onOpenConversation} onInspect={onInspect} />
        </section>
      })}
    </div>
  )
}

import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'

import { isMailProvider, type Grant, type ProviderId } from '../api/connections'
import { createGoal, mandateKey, updateGoal, type BudgetInput, type Goal, type GoalInput } from '../api/mandates'
import { toast } from '../stores/toasts'
import { BudgetFields, Usage } from './MandateBudget'
import { localTime } from './ScheduleEditor'
import { Button } from './ui'

const local = { networkMode: 'always', retry: false, gcTime: 0 } as const
const format = (v: number | string) => new Date(v).toLocaleString('zh-CN', { hour12: false })
const minute = 60_000
const reasons: Record<string, string> = {
  satisfied: '已核实达成', handled: '你已确认完成', stopped: '委托已停止',
  revoked: '授权已撤销', expired: '授权已到期', exhausted: '约定次数已用完，未核实达成',
  missed: '已错过补查窗口', budget_exhausted: '已达累计上限',
}

export function GoalEditor({ grant, provider, close }: {
  grant: Grant; provider: ProviderId; close: () => void
}): React.JSX.Element {
  const cache = useQueryClient()
  const [label, setLabel] = useState('')
  const [budget, setBudget] = useState<BudgetInput>()
  const [minutes, setMinutes] = useState(30)
  const [times, setTimes] = useState(() => [1, 3].map(h => localTime(Date.now() + h * 60 * minute)))
  const end = Date.parse(grant.expires_at)
  const starts = times.map(s => Date.parse(s))
  const until = starts.map(t => t + minutes * minute)
  const valid = Number.isInteger(minutes) && minutes >= 1 && minutes <= 43200
    && starts.every((time, i) => time > Date.now() && localTime(time) === times[i] && until[i] <= end
      && (i === 0 || time >= until[i - 1]))
  const save = useMutation({
    ...local, mutationFn: createGoal,
    onSuccess: () => {
      toast.success('已设置持续委托，可在「自动化 → 条件跟进」查看。')
      close()
    },
    onSettled: () => cache.invalidateQueries({ queryKey: mandateKey }),
  })
  const submit = () => {
    if (!valid || !label.trim() || !grant.background || save.isPending) return
    const plan: GoalInput = {
      label: label.trim(), grant_id: grant.id,
      timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      windows: starts.map((t, i) => ({ due_at: new Date(t).toISOString(), until: new Date(until[i]).toISOString() })),
      ...(budget && { budget }),
    }
    save.mutate(plan)
  }
  return <form className="follow-form" onSubmit={e => { e.preventDefault(); submit() }}>
    <strong>{isMailProvider(provider) ? '持续跟进，直到查到对应回复' : '持续跟进，直到文件非空'}</strong>
    <p>仅核对已授权的「<bdi>{grant.label}</bdi>」。未达成或无法核实时可提醒，达成、撤权或手动结束后取消余下核对。最后一次补查结束后不自动续期。</p>
    <div className="follow-fields">
      <label>委托名称<input type="text" autoComplete="off" required maxLength={40} value={label}
        placeholder={isMailProvider(provider) ? '例如 回复面试邀请' : '例如 周报材料到齐'} onChange={e => setLabel(e.target.value)} /></label>
      <label>每次补查时长（分钟）<input type="number" required min={1} max={43200}
        value={minutes} onChange={e => setMinutes(Number(e.target.value))} /></label>
    </div>
    <p>按本机时间逐次确认。授权截止 {format(end)}。名称保存在本机，请省去路径和邮箱。</p>
    <div className="follow-checks">
      {times.map((t, i) => <div className="follow-fields" key={i}>
        <label>第 {i + 1} 次核对<input required type="datetime-local" value={t}
          onChange={e => setTimes(times.map((item, j) => j === i ? e.target.value : item))} /></label>
        <div><small>{Number.isFinite(until[i]) && '补查至 ' + format(until[i])}</small>
          {times.length > 2 && <Button size="sm" type="button" onClick={() => setTimes(times.filter((_, j) => j !== i))}>
            移除第 {i + 1} 次</Button>}</div>
      </div>)}
    </div>
    <div className="follow-actions">
      <Button type="button" size="sm" disabled={!valid || times.length >= 30 || until[until.length - 1] + minutes * minute > end}
        onClick={() => {
          const last = starts[starts.length - 1]
          const next = last + Math.max(minutes * minute, last - starts[starts.length - 2])
          setTimes([...times, localTime(Math.min(next, end - minutes * minute))])
        }}>增加核对时点</Button>
      <span>共 {times.length} 次，最多 30 次</span>
    </div>
    {!valid && <p role="alert">请按时间先后选择未来时点，补查窗口不能重叠或超过授权期限。</p>}
    <BudgetFields value={budget} onChange={setBudget} count={times.length} />
    {save.isError && <p role="alert">{save.error.message}</p>}
    <div className="follow-actions">
      <Button type="submit" variant="primary" disabled={!valid || !grant.background || !label.trim() || save.isPending}>
        确认持续跟进</Button>
      <Button type="button" onClick={close} disabled={save.isPending}>取消</Button>
    </div>
  </form>
}

export function GoalSummary({ goal }: { goal: Goal }): React.JSX.Element {
  const cache = useQueryClient()
  const active = goal.state === 'active'
  const next = goal.checks.find(row => row.state !== 'finished')
  const finish = useMutation({
    ...local, mutationFn: (action: 'handled' | 'stop') => updateGoal(goal.id, action),
    onSettled: () => cache.invalidateQueries({ queryKey: mandateKey }),
  })
  return <>
    <strong>持续委托 · <bdi>{goal.label}</bdi></strong>
    <p>{active ? '跟进中' : reasons[goal.stop_reason ?? ''] ?? '已结束'}
      {active && next && ' · ' + (next.state === 'pending' ? '待领取提醒' : next.state === 'checking'
        ? '正在核对' : '下次核对 ' + format(next.due_at))}
      {goal.stopped_at && ' · ' + format(goal.stopped_at)}</p>
    <Usage budget={goal.budget} />
    {active && <div className="follow-actions">
      <Button size="sm" disabled={finish.isPending} onClick={() => finish.mutate('handled')}>确认目标已完成</Button>
      <Button size="sm" variant="ghost" disabled={finish.isPending} onClick={() => finish.mutate('stop')}>停止整项委托</Button>
      <span>两项操作都会取消余下核对</span>
    </div>}
    {finish.isError && <p role="alert">{finish.error.message}</p>}
  </>
}

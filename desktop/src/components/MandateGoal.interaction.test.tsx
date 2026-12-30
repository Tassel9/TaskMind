// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { useToastsStore } from '../stores/toasts'
import { GrantMandates, MandateHistory } from './MandatePanel'
import { localTime } from './ScheduleEditor'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

const base = Math.ceil(Date.now() / 60000) * 60000
const at = (minutes: number) => new Date(base + minutes * 60000).toISOString()
const grant = { id: 'g', label: '周报.csv', expires_at: at(300), background: true, latest: null }
const limits = { checks: 5, rechecks: 1, notifications: 2, model_calls: 0 }
const used = { checks: 1, rechecks: 0, notifications: 1, model_calls: 0 }
const budget = { priority: 2, limits, used, blocked: null }
const row = {
  id: 'check1', version: 1, grant_id: 'g', provider: 'workspace', state: 'finished',
  goal_id: 'goal-1', due_at: at(-10), until: at(-5), delivery: 'unknown', stop_reason: 'dispatched',
}
const goal = {
  id: 'goal-1', grant_id: 'g', label: '周报汇总', state: 'active', budget, checks: [row, {
    ...row, id: 'check2', due_at: at(10), until: at(20), state: 'scheduled', delivery: 'none', stop_reason: null,
  }], history: [{ mandate_id: row.id, checked_at: at(-9), status: 'unsatisfied' }],
}

afterEach(() => {
  cleanup()
  call.mockReset()
  useToastsStore.setState({ toasts: [] })
})

function mount(child: React.JSX.Element, goals: unknown[] = [], mandates: unknown[] = []) {
  call.mockImplementation(async (method: string) => {
    if (method === 'mandate.list') return { goals, mandates, delivery_enabled: true,
      budget: { day: '2026-12-30', limits, used, reserved: used, urgent_seconds: 60 } }
    if (method === 'connections.list') return { connections: [{ status: 'connected', grants: [grant] }] }
    return { goal }
  })
  const client = new QueryClient()
  render(<QueryClientProvider client={client}>{child}</QueryClientProvider>)
}

function click(name: string) { fireEvent.click(screen.getByRole('button', { name })) }
function set(label: string, value: string) { fireEvent.change(screen.getByLabelText(label), { target: { value } }) }

it('明确确认多个窗口与累计上限，阻止窗口重叠、越权或预先发起', async () => {
  mount(<GrantMandates grant={grant} provider="workspace" usable />)
  await waitFor(() => expect((screen.getByText('设置持续委托') as HTMLButtonElement).disabled).toBe(false))
  click('设置持续委托')
  set('委托名称', ' 周报汇总 ')
  set('第 1 次核对', localTime(Date.parse(at(10))))
  const submit = screen.getByRole('button', { name: '确认持续跟进' }) as HTMLButtonElement
  for (const t of [0, 20, 290]) {
    set('第 2 次核对', localTime(Date.parse(at(t))))
    expect(submit.disabled).toBe(true)
  }
  set('第 2 次核对', localTime(Date.parse(at(100))))
  click('增加核对时点')
  expect(screen.getByLabelText('第 3 次核对')).toBeTruthy()
  click('移除第 3 次')
  fireEvent.click(screen.getByText(/优先级与累计上限/))
  set('优先级', '2')
  set('核对上限（次）', '5')
  set('重查上限（次）', '1')
  set('提醒上限（次）', '2')
  expect(call.mock.calls.some(([name]) => name === 'mandate.createGoal')).toBe(false)
  fireEvent.click(submit)
  await waitFor(() => expect(call).toHaveBeenCalledWith('mandate.createGoal', {
    confirmed: true, grant_id: 'g', label: '周报汇总', timezone: expect.any(String),
    windows: [{ due_at: at(10), until: at(40) }, { due_at: at(100), until: at(130) }],
    budget: { priority: 2, checks: 5, rechecks: 1, notifications: 2 },
  }))
})

it.each(['stop', 'handled'])('按目标呈现记录，定位到整项委托并发送 %s', async action => {
  mount(<MandateHistory focus={{ mandate_id: 'check1', version: 1 }} />, [goal], goal.checks)
  await screen.findByText('周报汇总')
  expect(screen.getByText('周报汇总').closest('section')?.getAttribute('aria-current')).toBe('true')
  expect(screen.getAllByText(/送达未知/)).toHaveLength(1)
  expect(screen.getByText('2 个核对时点 · 1 次判断')).toBeTruthy()
  expect(screen.queryByText('改约')).toBeNull()
  expect(screen.queryByText('再约一次')).toBeNull()
  expect(screen.getByText(/高优先级 · 核对 1\/5/)).toBeTruthy()
  fireEvent.click(screen.getByText('本机今日共享额度'))
  expect(screen.getByText(/UTC 日期 2026-12-30/)).toBeTruthy()
  click(action === 'stop' ? '停止整项委托' : '确认目标已完成')
  await waitFor(() => expect(call).toHaveBeenCalledWith('mandate.updateGoal', {
    goal_id: 'goal-1', confirmed: true, action,
  }))
})

it('共享限额暂缓与累计用尽分别显示，已结束的目标没有重复结束操作', async () => {
  mount(<MandateHistory />, [{ ...goal, state: 'finished', stop_reason: 'budget_exhausted',
    budget: { ...budget, blocked: 'checks' } }], [...goal.checks, {
    ...row, id: 'other', goal_id: null, state: 'pending', delivery: 'pending', stop_reason: null,
    budget: { ...budget, blocked: 'shared_notifications' },
  }])
  await screen.findByText('本委托的核对额度已用尽。')
  expect(screen.getByText(/本机共享提醒额度暂不可用/)).toBeTruthy()
  expect(screen.queryByText('停止整项委托')).toBeNull()
})

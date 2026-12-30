// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import AutomationsPage from '../pages/AutomationsPage'
import { useToastsStore } from '../stores/toasts'
import { MandateHistory } from './MandatePanel'
import TaskDependencies from './TaskDependencies'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

afterEach(() => {
  cleanup()
  call.mockReset()
  useToastsStore.setState({ toasts: [] })
})

const target = { task_id: 'draft', conversation_id: 'writer', expected_revision: 7 }
const task = {
  id: 'draft', title: '本周周报', revision: 7, status: 'completed', owner_conversation_id: 'writer',
  verified_version: 'v1', delivery: { requirement: { path: 'weekly.md', exact_content: 'private text' } },
}
const preview = {
  scope_id: 'opaque', target,
  items: [
    { ...target, path: 'weekly.md', version: 'v1' },
    { task_id: 'total', path: 'sum.md', version: 'v2', expected_revision: 5, input_path: 'orders.csv', input_version: 'v3' },
  ],
  dependents: [{ task_id: 'other', path: 'other.md', expected_revision: 4 }],
}
const row = {
  id: 'mid', version: 3, provider: 'delivery', state: 'scheduled', target, path: 'weekly.md',
  due_at: new Date(Date.now() + 3600000).toISOString(), until: new Date(Date.now() + 7200000).toISOString(),
}
const link = { mandate_id: row.id, version: row.version }
const dispatched = {
  ...row, state: 'finished', stop_reason: 'dispatched', delivery: 'acknowledged',
  observed_at: row.due_at, status: 'unsatisfied', reason: '请复核关联任务。', channel: 'system',
  changed_task_ids: ['total'], affected: preview.items,
}

function mock(overrides: Record<string, unknown> = {}) {
  const responses: Record<string, unknown> = {
    'conversation.list': { conversations: [{ id: 'writer', title: '写作' }] },
    'task.list': { tasks: [task] },
    'connections.list': { connections: [] },
    'mandate.list': { mandates: [row], delivery_enabled: true },
    'mandate.previewDelivery': { preview },
    'mandate.createDelivery': { mandate: row },
    'mandate.update': { mandate: row },
    'mandate.open': { target },
    'automation.list': { automations: [] },
    ...overrides,
  }
  call.mockImplementation(async (method: string) => {
    const response = responses[method]
    if (response instanceof Error) throw response
    if (!response) throw new Error(method)
    return response
  })
}

function mount(element: React.JSX.Element) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}>{element}</QueryClientProvider>)
}

const button = (name: string) => screen.getByRole('button', { name }) as HTMLButtonElement
const click = async (name: string) => fireEvent.click(await screen.findByRole('button', { name }))
const check = (name: RegExp) => fireEvent.click(screen.getByRole('checkbox', { name }))
const change = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } })
const stamp = (date: Date) => new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16)

it('从已核验任务查看范围，逐项批准读取和标记后才提交，倒推限制补查窗口', async () => {
  mock()
  mount(<TaskDependencies initial={target} />)
  await click('设置到点交付复核')
  await screen.findByText('orders.csv')
  expect(call).toHaveBeenCalledWith('mandate.previewDelivery', { target })
  const save = button('确认授权并跟进')
  expect(save.disabled).toBe(true)
  check(/weekly.md/)
  check(/orders.csv/)
  check(/允许确认换版/)
  expect(save.disabled).toBe(true)
  check(/other.md/)
  check(/按评审时间倒推/)
  const meeting = new Date(Date.now() + 12 * 3600000)
  meeting.setSeconds(0, 0)
  const limit = new Date(meeting.getTime() - 4 * 3600000)
  change('评审开始', stamp(meeting))
  change('加急申请截止（可选）', stamp(limit))
  expect(save.disabled).toBe(false)
  expect(call.mock.calls.some(([method]) => method === 'mandate.createDelivery')).toBe(false)
  fireEvent.click(save)
  await waitFor(() => expect(call).toHaveBeenCalledWith('mandate.createDelivery', {
    target, scope_id: 'opaque', approved_task_ids: ['draft', 'total', 'other'],
    confirmed: true, allow_mark: true, schedule: {
      timezone: expect.any(String), until: new Date(limit.getTime() - 600000).toISOString(),
      review: { role: 'owner', review_at: meeting.toISOString(), review_minutes: 60, draft_minutes: 30,
        request_cutoff: limit.toISOString(), request_minutes: 10, notice_minutes: 15 },
    },
  }))
  expect(JSON.stringify(call.mock.calls)).not.toContain('private text')
})

it('固定核对时点超过 30 天时不授予长期读取', async () => {
  mock()
  mount(<TaskDependencies initial={target} />)
  await click('设置到点交付复核')
  await screen.findByText('orders.csv')
  check(/weekly.md/)
  check(/orders.csv/)
  check(/允许确认换版/)
  check(/other.md/)
  change('核对时间', stamp(new Date(Date.now() + 31 * 86400000)))
  expect(screen.getByRole('alert').textContent).toContain('30 天')
  expect(button('确认授权并跟进').disabled).toBe(true)
})

it('改约保留原补查长度，过期的决策窗口不覆盖原约定', async () => {
  const until = new Date(Date.parse(row.due_at) + 7 * 60000).toISOString()
  mock({ 'mandate.list': { delivery_enabled: true, mandates: [{ ...row, until }] } })
  mount(<MandateHistory />)
  await click('改约')
  expect((screen.getByLabelText('最长补查时间（分钟）') as HTMLInputElement).value).toBe('7')
  check(/按新期限授权/)
  check(/按评审时间倒推/)
  change('加急申请截止（可选）', stamp(new Date(Date.now() - 3600000)))
  expect(screen.getByRole('alert').textContent).toContain('已错过最晚决策时间')
  expect(button('确认改约').disabled).toBe(true)
  expect(call.mock.calls.some(([method]) => method === 'mandate.update')).toBe(false)
})

it('授权范围无法确认时保留错误，不发送创建请求', async () => {
  mock({ 'mandate.previewDelivery': new Error('任务版本已变化。') })
  mount(<TaskDependencies initial={target} />)
  await click('设置到点交付复核')
  expect((await screen.findByRole('alert')).textContent).toContain('任务版本已变化')
  expect(screen.queryByText('确认授权并跟进')).toBeNull()
})

it('停止功能后不提供新建授权入口', async () => {
  mock({ 'mandate.list': { delivery_enabled: false, mandates: [] } })
  mount(<TaskDependencies initial={target} />)
  await screen.findByText('复核输入与交付')
  await waitFor(() => expect(call).toHaveBeenCalledWith('mandate.list', {}))
  expect(screen.queryByText('设置到点交付复核')).toBeNull()
})

it.each([
  ['停止跟进', 'stop'], ['撤销复核授权', 'revoke'], ['已处理', 'handled'], ['改约', 'reschedule'],
])('已建立复核后 %s 使用当前约定版本', async (label, action) => {
  mock()
  mount(<MandateHistory />)
  await click(label)
  if (action === 'reschedule') {
    expect(button('确认改约').disabled).toBe(true)
    check(/按新期限授权/)
    await click('确认改约')
  }
  await waitFor(() => expect(call).toHaveBeenCalledWith('mandate.update',
    expect.objectContaining({ ...link, confirmed: true, action })))
})

it('通知点击定位对应版本，展示涉及文件，打开任务前更新权限，并支持目录列表之外的任务', async () => {
  mock({
    'mandate.list': { delivery_enabled: true, mandates: [{ ...row, id: 'other' }, dispatched] },
    'mandate.open': { target: { ...target, expected_revision: 8 } },
    'task.list': { tasks: [] },
    'task.get': { task: { ...task, revision: 9, status: 'active', review_required: true } },
  })
  mount(<AutomationsPage focus={link} />)
  const selected = (await screen.findByText('orders.csv')).closest('section')!
  expect(selected.getAttribute('aria-current')).toBe('true')
  fireEvent.click(within(selected).getByRole('button', { name: '查看交付任务' }))
  await screen.findByText(/原任务已有更新/)
  expect(call).toHaveBeenCalledWith('mandate.open', link)
  expect(call).toHaveBeenCalledWith('task.get', { task_id: target.task_id })
  expect((screen.getByLabelText('交付任务') as HTMLSelectElement).value).toBe('draft')
  expect(screen.queryByText('设置到点交付复核')).toBeNull()
})

it('点击时目标失效，禁止从历史返回原会话', async () => {
  const jump = vi.fn()
  mock({ 'mandate.open': { target: null } })
  mount(<MandateHistory onOpenConversation={jump} />)
  await click('打开原任务会话')
  await waitFor(() => expect(useToastsStore.getState().toasts.at(-1)?.message).toContain('无法打开'))
  expect(jump).not.toHaveBeenCalled()
})

it('已交给桌面后保留回执，处理和重新约定使用不同 RPC，重新授权不继承旧范围', async () => {
  mock({ 'mandate.list': { delivery_enabled: true, mandates: [dispatched] } })
  mount(<MandateHistory />)
  await screen.findByText(/系统报告已展示/)
  await click('已处理')
  await waitFor(() => expect(call).toHaveBeenCalledWith('mandate.update', { ...link, action: 'handled', confirmed: true }))
  await click('再约一次')
  await screen.findByText('逐项授权本次后台读取')
  expect(button('确认授权并跟进').disabled).toBe(true)
  expect(screen.getAllByRole('checkbox').every(c => !(c as HTMLInputElement).checked)).toBe(true)
  expect(call).toHaveBeenCalledWith('mandate.previewDelivery', { target })
})

it('未知、前台接收、打开和本人确认分别呈现', async () => {
  mock({ 'mandate.list': { delivery_enabled: true, mandates: [{
    ...dispatched, status: 'unknown', reason: '稍后可重试。', affected: [], channel: 'foreground',
    opened_at: row.until, handled_at: row.until,
  }] } })
  mount(<MandateHistory />)
  await screen.findByText(/暂时无法核实/)
  expect(screen.getByText(/应用内已显示/)).toBeTruthy()
  expect(screen.getByText(/已打开跟进/)).toBeTruthy()
  expect(screen.getByText(/你已确认处理/)).toBeTruthy()
  expect(screen.queryByText('已处理')).toBeNull()
})

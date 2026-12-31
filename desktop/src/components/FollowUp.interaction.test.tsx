// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import type { Grant } from '../api/connections'
import { deliverReminders } from '../notifications/mandates'
import { GrantMandates, MandateHistory } from './MandatePanel'
import TaskDependencies from './TaskDependencies'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

afterEach(() => {
  cleanup()
  call.mockReset()
})

function mount(element: React.JSX.Element) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}>{element}</QueryClientProvider>)
}

const grant: Grant = {
  id: 'g', label: '待交.csv', background: true, latest: null,
  expires_at: new Date(Date.now() + 86400000).toISOString(),
}
const row = {
  id: 'm', version: 3, state: 'scheduled', grant_id: 'g', provider: 'workspace',
  due_at: new Date(Date.now() + 7200000).toISOString(),
  until: new Date(Date.now() + 10800000).toISOString(),
}

function click(label: string): void {
  fireEvent.click(screen.getByRole('button', { name: label }))
}

function set(label: string, value: string): void {
  fireEvent.change(screen.getByLabelText(label), { target: { value } })
}

it('单独确认才创建跟进，按加急窗口倒推并限制补查时间', async () => {
  call.mockImplementation(async (method: string) =>
    method === 'mandate.list' ? { mandates: [] } : { mandate: row })
  mount(<GrantMandates grant={grant} provider="workspace" usable />)
  await waitFor(() => expect((screen.getByText('设置条件提醒') as HTMLButtonElement).disabled).toBe(false))
  click('设置条件提醒')
  fireEvent.click(screen.getByText('我负责交付，按评审时间倒推'))
  const meeting = new Date(Date.now() + 60 * 60 * 1000 * 12)
  meeting.setSeconds(0, 0)
  const limit = new Date(meeting.getTime() - 4 * 60 * 60 * 1000)
  const local = (t: Date) => new Date(t.getTime() - t.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
  set('评审开始', local(meeting))
  set('加急申请截止（可选）', local(limit))
  expect(call.mock.calls.some(([m]) => m === 'mandate.create')).toBe(false)
  click('确认跟进')
  await waitFor(() => expect(call).toHaveBeenCalledWith('mandate.create', {
    grant_id: 'g', confirmed: true,
    schedule: {
      timezone: expect.any(String), until: new Date(limit.getTime() - 600000).toISOString(),
      review: {
        role: 'owner', review_at: meeting.toISOString(), review_minutes: 60, draft_minutes: 30,
        request_cutoff: limit.toISOString(), request_minutes: 10, notice_minutes: 15,
      },
    },
  }))
})

it.each(['已处理', '停止跟进', '改约'])('按页面看到的版本提交%s', async action => {
  call.mockImplementation(async (method: string) =>
    method === 'mandate.list' ? { mandates: [row] } : { mandate: row })
  mount(<GrantMandates grant={grant} provider="workspace" usable />)
  await screen.findByText('等待到期')
  click(action)
  if (action === '改约') click('确认改约')
  await waitFor(() => expect(call).toHaveBeenCalledWith('mandate.update', expect.objectContaining({
    mandate_id: 'm', version: 3, confirmed: true,
    action: action === '已处理' ? 'handled' : action === '停止跟进' ? 'stop' : 'reschedule',
  })))
})

it('QQ 邮箱原授权已失效时，历史记录保留来源且不能再约', async () => {
  call.mockImplementation(async (method: string) =>
    method === 'mandate.list' ? { mandates: [{ ...row, provider: 'qqmail', state: 'finished', stop_reason: 'revoked' }] }
      : { connections: [] })
  mount(<MandateHistory />)
  await screen.findByText('QQ 邮箱来信')
  expect(screen.queryByText('工作区文件')).toBeNull()
  expect(screen.queryByText('再约一次')).toBeNull()
})

it('失去回执时保留送达未知状态', async () => {
  call.mockImplementation(async (method: string) =>
    method === 'mandate.list' ? { mandates: [{ ...row, state: 'finished', delivery: 'unknown', stop_reason: 'dispatched' }] }
      : { connections: [] })
  mount(<MandateHistory />)
  await screen.findByText(/送达未知/)
  expect(screen.queryByText('桌面已确认接收提醒')).toBeNull()
  expect(screen.queryByText('改约')).toBeNull()
})

it('展示确认后补交回执，不重放提醒；展示失败保留未知', async () => {
  const pending = new Set<string>()
  const note = { notification_id: 'n', title: '提醒', body: '请核对' }
  const show = vi.fn().mockResolvedValue(true)
  call.mockResolvedValueOnce({ notifications: [note] }).mockRejectedValueOnce(new Error('offline'))
  await expect(deliverReminders(show, pending, vi.fn())).rejects.toThrow('offline')
  expect(pending.has('n')).toBe(true)
  call.mockResolvedValueOnce({ notifications: [] }).mockResolvedValueOnce({ ok: true })
  await deliverReminders(show, pending, vi.fn())
  expect(show).toHaveBeenCalledTimes(1)
  expect(call).toHaveBeenLastCalledWith('mandate.ack', { notification_id: 'n' })
  expect(pending.size).toBe(0)
  call.mockResolvedValueOnce({ notifications: [note] })
  await deliverReminders(async () => false, pending, vi.fn())
  expect(call).toHaveBeenLastCalledWith('mandate.pull', {})
})

it('以两个会话的任务修订号授权，旧稿和正文不参与传输', async () => {
  const target = {
    id: 'dst', owner_conversation_id: 'b', revision: 2, title: '成稿', status: 'active',
    delivery: { requirement: { path: 'weekly.md', exact_content: 'private' } },
  }
  const source = {
    id: 'src', owner_conversation_id: 'a', revision: 5, title: '汇总', status: 'completed',
    verified_version: 'v1', delivery: { requirement: { path: 'total.md' } },
  }
  call.mockImplementation(async (method: string, args: { conversation_id?: string }) => {
    if (method === 'conversation.list') return { conversations: [{ id: 'a', title: '计算' }, { id: 'b', title: '报告' }] }
    if (method === 'task.list') return { tasks: [args.conversation_id === 'a' ? source : target] }
    return { task: target }
  })
  mount(<TaskDependencies />)
  await screen.findByText(/报告 · b/)
  set('交付会话', 'b')
  await screen.findByText(/成稿 · 第/)
  set('交付任务', 'dst')
  set('来源会话', 'a')
  await screen.findByText(/汇总 · 第/)
  set('来源任务', 'src')
  click('确认引用此版本')
  await waitFor(() => expect(call).toHaveBeenCalledWith('task.dependencies.grant', {
    confirmed: true,
    consumer: { task_id: 'dst', conversation_id: 'b', expected_revision: 2 },
    producer: { task_id: 'src', conversation_id: 'a', expected_revision: 5 },
  }))
})

// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import App from '../App'
import type { ReminderLink } from '../api/mandates'
import { useEventsStore } from '../stores/events'
import { useToastsStore } from '../stores/toasts'
import { startMandateDelivery } from './mandates'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({
  rpcClient: { call, on: () => () => {}, setStatusListener: () => () => {}, connect: () => {}, disconnect: () => {} },
}))

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  call.mockReset()
  useEventsStore.setState({ connected: false })
  useToastsStore.setState({ toasts: [] })
})

const link = { mandate_id: 'm', version: 2 }

function mount(focused: boolean) {
  const show = vi.fn().mockResolvedValue(true)
  const clear = vi.fn()
  let open: (target: ReminderLink) => void = () => {}
  const id = focused ? 'front' : 'native'
  const note = { notification_id: id, ...link, body: '请查看交付复核', title: '提醒', path: 'private.csv' }
  vi.spyOn(document, 'hasFocus').mockReturnValue(focused)
  vi.stubGlobal('taskmind', {
    showReminder: show, notify: vi.fn(), onReminderClick: (fn: typeof open) => { open = fn; return clear },
  })
  const row = {
    id: 'm', version: 2, provider: 'delivery', state: 'finished', delivery: 'unknown',
    stop_reason: 'dispatched', due_at: new Date().toISOString(), until: new Date().toISOString(),
    path: 'weekly.md', target: { task_id: 'draft', conversation_id: 'writer', expected_revision: 7 },
  }
  const data: Record<string, unknown> = {
    'approval.list': { approvals: [] }, 'conversation.list': { conversations: [] },
    'automation.list': { automations: [] }, 'artifact.list': { artifacts: [] },
    'run.list': { runs: [] }, 'computer.status': { available: false }, 'task.list': { tasks: [] },
    'connections.list': { connections: [] }, 'mandate.list': { mandates: [row], delivery_enabled: true },
    'mandate.pull': { notifications: [note] }, 'mandate.ack': { ok: true },
    'mandate.open': { target: row.target },
    'conversation.get': { conversation: { title: '稿件', id: 'writer' }, messages: [{ role: 'user', content: '原来那份稿件' }] },
  }
  call.mockImplementation(async (method: string) => data[method] ?? {})
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  useEventsStore.setState({ connected: true })
  const result = render(<QueryClientProvider client={client}><App /></QueryClientProvider>)
  return { show, id, open, clear, ...result }
}

it('前台卡片挂载后单独回执，点击后定位，再核对目标后才返回原会话', async () => {
  const { show, id } = mount(true)
  const action = await screen.findByRole('button', { name: '查看跟进' })
  await waitFor(() => expect(call).toHaveBeenCalledWith('mandate.ack', { notification_id: id, channel: 'foreground' }))
  expect(show).not.toHaveBeenCalled()
  expect(call.mock.calls.some(([m]) => m === 'mandate.open')).toBe(false)
  fireEvent.click(action)
  const record = await screen.findByText('交付复核 · weekly.md')
  expect(record.closest('section')?.getAttribute('aria-current')).toBe('true')
  expect(call).toHaveBeenCalledWith('mandate.open', link)
  fireEvent.click(screen.getByRole('button', { name: '打开原任务会话' }))
  await screen.findByText('原来那份稿件')
  expect(call.mock.calls.filter(([m]) => m === 'mandate.open')).toHaveLength(2)
})

it('后台传递最少定位信息，点击定位详情，重连不重放已回执提醒', async () => {
  const { show, id, open, clear, unmount } = mount(false)
  await waitFor(() => expect(call).toHaveBeenCalledWith('mandate.ack', { notification_id: id, channel: 'system' }))
  expect(show.mock.calls).toEqual([[link]])
  expect(screen.queryByText('查看跟进')).toBeNull()
  act(() => open(link))
  const record = await screen.findByText('交付复核 · weekly.md')
  expect(record.closest('section')?.getAttribute('aria-current')).toBe('true')
  expect(call).toHaveBeenCalledWith('mandate.open', link)
  act(() => useEventsStore.setState({ connected: false }))
  act(() => useEventsStore.setState({ connected: true }))
  await waitFor(() => expect(call.mock.calls.filter(([m]) => m === 'mandate.pull').length).toBeGreaterThan(1))
  expect(show).toHaveBeenCalledTimes(1)
  unmount()
  expect(clear).toHaveBeenCalledOnce()
})

it('断线后只重试原展示通道的回执，不重发提醒', async () => {
  const show = vi.fn().mockResolvedValue(true)
  vi.spyOn(document, 'hasFocus').mockReturnValue(false)
  vi.stubGlobal('taskmind', { showReminder: show })
  const ack = { notification_id: 'lost', channel: 'system' }
  call.mockResolvedValueOnce({ notifications: [{ ...link, ...ack }] }).mockRejectedValueOnce(new Error('offline'))
  const stop = startMandateDelivery(vi.fn(), vi.fn())
  await waitFor(() => expect(call).toHaveBeenCalledWith('mandate.ack', ack))
  stop()
  call.mockResolvedValueOnce({ notifications: [] }).mockResolvedValueOnce({ ok: true })
  const again = startMandateDelivery(vi.fn(), vi.fn())
  await waitFor(() => expect(call.mock.calls.filter(([m]) => m === 'mandate.ack')).toHaveLength(2))
  again()
  expect(call).toHaveBeenLastCalledWith('mandate.ack', ack)
  expect(show).toHaveBeenCalledOnce()
})

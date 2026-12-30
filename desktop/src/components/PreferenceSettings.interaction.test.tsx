// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import type { PreferenceItem, PreferenceSnapshot } from '../api/preferences'
import MemoryPage from '../pages/MemoryPage'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

afterEach(() => {
  cleanup()
  call.mockReset()
})

const item: PreferenceItem = {
  id: 'item1', scope: '整理材料', field: '组织方式', value: '按主题分组',
  source: 'inferred', state: 'active', support: 3, choices: 2, corrections: 1, revision: 2,
}
const initial: PreferenceSnapshot = { enabled: true, revision: 5, items: [item] }
const disabled = { ...item, value: '', state: 'disabled', choices: 0, corrections: 0, support: 0 }

const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const changed = () => call.mock.calls.filter(([name]) => name === 'preference.change').map(([, params]) => params)

async function open(snapshot = initial) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  call.mockImplementation(async (method: string) => {
    if (method === 'memory.list') return { core: '', active_count: 0, active: [], archived: [] }
    if (method === 'preference.list') return snapshot
    throw new Error('意外调用')
  })
  render(<QueryClientProvider client={client}><MemoryPage /></QueryClientProvider>)
  await screen.findByText('暂无普通记忆')
  expect(call).not.toHaveBeenCalledWith('preference.list', {})
  click('日常偏好')
  await screen.findByText('从日常对话中学习')
  return client
}

it('显式开启并可随时关闭，不把明细放进共享缓存', async () => {
  const client = await open({ revision: 4, items: [], enabled: false })
  expect(screen.queryByText('开启主动使用')).toBeNull()
  expect(changed()).toHaveLength(0)
  call.mockResolvedValueOnce(initial)
  click('开启学习')
  await screen.findByText('按主题分组')
  expect(screen.queryByText('停止学习')).toBeNull()
  expect(screen.queryByText('忘记')).toBeNull()
  expect(screen.queryByText('查看学习记录')).toBeNull()
  expect(screen.queryByText(/来自 3 个独立任务/)).toBeNull()
  click('管理')
  expect(screen.getByText('来自 3 个独立任务 · 选择 2 次 · 纠正 1 次')).toBeTruthy()
  expect(screen.getByText('多次一致 · 暂未使用')).toBeTruthy()
  call.mockResolvedValueOnce({ ...initial, revision: 6, enabled: false })
  click('关闭学习')
  await screen.findByText('已关闭')
  expect(changed()).toEqual([
    { action: 'enable', expected_revision: 4 }, { action: 'disable', expected_revision: 5 },
  ])
  expect(JSON.stringify(client.getQueriesData({}))).not.toContain('按主题分组')
  expect(client.getMutationCache().getAll()).toHaveLength(0)
})

it('从仅观察切换到主动使用，支持逐项暂停和恢复，控制动作不修改支持次数', async () => {
  await open()
  expect(screen.getByText('仅观察')).toBeTruthy()
  const active = { ...initial, auto_apply: true, revision: 6 }
  call.mockResolvedValueOnce(active)
  click('开启主动使用')
  await screen.findByText('主动使用')
  expect(screen.getByText('按需使用')).toBeTruthy()
  call.mockResolvedValueOnce({ ...active, revision: 7, items: [{ ...item, auto_paused: true }] })
  expect(screen.queryByText('暂停使用')).toBeNull()
  click('管理')
  click('暂停使用')
  await screen.findByText('已暂停使用')
  expect(screen.getByText(/来自 3 个独立任务/)).toBeTruthy()
  call.mockResolvedValueOnce({ ...active, revision: 8 })
  click('允许使用')
  await screen.findByText('按需使用')
  call.mockResolvedValueOnce({ ...initial, revision: 9 })
  click('切换为仅观察')
  await screen.findByText('仅观察')
  expect(changed()).toEqual([
    { action: 'auto_on', expected_revision: 5 },
    { action: 'pause_auto', item_id: 'item1', expected_revision: 6 },
    { action: 'allow_auto', item_id: 'item1', expected_revision: 7 },
    { action: 'auto_off', expected_revision: 8 },
  ])
})

it('区分本人明示与行为推断，忘记需要确认且作用于对应条目', async () => {
  const stated: PreferenceItem = { ...item, id: 'item2', scope: '写作', source: 'declared', value: '先给摘要' }
  await open({ ...initial, items: [item, stated] })
  const row = within(screen.getByRole('group', { name: '写作 · 组织方式' }))
  fireEvent.click(row.getByRole('button', { name: '管理' }))
  expect(row.queryByText('暂停使用')).toBeNull()
  expect(screen.getByText('你明确表达的偏好')).toBeTruthy()
  expect(screen.getByText('按需使用')).toBeTruthy()
  fireEvent.click(row.getByText('忘记'))
  click('取消')
  expect(changed()).toHaveLength(0)
  fireEvent.click(row.getByText('忘记'))
  call.mockResolvedValueOnce({ ...initial, revision: 6 })
  click('确认忘记')
  await screen.findByText('已忘记这项偏好')
  expect(screen.queryByText('先给摘要')).toBeNull()
  expect(screen.getByText('按主题分组')).toBeTruthy()
  expect(changed()).toEqual([{ action: 'forget', item_id: 'item2', expected_revision: 5 }])
})

it('停止清除值和支持次数，只在再次允许后重新学习', async () => {
  await open()
  click('管理')
  click('停止学习')
  call.mockResolvedValueOnce({ ...initial, revision: 6, items: [disabled] })
  click('清除并停止')
  await screen.findByText('已停止学习')
  expect(screen.queryByText('按主题分组')).toBeNull()
  expect(screen.queryByText('忘记')).toBeNull()
  expect(screen.queryByText(/独立任务/)).toBeNull()
  call.mockResolvedValueOnce({ ...initial, revision: 7, items: [] })
  click('管理')
  click('允许重新学习')
  await screen.findByText(/暂无日常偏好/)
  expect(changed()).toEqual([
    { action: 'stop', item_id: 'item1', expected_revision: 5 },
    { action: 'resume', item_id: 'item1', expected_revision: 6 },
  ])
})

it('版本冲突时移除陈旧记录，重新拉取而不重放变更', async () => {
  await open()
  call.mockRejectedValueOnce(new Error('不能回显的错误详情'))
  click('关闭学习')
  await screen.findByText(/无法确认更改/)
  expect(screen.queryByText(/不能回显/)).toBeNull()
  expect(screen.queryByText('按主题分组')).toBeNull()
  call.mockResolvedValueOnce({ ...initial, revision: 8, items: [{ ...item, state: 'paused' }] })
  click('重新加载')
  await screen.findByText('已暂停')
  expect(changed()).toHaveLength(1)
})

it('按需查看独立选择，撤回误记后按返回快照更新支持次数', async () => {
  const client = await open()
  click('管理')
  expect(call.mock.calls.some(([method]) => method === 'preference.evidence')).toBe(false)
  call.mockResolvedValueOnce({
    item_id: item.id, revision: 5,
    events: [
      { position: 1, at: 1730123456, kind: 'choose', selected: 2, option_count: 3, value: item.value, supporting: true },
      { position: 2, at: 1730000000, kind: 'correct', value: '按周归档', supporting: false },
    ],
  })
  click('查看学习记录')
  const history = await screen.findByRole('region', { name: '学习记录' })
  expect(call).toHaveBeenCalledWith('preference.evidence', { item_id: item.id, expected_revision: 5 })
  expect(within(history).getByText(/选择第 2 项（共 3 项）/)).toBeTruthy()
  expect(within(history).getByText(/纠正 · 按周归档/)).toBeTruthy()
  expect(JSON.stringify(client.getQueriesData({}))).not.toContain('按周归档')
  const [latest, previous] = within(history).getAllByText('撤回这条')
  fireEvent.click(previous)
  click('取消')
  expect(changed()).toHaveLength(0)
  fireEvent.click(latest)
  call.mockResolvedValueOnce({
    ...initial, revision: 6, items: [{ ...item, support: 2, choices: 1, state: 'observing' }],
  })
  click('确认撤回')
  await screen.findByText('已撤回这条学习记录，原对话保留')
  expect(screen.getByText('观察中')).toBeTruthy()
  expect(screen.getByText(/来自 2 个独立任务/)).toBeTruthy()
  expect(screen.queryByText(/按周归档/)).toBeNull()
  expect(changed()).toEqual([
    { action: 'withdraw', evidence_position: 1, item_id: item.id, expected_revision: 5 },
  ])
})

it('不展示其他条目或其他版本的学习记录', async () => {
  await open()
  click('管理')
  call.mockResolvedValueOnce({
    item_id: item.id, revision: 6, events: [{ position: 1, value: '过期记录' }],
  })
  click('查看学习记录')
  await screen.findByText(/学习记录可能已更新/)
  expect(screen.queryByText(/过期记录/)).toBeNull()
  expect(changed()).toHaveLength(0)
})

it('每条默认只有管理入口，展开另一项时收起原项和明细', async () => {
  const other: PreferenceItem = { ...item, id: 'other', scope: '周报', source: 'declared' }
  await open({ ...initial, items: [item, other] })
  const first = within(screen.getByRole('group', { name: '整理材料 · 组织方式' }))
  const second = within(screen.getByRole('group', { name: '周报 · 组织方式' }))
  for (const row of [first, second]) {
    expect(row.getAllByRole('button')).toHaveLength(1)
    expect(row.getByRole('button', { name: '管理' }).getAttribute('aria-expanded')).toBe('false')
  }
  fireEvent.click(first.getByRole('button', { name: '管理' }))
  expect(first.getByRole('button', { name: '收起' }).getAttribute('aria-expanded')).toBe('true')
  expect(first.queryByText('暂停使用')).toBeNull()
  call.mockResolvedValueOnce({
    item_id: item.id, revision: 5,
    events: [{ position: 1, at: 1730123456, kind: 'correct', value: '分段说明', supporting: false }],
  })
  click('查看学习记录')
  await screen.findByText(/纠正 · 分段说明/)
  fireEvent.click(second.getByRole('button', { name: '管理' }))
  expect(first.getAllByRole('button')).toHaveLength(1)
  expect(screen.queryByText(/分段说明/)).toBeNull()
  expect(screen.queryByText('查看学习记录')).toBeNull()
  expect(changed()).toHaveLength(0)
})

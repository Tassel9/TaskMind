// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import SettingsPage from '../pages/SettingsPage'
import ContextBudgetSettings from './ContextBudgetSettings'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

afterEach(() => {
  cleanup()
  call.mockReset()
})

const initial = { mode: 'watermark', source: 'default', trace: true, revision: 0 }

function open() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><ContextBudgetSettings /></QueryClientProvider>)
}

it('展示八种策略，显式保存后显示下一次运行所用策略', async () => {
  call.mockResolvedValueOnce(initial)
  open()
  const select = await screen.findByRole('combobox', { name: '分配策略' }) as HTMLSelectElement
  expect(select.value).toBe('watermark')
  expect(screen.getAllByRole('option')).toHaveLength(8)
  const save = screen.getByRole('button', { name: '保存策略' }) as HTMLButtonElement
  expect(save.disabled).toBe(true)
  fireEvent.change(select, { target: { value: 'ema' } })
  expect(screen.getByText('高低水位 · watermark')).toBeTruthy()
  expect(call.mock.calls).toEqual([['contextBudget.get', {}]])
  call.mockResolvedValueOnce({ ...initial, mode: 'ema', revision: 1, source: 'desktop' })
  fireEvent.click(save)
  expect(await screen.findByText('移动平均校准 · ema', { selector: 'dd' })).toBeTruthy()
  expect(call).toHaveBeenCalledWith('contextBudget.update', { mode: 'ema', expected_revision: 0 })
  expect(save.disabled).toBe(true)
  expect(screen.getByRole('status').textContent).toContain('已保存。从下一次运行生效')
})

it('显式环境配置优先，追踪关闭时清楚说明', async () => {
  call.mockResolvedValueOnce({ ...initial, mode: 'base', source: 'environment', trace: false })
  open()
  const select = await screen.findByRole('combobox') as HTMLSelectElement
  expect(select.disabled).toBe(true)
  expect(select.value).toBe('base')
  expect(screen.getByText('启动环境已关闭分配记录')).toBeTruthy()
  expect(screen.getByText('CONTEXT_BUDGET_MODE')).toBeTruthy()
  expect((screen.getByRole('button', { name: '保存策略' }) as HTMLButtonElement).disabled).toBe(true)
})

it('写入冲突后拉取实际生效的设置', async () => {
  call.mockResolvedValueOnce(initial).mockRejectedValueOnce(new Error('冲突'))
    .mockResolvedValueOnce({ ...initial, source: 'desktop', revision: 1, mode: 'base' })
  open()
  const select = await screen.findByRole('combobox') as HTMLSelectElement
  fireEvent.change(select, { target: { value: 'dynamic' } })
  fireEvent.click(screen.getByRole('button', { name: '保存策略' }))
  await screen.findByRole('alert')
  await waitFor(() => expect(select.value).toBe('base'))
  expect(call).toHaveBeenCalledTimes(3)
})

it('未认证时隐藏设置并提供重试', async () => {
  call.mockRejectedValueOnce(new Error('拒绝')).mockResolvedValueOnce(initial)
  open()
  await screen.findByRole('alert')
  expect(screen.queryByRole('combobox')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: '重试' }))
  expect(await screen.findByRole('combobox')).toBeTruthy()
})

it('在高级设置中展开上下文，通用页不请求此配置', async () => {
  call.mockImplementation(async (name: string) => {
    if (name === 'contextBudget.get') return initial
    if (name === 'subagent.list') return { enabled: false, source: 'default', jobs: [] }
    if (name === 'system.info') return { provider: 'test', model: 'local' }
    return null
  })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><SettingsPage /></QueryClientProvider>)
  expect(screen.queryByText('工具结果预算')).toBeNull()
  expect(call).not.toHaveBeenCalledWith('contextBudget.get', {})
  fireEvent.click(screen.getByRole('button', { name: '高级' }))
  fireEvent.click(screen.getByText('上下文', { selector: 'summary' }))
  const select = await screen.findByRole('combobox', { name: '分配策略' }) as HTMLSelectElement
  expect(select.value).toBe('watermark')
  expect(screen.getByText('桌面默认')).toBeTruthy()
})

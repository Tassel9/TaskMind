// @vitest-environment happy-dom

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { RunStatus } from '../api/types'
import RunDetailPage from './RunDetailPage'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

afterEach(() => {
  cleanup()
  call.mockReset()
})

function showRun(status: RunStatus, child?: RunStatus) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const run = { id: 'original', conversation_id: 'conversation', user_message: '测试任务', status }
  const next = { ...run, id: 'next', status: child ?? 'running', recovered_from_run_id: run.id }
  const onOpenRun = vi.fn()
  const onOpenConversation = vi.fn()
  let resolve: () => void = () => {}
  call.mockImplementation(async (method: string) => {
    switch (method) {
      case 'run.list': return { runs: child ? [run, next] : [run] }
      case 'run.get': return { run }
      case 'trace.get': return { run, events: [] }
      case 'computer.latest_observation': return { observation: null }
      case 'artifact.list': return { artifacts: [] }
      case 'run.recover': return new Promise((done) => { resolve = () => done({ run: next }) })
      case 'run.cancel': return { run: { ...run, status: 'cancelled' } }
      default: throw new Error(method)
    }
  })
  render(
    <QueryClientProvider client={client}>
      <RunDetailPage runId={run.id} onBack={() => {}} onOpenConversation={onOpenConversation} onOpenRun={onOpenRun} />
    </QueryClientProvider>,
  )
  return { onOpenRun, onOpenConversation, complete: () => resolve() }
}

describe('执行详情', () => {
  it('中断后提交一次恢复，等待返回时阻止重复提交，返回后可打开新执行', async () => {
    const { complete, onOpenRun } = showRun('interrupted')
    fireEvent.click(await screen.findByRole('button', { name: '从断点继续' }))
    const pending = await screen.findByRole('button', { name: '正在恢复…' })
    expect((pending as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(pending)
    expect(call.mock.calls.filter(([method]) => method === 'run.recover')).toEqual([
      ['run.recover', { run_id: 'original' }, { timeoutMs: 0 }],
    ])
    complete()
    fireEvent.click(await screen.findByRole('button', { name: /查看续接记录/ }))
    expect(onOpenRun).toHaveBeenCalledWith('next')
    expect(screen.queryByText('从断点继续')).toBeNull()
  })

  it('重新打开历史会带回续接关系，避免重复恢复', async () => {
    showRun('interrupted', 'completed')
    await screen.findByRole('button', { name: /查看续接记录/ })
    expect(screen.queryByText('从断点继续')).toBeNull()
  })

  it('续接失败后可以重试原断点', async () => {
    showRun('interrupted', 'failed')
    await screen.findByRole('button', { name: '从断点继续' })
    expect(screen.queryByText(/查看续接记录/)).toBeNull()
  })

  it('失败的执行可回到会话，不能恢复断点', async () => {
    const { onOpenConversation } = showRun('failed')
    fireEvent.click(await screen.findByRole('button', { name: '回到会话' }))
    expect(onOpenConversation).toHaveBeenCalledWith('conversation')
    expect(screen.queryByText('从断点继续')).toBeNull()
  })

  it('运行中取消要经过二次确认', async () => {
    showRun('running')
    fireEvent.click(await screen.findByRole('button', { name: '取消运行' }))
    const dialog = await screen.findByRole('dialog')
    expect(call).not.toHaveBeenCalledWith('run.cancel', expect.anything())
    fireEvent.click(within(dialog).getByRole('button', { name: '取消运行' }))
    await waitFor(() => expect(call).toHaveBeenCalledWith('run.cancel', { run_id: 'original' }))
  })
})

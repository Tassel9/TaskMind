// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { CollaborationProgress, CollaborationSettings } from './Collaboration'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))
afterEach(() => { cleanup(); call.mockReset() })

const snapshot = { enabled: true, source: 'default', full: false, jobs: [] }
const job = { job_id: 'j1', task: '原始输入', role: 'draft', mode: 'write',
  parent_run_id: 'r1', status: 'completed', output: '起草的文稿' }
function mount(node: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}>{node}</QueryClientProvider>)
}

it('仅展示当前回复的协作内容，完成时折叠，不再发起新的对话', async () => {
  call.mockResolvedValue({ ...snapshot, jobs: [job,
    { ...job, job_id: 'j2', role: 'review', output: '独立意见' },
    { ...job, job_id: 'j3', parent_run_id: 'old', output: '其他回复' }] })
  mount(<CollaborationProgress id="c1" runId="r1" running={false} />)
  const progress = await screen.findByRole('button', {name: '协作完成 · 2/2'})
  expect(screen.queryByText('起草的文稿')).toBeNull()
  fireEvent.click(progress)
  expect(screen.getByText('独立意见')).toBeTruthy()
  expect(screen.queryByText('其他回复')).toBeNull()
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(call.mock.calls).toEqual([['subagent.list', {conversation_id: 'c1', parent_run_id: 'r1'}]])
})

it('执行中在当前任务内取消一个子任务，待回执后刷新状态', async () => {
  let stopped = false
  call.mockImplementation(async name => {
    if (name === 'subagent.cancel') stopped = true
    return { ...snapshot, jobs: [{ ...job, status: stopped ? 'cancelled' : 'running', output: null }] }
  })
  mount(<CollaborationProgress id="c1" runId="r1" running />)
  fireEvent.click(await screen.findByText('起草'))
  fireEvent.click(await screen.findByText('取消子任务'))
  await screen.findByText('已取消')
  expect(call).toHaveBeenCalledWith('subagent.cancel', { conversation_id: 'c1', job_id: 'j1' })
  expect(call.mock.calls.some(([name]) => name === 'run.cancel')).toBe(false)
})

it('常规回答没有协作区域或专用入口', async () => {
  call.mockResolvedValue(snapshot)
  const view = mount(<CollaborationProgress id="c1" runId="r1" running={false} />)
  await waitFor(() => expect(call).toHaveBeenCalledOnce())
  expect(view.container.childElementCount).toBe(0)
})

it('高级选项区分按需、自主委派与关闭，选择后明确保存', async () => {
  let state = snapshot
  call.mockImplementation(async (name, args) => {
    if (name === 'subagent.configure') state = { ...snapshot, ...args, source: 'desktop' }
    return state
  })
  mount(<CollaborationSettings />)
  const select = await screen.findByLabelText('任务分工') as HTMLSelectElement
  expect(select.value).toBe('auto')
  fireEvent.change(select, {target: {value: 'full'}})
  expect(call).toHaveBeenCalledOnce()
  fireEvent.click(screen.getByText('保存'))
  await waitFor(() => expect(screen.queryByText('保存')).toBeNull())
  expect(call).toHaveBeenCalledWith('subagent.configure', {enabled: true, full: true})
  fireEvent.change(select, {target: {value: 'off'}})
  fireEvent.click(screen.getByText('关闭并取消未完成的子任务'))
  await waitFor(() => expect(state.enabled).toBe(false))
  expect(state.full).toBe(false)
})

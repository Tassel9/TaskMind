// @vitest-environment happy-dom
/** 在 RPC 边界使用假数据，覆盖侧栏、聊天和执行历史共享的真实状态。 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import App from './App'
import { useEventsStore } from './stores/events'
import { useToastsStore } from './stores/toasts'

const call = vi.hoisted(() => vi.fn())
vi.mock('./rpc', () => ({
  rpcClient: {
    call, on: () => () => {}, setStatusListener: () => () => {},
    connect: () => {}, disconnect: () => {},
  },
}))

afterEach(() => {
  cleanup()
  call.mockReset()
  useEventsStore.setState({ connected: false, runStatuses: {}, eventsByRun: {}, verifications: {} })
  useToastsStore.setState({ toasts: [] })
})

function button(name: string): HTMLElement {
  return screen.getByRole('button', { name })
}

function draft(): HTMLTextAreaElement {
  return screen.getByLabelText('消息输入框') as HTMLTextAreaElement
}

function removeConversation(): void {
  fireEvent.click(button('更多操作'))
  fireEvent.click(screen.getByRole('menuitem', { name: '删除' }))
  fireEvent.click(button('删除'))
}

async function showWorkspace() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const conversation = { id: 'conv-1', title: '订单排查', updated_at: '2026-10-01' }
  const run = {
    id: 'r1', conversation_id: conversation.id, created_at: '2026-10-02', status: 'completed',
    user_message: '查看日志中的失败原因', mode: 'normal',
  }
  const data = { fail: false, deleted: false, pending: false }
  call.mockImplementation(async (method: string, params: { title?: string }) => {
    switch (method) {
      case 'conversation.list': return { conversations: data.deleted ? [] : [conversation] }
      case 'conversation.get': return { conversation, messages: [{ role: 'user', content: run.user_message }] }
      case 'conversation.rename':
        if (data.fail) throw new Error('连接中断')
        conversation.title = params.title!
        return { conversation: { ...conversation } }
      case 'conversation.delete':
        if (data.fail) throw new Error('请求被拒绝')
        data.deleted = true
        return { deleted: true }
      case 'run.list': return { runs: data.deleted ? [] : [run] }
      case 'run.get': return { run }
      case 'trace.get': return { run, events: [], usage: null }
      case 'task.list': return { tasks: [] }
      case 'artifact.list': return { artifacts: [] }
      case 'approval.list': return { approvals: data.pending ? [{ id: 'a1', run_id: run.id }] : [] }
      case 'computer.status': return { available: true, lease: null }
      case 'computer.latest_observation': return { observation: null }
      default: throw new Error(method)
    }
  })
  useEventsStore.setState({ connected: true })
  render(<QueryClientProvider client={client}><App /></QueryClientProvider>)
  await screen.findByText(conversation.title)
  return { client, data }
}

describe('工作区与页面切换', () => {
  it('首页不自动选历史，切换页面可继续编辑原草稿，每个会话的输入彼此独立', async () => {
    await showWorkspace()
    fireEvent.change(draft(), { target: { value: '未发送的新任务' } })
    fireEvent.click(screen.getByText('订单排查'))
    await waitFor(() => expect(draft().disabled).toBe(false))
    expect(draft().value).toBe('')
    fireEvent.change(draft(), { target: { value: '补充超时条件' } })
    fireEvent.click(button('交付物'))
    fireEvent.click(button('返回工作区'))
    expect(draft().value).toBe('补充超时条件')
    fireEvent.click(button('新建任务'))
    expect(draft().value).toBe('未发送的新任务')
    expect(call.mock.calls.some(([method]) => method === 'conversation.create')).toBe(false)
  })

  it('执行历史进入详情后能回到对应会话，侧栏可整体收起和展开', async () => {
    await showWorkspace()
    fireEvent.click(button('执行历史'))
    fireEvent.click(button('收起侧栏'))
    expect(screen.queryByRole('complementary', { name: '工作区侧栏' })).toBeNull()
    fireEvent.click(button('展开侧栏'))
    fireEvent.click(await screen.findByText('查看日志中的失败原因'))
    fireEvent.click(await screen.findByRole('button', { name: '回到会话' }))
    expect(await screen.findByText('查看日志中的失败原因')).toBeTruthy()
    expect(screen.getByRole('button', { name: /订单排查/ }).getAttribute('aria-current')).toBe('true')
  })

  it('折叠侧栏时仍可发现待审批和断线，恢复连接后刷新记录', async () => {
    const { client, data } = await showWorkspace()
    data.pending = true
    fireEvent.click(button('收起侧栏'))
    await act(() => client.invalidateQueries({ queryKey: ['sidebar-approvals'] }))
    expect(await screen.findByRole('button', { name: /待审批 1/ })).toBeTruthy()
    act(() => useEventsStore.setState({ connected: false }))
    expect(screen.getByText(/正在重连/)).toBeTruthy()
    const count = () => call.mock.calls.filter(([method]) => method === 'conversation.list').length
    const before = count()
    act(() => useEventsStore.setState({ connected: true }))
    await waitFor(() => expect(count()).toBeGreaterThan(before))
    expect(screen.queryByText(/正在重连/)).toBeNull()
  })

  it('删除失败保留会话和草稿，成功后返回新任务', async () => {
    const { data } = await showWorkspace()
    fireEvent.click(screen.getByText('订单排查'))
    await waitFor(() => expect(draft().disabled).toBe(false))
    fireEvent.change(draft(), { target: { value: '尚未发送的内容' } })
    data.fail = true
    removeConversation()
    expect(await screen.findByText(/删除会话失败/)).toBeTruthy()
    expect(draft().value).toBe('尚未发送的内容')
    data.fail = false
    removeConversation()
    await screen.findByText('暂无最近会话')
    expect(draft().value).toBe('')
    expect(screen.queryByText('订单排查')).toBeNull()
  })

  it('在执行详情中删除所属会话后退出详情，刷新执行历史', async () => {
    await showWorkspace()
    fireEvent.click(button('执行历史'))
    fireEvent.click(await screen.findByText('查看日志中的失败原因'))
    await screen.findByRole('button', { name: '回到会话' })
    removeConversation()
    await screen.findByText('暂无执行记录')
    expect(screen.queryByRole('button', { name: '回到会话' })).toBeNull()
  })

  it('重命名失败保留原标题，成功后刷新侧栏', async () => {
    const { data } = await showWorkspace()
    const rename = () => {
      fireEvent.click(button('更多操作'))
      fireEvent.click(screen.getByRole('menuitem', { name: '重命名' }))
      const editor = screen.getByLabelText('编辑会话标题')
      fireEvent.change(editor, { target: { value: '更新后的标题' } })
      fireEvent.keyDown(editor, { key: 'Enter' })
    }
    data.fail = true
    rename()
    expect(await screen.findByText(/重命名失败/)).toBeTruthy()
    expect(screen.getByText('订单排查')).toBeTruthy()
    data.fail = false
    rename()
    expect(await screen.findByText('更新后的标题')).toBeTruthy()
  })
})

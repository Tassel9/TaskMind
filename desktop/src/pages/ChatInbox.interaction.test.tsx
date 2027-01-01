// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import type { ChatInbox, InboxAction, InboxItem } from '../api/conversations'
import type { AgentEvent, Message } from '../api/types'
import { RpcError, RpcErrorCode } from '../rpc/errors'
import { useBusyEnter } from '../stores/busyEnter'
import { useEventsStore } from '../stores/events'
import ChatPage from './ChatPage'
import SettingsPage from './SettingsPage'
import type { Drafts } from './useChatSubmission'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  call.mockReset()
  useEventsStore.setState({ connected: false, eventsByRun: {}, runStatuses: {} })
  useBusyEnter.getState().select('followup')
})

const row = (id: string, content: string): InboxItem => ({ id, content, mode: 'normal' })
const button = (name: string) => screen.getByRole('button', { name }) as HTMLButtonElement
const input = () => screen.getByLabelText('消息输入框') as HTMLTextAreaElement
const type = (value: string) => fireEvent.change(input(), { target: { value } })
const enter = (options = {}) => fireEvent.keyDown(input(), { key: 'Enter', ...options })

async function open(initial: Partial<ChatInbox> = {}) {
  vi.stubGlobal('taskmind', { platform: 'win32' })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const empty: ChatInbox = { revision: 0, paused: false, run_id: null, automatic: false, queue: [], active: [], steering: [] }
  const state = {
    inbox: { ...empty, run_id: 'r1', ...initial },
    messages: [] as Message[],
    actions: [] as InboxAction[],
    failure: undefined as Error | undefined,
    sendFailure: undefined as Error | undefined,
    userMessage: '',
  }
  const update = (patch: Partial<ChatInbox>) => {
    state.inbox = { ...state.inbox, ...patch, revision: state.inbox.revision + 1 }
    return state.inbox
  }
  function handle(action: InboxAction) {
    const { queue, steering } = state.inbox
    if (action.action === 'list') return state.inbox
    state.actions.push(action)
    if (state.failure) throw state.failure
    switch (action.action) {
      case 'enqueue': {
        const item = { ...row(action.item_id, action.content), verified: !!action.delivery_requirement }
        return action.delivery === 'steer'
          ? update({ steering: [...steering, item] })
          : update({ queue: [...queue, item], paused: false })
      }
      case 'edit': return update({ queue: queue.map(item =>
        item.id === action.item_id ? row(item.id, action.content) : item) })
      case 'remove': return update({ queue: queue.filter(item => item.id !== action.item_id) })
      case 'steer': return update({
        queue: queue.filter(item => item.id !== action.item_id),
        steering: [...steering, ...queue.filter(item => item.id === action.item_id)],
      })
      case 'steer_all': return update({ queue: [], steering: [...steering, ...queue] })
      case 'resume': return update({ paused: false })
    }
  }
  call.mockImplementation(async (method: string, params: InboxAction & { conversation_id: string }) => {
    const current = params?.conversation_id === 'c1'
    const runId = state.inbox.run_id
    switch (method) {
      case 'conversation.get': return { conversation: { id: params.conversation_id }, messages: current ? state.messages : [] }
      case 'conversation.inbox': return current ? handle(params) : empty
      case 'conversation.send':
        if (state.sendFailure) throw state.sendFailure
        return new Promise(() => {})
      case 'task.list': return { tasks: [] }
      case 'artifact.list': return { artifacts: [] }
      case 'approval.list': return { approvals: [] }
      case 'subagent.list': return { jobs: [] }
      case 'system.info': return {}
      case 'run.list': return { runs: !current || !runId && !state.messages.length ? [] : [{
        id: runId ?? 'r2', conversation_id: 'c1', status: runId ? 'running' : 'completed',
        created_at: runId === 'r1' ? '2026-01-01' : '2026-01-02', mode: 'normal', user_message: state.userMessage,
      }] }
      default: throw new Error(method)
    }
  })
  function Workspace({ id }: { id: string }) {
    const [drafts, setDrafts] = useState<Drafts>({})
    return <QueryClientProvider client={client}>
      {id === 'settings' ? <SettingsPage /> :
        <ChatPage selectedId={id} drafts={drafts} setDrafts={setDrafts}
          onOpenRun={vi.fn()} onNavigate={vi.fn()} onConversationChange={vi.fn()} onNewConversation={vi.fn()}
          conversationSidebarOpen onToggleConversationSidebar={vi.fn()} />}
    </QueryClientProvider>
  }
  const { rerender } = render(<Workspace id="c1" />)
  if (state.inbox.run_id) await screen.findByRole('button', { name: '暂停' })
  await waitFor(() => expect(input().disabled).toBe(false))
  return {
    state,
    switchTo: (id: string) => rerender(<Workspace id={id} />),
    sync: (patch: Partial<ChatInbox>) => act(async () => {
      update(patch)
      await client.invalidateQueries({ queryKey: ['chat-inbox', 'c1'] })
    }),
  }
}

it('完全控制需要确认，只随手动发送提交，切换会话后重置', async () => {
  useEventsStore.setState({ connected: true })
  const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValue(true)
  vi.stubGlobal('confirm', confirm)
  const { switchTo } = await open({ run_id: null })
  const picker = () => screen.getByLabelText('权限模式') as HTMLSelectElement
  const change = (value: string) => fireEvent.change(picker(), { target: { value } })
  expect(picker().value).toBe('standard')
  change('full')
  expect(picker().value).toBe('standard')
  change('full')
  expect(picker().value).toBe('full')
  change('standard')
  expect(confirm).toHaveBeenCalledTimes(2)
  change('full')
  type('读取工作区')
  enter()
  await waitFor(() => expect(call.mock.calls.some(([method, args]) =>
    method === 'conversation.send' && args.full_control === true)).toBe(true))
  switchTo('c2')
  await waitFor(() => expect(picker().value).toBe('standard'))
})

it('首条消息的长请求仍未返回时，Enter 排队、Ctrl+Enter 插话，中文候选和换行不提交', async () => {
  const { state } = await open({ run_id: null })
  type('第一轮')
  enter()
  await waitFor(() => expect(input().disabled).toBe(true))
  state.inbox = { ...state.inbox, run_id: 'r1' }
  act(() => useEventsStore.setState({
    eventsByRun: { r1: [{ run_id: 'r1', conversation_id: 'c1', type: 'agent_started', event_time: '2026-01-01' } as AgentEvent] },
    runStatuses: { r1: 'running' },
  }))
  await screen.findByRole('button', { name: '暂停' })
  type('下一轮')
  enter({ isComposing: true, keyCode: 229 })
  enter({ shiftKey: true })
  expect(state.actions).toHaveLength(0)
  enter()
  enter()
  await screen.findByText('下一轮')
  await waitFor(() => expect(input().value).toBe(''))
  type('更正本轮')
  enter({ ctrlKey: true })
  await screen.findByText('等待插话')
  expect(state.actions).toMatchObject([
    { action: 'enqueue', item_id: expect.any(String), run_id: 'r1', content: '下一轮', delivery: 'followup' },
    { action: 'enqueue', item_id: expect.any(String), run_id: 'r1', content: '更正本轮', delivery: 'steer' },
  ])
  expect(call.mock.calls.filter(([method]) => method === 'conversation.send')).toHaveLength(1)
})

it('设置互换 Enter 和快捷键后，主按钮插话，Cmd+Enter 排队，空输入时全部插话', async () => {
  const { state, switchTo } = await open()
  switchTo('settings')
  fireEvent.click(button('插话发送'))
  expect(localStorage.getItem('taskmind.busyEnter')).toBe('steer')
  switchTo('c1')
  await screen.findByRole('button', { name: '暂停' })
  type('立即补充')
  fireEvent.click(button('插话发送'))
  await screen.findByText('等待插话')
  type('排队一')
  enter({ metaKey: true })
  await screen.findByText('排队一')
  type('排队二')
  enter({ ctrlKey: true })
  await screen.findByText('2 条排队消息')
  await waitFor(() => expect(input().value).toBe(''))
  enter({ metaKey: true })
  await waitFor(() => expect(screen.getAllByText('等待插话')).toHaveLength(3))
  expect(state.actions.at(-1)).toMatchObject({ action: 'steer_all', run_id: 'r1' })
})

it('折叠多条消息，逐条编辑、删除，按指定 ID 转为本轮插话', async () => {
  const { state } = await open({ queue: [row('a', '先处理'), row('b', '再处理')] })
  expect(screen.queryByText('先处理')).toBeNull()
  fireEvent.click(button('2 条排队消息'))
  fireEvent.click(screen.getAllByRole('button', { name: '编辑排队消息' })[0])
  fireEvent.change(screen.getByRole('textbox', { name: '编辑排队消息' }), { target: { value: '改好' } })
  fireEvent.click(button('保存排队消息'))
  await screen.findByText('改好')
  fireEvent.click(screen.getAllByRole('button', { name: '删除排队消息' })[1])
  await waitFor(() => expect(screen.queryByText('再处理')).toBeNull())
  fireEvent.click(button('将排队消息插话发送'))
  await screen.findByText('等待插话')
  expect(state.actions).toMatchObject([
    { action: 'edit', item_id: 'a', content: '改好' }, { action: 'remove', item_id: 'b' },
    { action: 'steer', run_id: 'r1', item_id: 'a' },
  ])
})

it.each(['queue', 'steering'])('暂停的 %s 重连后可恢复，切换会话时队列和草稿彼此独立', async kind => {
  const { state, switchTo } = await open({ run_id: null, paused: true, [kind]: [row('a', '保留消息')] })
  type('待发草稿')
  switchTo('c2')
  expect(screen.queryByText('保留消息')).toBeNull()
  expect(input().value).toBe('')
  switchTo('c1')
  expect(input().value).toBe('待发草稿')
  expect(screen.getByText('保留消息')).toBeTruthy()
  type('')
  act(() => useEventsStore.setState({ connected: true }))
  fireEvent.click(await screen.findByRole('button', { name: '继续发送队列' }))
  await waitFor(() => expect(state.actions).toMatchObject([{ action: 'resume' }]))
})

it('自动取走编辑中的消息时保留未保存的文字，运行结束后刷新正式历史', async () => {
  const { state, sync } = await open({ queue: [row('a', '任务一')] })
  type('待发')
  fireEvent.click(button('编辑排队消息'))
  fireEvent.change(screen.getByRole('textbox', { name: '编辑排队消息' }), { target: { value: '还在改' } })
  state.userMessage = '任务一'
  await sync({ run_id: 'r2', automatic: true, queue: [], active: [row('a', '任务一')] })
  await waitFor(() => expect(input().value).toBe('待发\n\n还在改'))
  await screen.findByText('任务一')
  state.messages = [{ role: 'user', content: '任务一' }, { role: 'assistant', content: '已完成' }]
  await sync({ run_id: null, active: [] })
  await screen.findByText('已完成')
  expect(screen.getAllByText('任务一')).toHaveLength(1)
})

it('入队回执丢失时保留原文，原样重试复用消息 ID', async () => {
  const { state } = await open()
  state.failure = new RpcError(RpcErrorCode.NotConnected, '回执丢失')
  type('检查日志')
  enter()
  await screen.findByText('回执丢失')
  expect(input().value).toBe('检查日志')
  state.failure = undefined
  fireEvent.click(button('排队发送'))
  await waitFor(() => expect(input().value).toBe(''))
  expect(state.actions).toHaveLength(2)
  expect(state.actions[0]).toEqual(state.actions[1])
})

it.each(['running', 'history', 'edited'])('长请求断开后核对原输入，不把重试变为新任务 %s', async source => {
  const { state } = await open({ run_id: null })
  state.sendFailure = new RpcError(RpcErrorCode.NotConnected, '回执丢失')
  type('原始消息')
  enter()
  await screen.findByText('回执丢失')
  await waitFor(() => expect(input().disabled).toBe(false))
  if (source === 'edited') type('新写的内容')
  if (source === 'history') state.messages = [{ role: 'user', content: '原始消息' }]
  else {
    state.inbox = { ...state.inbox, run_id: 'r1' }
    state.userMessage = '原始消息'
  }
  act(() => useEventsStore.setState({ connected: true }))
  await screen.findByText('原始消息')
  await waitFor(() => expect(input().value).toBe(source === 'edited' ? '新写的内容' : ''))
  if (source !== 'edited') enter()
  expect(state.actions).toHaveLength(0)
  expect(call.mock.calls.filter(([method]) => method === 'conversation.send')).toHaveLength(1)
})

it('重新进入规划运行，插话沿用运行模式，异模式排队项禁用提升', async () => {
  const { state } = await open({ mode: 'plan', queue: [row('a', '普通任务')] })
  await screen.findByDisplayValue('规划')
  expect(button('将排队消息插话发送').disabled).toBe(true)
  enter({ ctrlKey: true })
  expect(state.actions).toHaveLength(0)
  type('加入预计时间')
  enter({ ctrlKey: true })
  await waitFor(() => expect(state.actions).toMatchObject([{ action: 'enqueue', delivery: 'steer', mode: 'plan' }]))
})

it('插话交付时保留上一段已公开回复，并按原有顺序展示', async () => {
  const { sync } = await open()
  await sync({ active: [{ ...row('a', '换成两人'), before: '先按一人计算。' }, row('b', '比较往返费用')] })
  const first = await screen.findByText('先按一人计算。')
  expect(first.compareDocumentPosition(screen.getByText('换成两人')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(screen.getByText('换成两人').compareDocumentPosition(screen.getByText('比较往返费用')) &
    Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
})

it('排队保留文件核验要求，已授权的消息不能转插话', async () => {
  const { state } = await open()
  type('请汇总 sales.csv 的 amount 列，按“合计=整数”格式在根目录新建 report.md，并发布该文件。')
  enter()
  expect(state.actions).toHaveLength(0)
  fireEvent.click(button('授权读取并发送'))
  await screen.findByText(/交付核验 ·/)
  expect(state.actions[0]).toMatchObject({
    delivery: 'followup', delivery_requirement: { path: 'report.md', csv_sum: { path: 'sales.csv', column: 'amount' } },
  })
  expect(button('将排队消息插话发送').disabled).toBe(true)
  enter({ ctrlKey: true })
  expect(state.actions).toHaveLength(1)
})

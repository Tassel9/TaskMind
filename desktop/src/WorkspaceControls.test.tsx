// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import App from './App'
import { useEventsStore } from './stores/events'
import { useToastsStore } from './stores/toasts'
import { modelKey, readModel } from './api/chatModel'

const call = vi.hoisted(() => vi.fn())
vi.mock('./rpc', () => ({
  rpcClient: { call, on: () => () => {}, setStatusListener: () => () => {}, connect: vi.fn(), disconnect: vi.fn() },
}))

const home = 'D:\\work'
const other = 'D:\\研究'
const paths = [other, 'D:\\一组\\报告', 'D:\\二组\\报告', 'D:\\归档']
const cloud = { provider: 'deepseek', model: 'deepseek-flash' }
const local = { provider: 'local-qwen4', model: 'qwen4:35b-a3b-q3' }
const choices = { default: cloud, options: [
  { ...cloud, efforts: ['off', 'low', 'high', 'max'] }, { ...local, efforts: ['off', 'low', 'high'] },
] }
let root = home
const click = (name: string | RegExp) => fireEvent.click(screen.getByRole('button', { name }))
const draft = () => screen.getByLabelText('消息输入框') as HTMLTextAreaElement
const type = (text: string) => fireEvent.change(draft(), { target: { value: text } })

beforeEach(async () => {
  root = home
  vi.stubGlobal('taskmind', {
    platform: 'win32', pickWorkspaceDirectory: async () => other,
    openWorkspaceDirectory: vi.fn(async () => true), notify: vi.fn(),
  })
  call.mockImplementation(async (method, params) => {
    switch (method) {
      case 'workspace.get': return { root, default: home, recent: paths, switchable: true, live_switch: true }
      case 'workspace.switch':
        root = params.path
        return { switching: false, root, default: home, recent: [other], switchable: true, live_switch: true }
      case 'model_settings.options':
        return params.model ? { ...choices, custom: { ...params, efforts: [] } } : choices
      case 'extension.commands': return {
        skills: [{ name: 'trip', description: '旅行规划', scope: 'project' }],
        tools: [{ name: 'mcp__rail__search', server: 'rail', description: '查询车次', permission: 'allowed' }],
        mcp_error: false,
      }
      case 'extension.list': return { skills: [], skill_diagnostics: [], mcp: { config_path: 'mcp.json', servers: [] } }
      case 'conversation.create': return { conversation: { id: 'c1', title: '出行' } }
      case 'conversation.send': return new Promise(() => {})
      case 'conversation.get': return { conversation: { id: 'c1', title: '出行' }, messages: [] }
      case 'conversation.list': return { conversations: [{ id: root, title: root === home ? '原来会话' : '另一个会话' }] }
      case 'conversation.inbox': return { queue: [], active: [], steering: [], paused: false, revision: 1, run_id: null }
      case 'run.list': return { runs: [] }
      case 'task.list': return { tasks: [] }
      case 'artifact.list': return { artifacts: [] }
      case 'approval.list': return { approvals: [] }
      case 'computer.status': return { available: false }
      case 'subagent.list': return { jobs: [] }
      default: return {}
    }
  })
  useEventsStore.setState({ connected: true })
  render(<App />)
  await screen.findByLabelText('切换模型，当前为deepseek-flash')
})

afterEach(() => {
  cleanup()
  call.mockReset()
  vi.unstubAllGlobals()
  localStorage.clear()
  useEventsStore.setState({ connected: false, eventsByRun: {}, runStatuses: {} })
  useToastsStore.setState({ toasts: [] })
})

it('斜杠菜单打开已有文件和模型控件，切换模式保留草稿，扩展只跟随本轮发送', async () => {
  const picker = vi.spyOn(screen.getByLabelText('选择附件'), 'click')
  const choose = async (text: string, item: RegExp) => {
    type(text)
    fireEvent.click(await screen.findByRole('option', { name: item }))
  }
  await choose('比价 /file', /文件 file/)
  expect(picker).toHaveBeenCalledOnce()
  await choose('比价 /plan', /计划 plan/)
  expect(draft().value).toBe('比价 ')
  expect((screen.getByLabelText('执行模式') as HTMLSelectElement).value).toBe('plan')
  await choose('比价 /计划', /退出规划模式/)
  await choose('比价 /model', /模型 model/)
  click(/本机 Qwen4/)
  await choose('比价 /trip', /trip 项目/)
  await choose('比价 /mcp search', /search rail/)
  expect(call.mock.calls.some(([method]) => method === 'conversation.send')).toBe(false)
  click('发送')
  await waitFor(() => expect(call).toHaveBeenCalledWith('conversation.send', expect.objectContaining({
    model_selection: local, content: '/skill trip /mcp mcp__rail__search 比价',
  }), { timeoutMs: 0 }))
  expect(screen.queryByLabelText('移除 trip')).toBeNull()
})

it.each([
  ['/mcp', '添加或检查 MCP 服务', '尚未添加 MCP 服务'],
  ['/skill', '安装或启用技能', '尚未安装技能'],
])('从 %s 未匹配提示直达对应的扩展管理标签', async (command, action, title) => {
  type(command + ' 未匹配')
  fireEvent.click(await screen.findByRole('option', { name: new RegExp(action) }))
  await screen.findByText(title)
  expect(screen.getByRole('button', { name: '扩展能力' }).getAttribute('aria-pressed')).toBe('true')
  expect(call.mock.calls.some(([method]) => method === 'conversation.send')).toBe(false)
})

it('本机选择和思考深度随首条消息送往主 Agent，随后记在新会话', async () => {
  click(/切换模型/)
  click(/本机 Qwen4/)
  click(/思考深度/)
  click('高')
  type('比较两份行程')
  click('发送')
  const expected = { ...local, reasoning_effort: 'high' }
  await waitFor(() => expect(call).toHaveBeenCalledWith('conversation.send',
    expect.objectContaining({ model_selection: expected, conversation_id: 'c1' }), { timeoutMs: 0 }))
  expect(readModel(modelKey('c1', home))).toEqual(expected)
  expect(screen.getByLabelText('思考深度，当前为高')).toBeTruthy()
})

it('不能设置深度的自定义模型不会带上一个模型的参数', async () => {
  click(/思考深度/)
  click('最高')
  click(/切换模型/)
  click('自定义模型')
  fireEvent.change(screen.getByLabelText('模型名称'), { target: { value: 'private-model' } })
  click('使用此模型')
  await screen.findByLabelText('切换模型，当前为private-model')
  expect(screen.queryByLabelText(/思考深度/)).toBeNull()
  expect(readModel(modelKey(null, home))).toEqual({ provider: 'deepseek', model: 'private-model' })
})

it('选择新目录和点击历史目录直接切换，不断线，隔离模型和附件草稿', async () => {
  type('原来草稿')
  fireEvent.change(screen.getByLabelText('选择附件'), { target: { files: [new File(['x'], '原件.csv')] } })
  click(/切换模型/)
  click(/本机 Qwen4/)
  click(/切换工作区/)
  click('在资源管理器中打开')
  expect(window.taskmind?.openWorkspaceDirectory).toHaveBeenCalledWith(home)
  click(/切换工作区/)
  click('选择其他文件夹…')
  await waitFor(() => expect(call).toHaveBeenCalledWith(
    'workspace.switch', { path: other, current: home }, { timeoutMs: 0 },
  ))
  await screen.findByText('另一个会话')
  expect(screen.queryByText('原来会话')).toBeNull()
  expect(draft().value).toBe('')
  expect(screen.queryByText('原件.csv')).toBeNull()
  expect(screen.getByRole('button', { name: '添加附件' })).toBeTruthy()
  await screen.findByLabelText('切换模型，当前为deepseek-flash')
  click('本地工作区')
  await screen.findByText('原来会话')
  expect(draft().value).toBe('原来草稿')
  expect(screen.getByText('原件.csv')).toBeTruthy()
  expect(screen.getByRole('button', { name: '添加附件' })).toBeTruthy()
  await screen.findByLabelText('切换模型，当前为qwen4:35b-a3b-q3')
  expect(call.mock.calls.filter(([method]) => method === 'workspace.get')).toHaveLength(1)
  expect(useEventsStore.getState().connected).toBe(true)
})

it('展开历史列表可区分同名目录，并能直接打开靠后的项目', async () => {
  const history = within(screen.getByRole('region', { name: '历史工作区' }))
  fireEvent.click(await history.findByRole('button', { name: /全部工作区/ }))
  expect(history.getByRole('button', { name: '一组/报告' }).title).toBe(paths[1])
  fireEvent.click(history.getByRole('button', { name: '二组/报告' }))
  await waitFor(() => expect(root).toBe(paths[2]))
})

it('历史工作区保留上次会话，运行中仍能切换，失败保留当前页面', async () => {
  click('原来会话')
  await waitFor(() => expect(call.mock.calls.some(([method]) => method === 'conversation.get')).toBe(true))
  await waitFor(() => expect(draft().disabled).toBe(false))
  type('只属于这个项目')
  act(() => useEventsStore.setState({ runStatuses: { r1: 'running' } }))
  const history = () => within(screen.getByRole('region', { name: '历史工作区' }))
  call.mockRejectedValueOnce(new Error('文件夹已移动'))
  fireEvent.click(history().getByRole('button', { name: '研究' }))
  await waitFor(() => expect(screen.queryByText('正在切换工作区…')).toBeNull())
  expect(draft().value).toBe('只属于这个项目')
  fireEvent.click(history().getByRole('button', { name: '研究' }))
  await screen.findByText('另一个会话')
  expect(draft().value).toBe('')
  fireEvent.click(history().getByRole('button', { name: '本地工作区' }))
  await screen.findByText('原来会话')
  expect(draft().value).toBe('只属于这个项目')
})

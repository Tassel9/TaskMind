// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { useEventsStore } from '../stores/events'
import { RpcError, RpcErrorCode } from '../rpc/errors'
import { slashAt, splitCapabilities } from '../agent/slash'
import Composer from './Composer'
import MessageList from './MessageList'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))
const catalog = {
  skills: [
    { name: 'weekly-report', description: '生成本周进展', scope: 'project' },
    { name: 'review', description: '检查文档', scope: 'user' },
  ],
  tools: [
    { name: 'mcp__docs__read', server: 'docs', description: '读取文档', permission: 'allowed' },
    { name: 'mcp__docs__edit', server: 'docs', description: '编辑文档', permission: 'human_approval' },
  ],
  mcp_error: false,
}
const input = () => screen.getByLabelText('消息输入框') as HTMLTextAreaElement
const type = (value: string, caret = value.length) => fireEvent.change(input(), {
  target: { value, selectionStart: caret, selectionEnd: caret },
})
const press = (key: string, init: KeyboardEventInit = {}) => fireEvent.keyDown(input(), { key, ...init })
const menu = () => within(screen.getByRole('listbox', { name: '快捷指令与扩展' }))
const send = vi.fn()

beforeEach(() => {
  useEventsStore.setState({ connected: true })
  call.mockResolvedValue(catalog)
})
afterEach(() => {
  cleanup()
  useEventsStore.setState({ connected: false })
  vi.resetAllMocks()
})

it('按光标匹配，避免在网址、文件路径、日期和分数中弹出', () => {
  for (const text of ['https://', 'C:/', 'a/', '//', '5/8', '请读 /usr/bin', '2026/12/30', '/./tools']) {
    expect(slashAt(text, text.length)).toBeUndefined()
  }
  expect(slashAt('请用，/周报', 6)).toMatchObject({ start: 3, query: '周报' })
  expect(slashAt('看 /mcp DO 后文', 9)).toMatchObject({ start: 2, kind: 'mcp', query: 'do' })
  expect(splitCapabilities('/skill review   /mcp mcp__docs__read\n  保留缩进')).toEqual({
    items: [{ kind: 'skill', name: 'review' }, { kind: 'mcp', name: 'mcp__docs__read' }], text: '  保留缩进',
  })
})

it('按需读取一次目录，键盘跨组循环，按 Tab 选中 Skill，鼠标选择 MCP 后再发送', async () => {
  render(<Composer disabled={false} onSend={send} workspaceRoot="D:\work" />)
  type('请汇总')
  expect(call).not.toHaveBeenCalled()
  type('请汇总 /')
  await menu().findByText('weekly-report')
  expect(menu().getByRole('option', { name: /技能 skill 2 个可用/ })).toBeTruthy()
  expect(menu().getByRole('option', { name: /MCP 工具 mcp 2 个可用/ })).toBeTruthy()
  expect(call).toHaveBeenCalledWith('extension.commands', {})
  press('ArrowUp')
  expect(menu().getByRole('option', { selected: true }).textContent).toContain('需审批')
  press('ArrowDown')
  expect(menu().getByRole('option', { selected: true }).textContent).toContain('文件')
  press('ArrowDown')
  press('Enter')
  expect(input().value).toBe('请汇总 /skill ')
  type('请汇总 /skill 进展')
  expect(menu().getAllByRole('option')).toHaveLength(1)
  press('Tab')
  expect(input().value).toBe('请汇总 ')
  expect(screen.getByLabelText('移除 weekly-report')).toBeTruthy()
  expect(call).toHaveBeenCalledTimes(1)
  type('请汇总 /READ')
  fireEvent.click(await menu().findByText('read'))
  expect(screen.getByLabelText('移除 docs · read')).toBeTruthy()
  expect(send).not.toHaveBeenCalled()
  expect(screen.queryByRole('listbox')).toBeNull()
  expect(input().value).toBe('请汇总 ')
  press('Enter')
  expect(send).toHaveBeenCalledWith('/skill weekly-report /mcp mcp__docs__read 请汇总', undefined, undefined)
})

it('分类名无需尾随空格，直接显示可选项，可用中文搜索用途', async () => {
  render(<Composer disabled={false} onSend={send} />)
  type('/skill')
  await menu().findByText('weekly-report')
  expect(menu().getAllByRole('option')).toHaveLength(2)
  expect(menu().getByRole('option', { selected: true }).textContent).toContain('weekly-report')
  type('/技能 检查')
  expect(menu().getAllByRole('option')).toHaveLength(1)
  press('Tab')
  expect(screen.getByLabelText('移除 review')).toBeTruthy()
  type('/mcp')
  await menu().findByText('read')
  expect(menu().getAllByRole('option')).toHaveLength(2)
  expect(menu().getByRole('option', { selected: true }).textContent).toContain('read')
  type('/工具：编辑')
  expect(menu().getAllByRole('option')).toHaveLength(1)
  press('Enter')
  expect(screen.getByLabelText('移除 docs · edit')).toBeTruthy()
  expect(send).not.toHaveBeenCalled()
})

it('MCP 目录为空时展示连接提示，配置出错时显示实际错误', async () => {
  const manage = vi.fn()
  call.mockResolvedValueOnce({ ...catalog, tools: [] })
  render(<Composer disabled={false} onSend={send} onOpenExtensions={manage} />)
  type('/')
  await menu().findByRole('option', { name: /MCP 工具 mcp 0 个可用/ })
  type('/mcp')
  expect(menu().getByText(/重启本地服务/)).toBeTruthy()
  press('Enter')
  expect(manage).toHaveBeenCalledWith('mcp')
  call.mockResolvedValueOnce({ ...catalog, tools: [], mcp_error: true })
  type('/mcp 搜索')
  await menu().findByText('无法读取 MCP 配置')
  expect(send).not.toHaveBeenCalled()
})

it('插入只替换当前查询，保留光标后的文字，可撤掉标签、Esc 关闭，中文组字不触发选择', async () => {
  render(<Composer disabled={false} onSend={send} />)
  type('先 /rev 再整理', 6)
  await menu().findByText('review')
  press('Enter', { isComposing: true, keyCode: 229 })
  expect(input().value).toBe('先 /rev 再整理')
  expect(send).not.toHaveBeenCalled()
  press('Enter')
  expect(input().value).toBe('先  再整理')
  expect(input().selectionStart).toBe(2)
  fireEvent.click(screen.getByLabelText('移除 review'))
  expect(input().value).toBe('先  再整理')
  type('/skill review ')
  expect(input().value).toBe('')
  press('Backspace')
  expect(screen.queryByLabelText('移除 review')).toBeNull()
  type('/mcp')
  await menu().findByText('read')
  press('Escape')
  expect(screen.queryByRole('listbox')).toBeNull()
  expect(input().value).toBe('/mcp')
})

it('切换规划模式不发送，规划时不列出可执行扩展', async () => {
  const change = vi.fn()
  const view = render(<Composer disabled={false} onSend={send} onModeChange={change} />)
  type('已有文字 /PLAN')
  await menu().findByText('计划')
  press('Enter')
  expect(change).toHaveBeenCalledWith('plan')
  expect(input().value).toBe('已有文字 ')
  expect(send).not.toHaveBeenCalled()
  view.rerender(<Composer disabled={false} mode="plan" onSend={send} onModeChange={change} />)
  type('/mcp ')
  expect(menu().getByText(/普通模式/)).toBeTruthy()
  expect(menu().queryByText('read')).toBeNull()
  press('Enter')
  expect(send).not.toHaveBeenCalled()
})

it('在草稿开头选择分类时保留后续英文正文', async () => {
  render(<Composer disabled={false} onSend={send} />)
  type('/ review draft', 1)
  fireEvent.click(menu().getByRole('option', { name: /技能 skill/ }))
  fireEvent.click(await menu().findByText('weekly-report'))
  expect(input().value).toBe(' review draft')
  expect(screen.queryByLabelText('移除 review')).toBeNull()
  expect(screen.getByLabelText('移除 weekly-report')).toBeTruthy()
})

it('掉线丢弃迟到的扩展目录，重连重新读取，空目录可直接管理扩展', async () => {
  const manage = vi.fn()
  let resolve!: (data: typeof catalog) => void
  call.mockReturnValueOnce(new Promise(done => { resolve = done }))
  render(<Composer disabled={false} onSend={send} onOpenExtensions={manage} />)
  type('/skill ')
  act(() => useEventsStore.setState({ connected: false }))
  await act(async () => resolve(catalog))
  expect(menu().queryByText('weekly-report')).toBeNull()
  call.mockResolvedValueOnce({ ...catalog, skills: [] })
  act(() => useEventsStore.setState({ connected: true }))
  await menu().findByText('暂无可用技能')
  fireEvent.click(menu().getByText('扩展管理'))
  expect(manage).toHaveBeenCalledOnce()
  expect(manage).toHaveBeenCalledWith('skill')
  expect(input().value).toBe('')
  expect(send).not.toHaveBeenCalled()
})

it('旧版服务缺少扩展接口时提示更新，避免用户反复重试', async () => {
  call.mockRejectedValueOnce(new RpcError(RpcErrorCode.MethodNotFound, 'extension.commands'))
  render(<Composer disabled={false} onSend={send} />)
  type('/skill')
  await menu().findByText(/本地服务版本过旧/)
  press('Enter')
  expect(call).toHaveBeenCalledOnce()
  expect(send).not.toHaveBeenCalled()
})

it('目录读取失败支持重试，排队沿用选中的完整注册名，历史显示对应标签', async () => {
  const enqueue = vi.fn()
  call.mockRejectedValueOnce(new Error('unavailable'))
  const view = render(<Composer disabled={false} running onSend={send} onEnqueue={enqueue} />)
  type('/mcp ed')
  fireEvent.click(await menu().findByText('重新加载'))
  await menu().findByText('edit')
  press('Enter')
  type('更新内容')
  press('Enter')
  await waitFor(() => expect(enqueue).toHaveBeenCalledWith('/mcp mcp__docs__edit 更新内容', 'followup', undefined, undefined))
  view.unmount()
  render(<MessageList messages={[{ role: 'user', content: '/mcp mcp__docs__edit 更新内容' }]} />)
  expect(screen.getByText('docs · edit')).toBeTruthy()
  expect(screen.getByText('更新内容')).toBeTruthy()
  expect(screen.queryByRole('button')).toBeNull()
})

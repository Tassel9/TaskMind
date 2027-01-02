// @vitest-environment happy-dom
/** 保留 ChatPage、Composer、查询缓存和 API 的真实连接，在 JSON-RPC 边界替换宿主。 */

import { useState } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import ChatPage from './ChatPage'
import type { AgentEvent } from '../api/types'
import type { Drafts } from './useChatSubmission'
import { RpcError, RpcErrorCode } from '../rpc/errors'
import { useEventsStore } from '../stores/events'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

const request = '请汇总 sales.csv 的 amount 列，按“合计=整数”格式在根目录新建 report.md，并发布该文件。'
const conversation = { id: 'c1', title: '日报', updated_at: new Date().toISOString() }
const savedRun = {
  conversation_id: conversation.id, id: 'r1', status: 'completed', mode: 'normal',
  verification: {
    status: 'unsatisfied', path: 'report.md',
    checks: [
      { name: 'input', status: 'satisfied', detail: '输入文件版本一致' },
      { name: 'file', status: 'satisfied', detail: '已回读工作区文件' },
      { name: 'publication', status: 'unsatisfied', detail: '未发布错误报告' },
      { name: 'csv_sum', status: 'unsatisfied', detail: '报告与重算结果不符' },
    ],
    operation_ids: ['op-001'],
  },
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  call.mockReset()
  useEventsStore.setState({ connected: false, runStatuses: {}, verifications: {}, eventsByRun: {} })
})

function button(name: string): HTMLButtonElement {
  return screen.getByRole('button', { name }) as HTMLButtonElement
}

function change(name: string, value: string): void {
  fireEvent.change(screen.getByLabelText(name), { target: { value } })
}

function sent(): unknown[][] {
  return call.mock.calls.filter(([name]) => name === 'conversation.send')
}

async function openChat(
  history = false,
  pending?: Promise<unknown>,
  initialId: string | null = 'c1',
  override?: (method: string) => unknown,
): Promise<(id: string | null) => void> {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const other = { ...conversation, id: 'c2', title: '其他会话' }
  call.mockImplementation(async (method: string, params: {conversation_id?: string}) => {
    const response = override?.(method)
    if (response !== undefined) return response
    switch (method) {
      case 'conversation.create': return { conversation }
      case 'conversation.list': return { conversations: [conversation, other] }
      case 'conversation.get': return { conversation: params.conversation_id === 'c2' ? other : conversation, messages: [] }
      case 'conversation.send': return pending ?? { conversation_id: conversation.id, run: savedRun }
      case 'task.list': return { tasks: [] }
      case 'artifact.list': return { artifacts: [] }
      case 'approval.list': return { approvals: [] }
      case 'run.list': return { runs: history ? [savedRun] : [] }
      default: throw new Error(method)
    }
  })
  function TestPage({ initial }: { initial: string | null }) {
    const [drafts, setDrafts] = useState<Drafts>({})
    const [selected, select] = useState<string | null>(null)
    return (
      <QueryClientProvider client={client}>
        <button onClick={() => select('c2')}>其他会话</button>
        <ChatPage selectedId={selected ?? initial} drafts={drafts} setDrafts={setDrafts}
          onOpenRun={vi.fn()} onNavigate={vi.fn()} onConversationChange={select} onNewConversation={vi.fn()}
          conversationSidebarOpen onToggleConversationSidebar={vi.fn()} />
      </QueryClientProvider>
    )
  }
  const { rerender } = render(<TestPage initial={initialId} />)
  await waitFor(() => expect((screen.getByLabelText('消息输入框') as HTMLTextAreaElement).disabled).toBe(false))
  return (id) => rerender(<TestPage initial={id} />)
}

describe('普通对话的输入关联', () => {
  const reply = { role: 'assistant', content: '可选蓝色和橙色。' }
  const history = { conversation, messages: [reply], preference_result_id: 'r1' }
  const usage = [{ id: 'it1', scope: '插画', field: '颜色', value: '橙色', support: 3, revision: 7 }]

  async function withUsage(data: object = history, conflict = false) {
    vi.stubGlobal('taskmind', { platform: 'win32' })
    await openChat(true, undefined, 'c1', method => {
      if (method === 'run.list') return { runs: [{ ...savedRun, verification: null }] }
      if (method === 'conversation.get') return { ...data, preference_usage: usage }
      if (method === 'preference.change') {
        if (conflict) throw new Error('原始错误不可见')
        return { enabled: true, auto_apply: true, items: [], revision: 8 }
      }
    })
    await screen.findByRole('button', { name: '执行详情' })
  }

  it('回复外说明依据和任务数，点击暂停携带这次的版本且不重发消息', async () => {
    await withUsage()
    const summary = await screen.findByText(/查看依据/)
    expect(summary.closest('.message-assistant__body')).toBeNull()
    fireEvent.click(summary)
    expect(screen.getByText('插画 · 颜色 · 橙色')).toBeTruthy()
    expect(screen.getByText('来自 3 个独立任务')).toBeTruthy()
    fireEvent.click(button('暂停使用'))
    await screen.findByText(/已暂停使用这项习惯/)
    expect(call).toHaveBeenCalledWith('preference.change', { expected_revision: 7, action: 'pause_auto', item_id: 'it1' })
    expect(sent()).toHaveLength(0)
  })

  it('过期暂停不重试，不展示旧依据和服务错误', async () => {
    await withUsage(history, true)
    fireEvent.click(await screen.findByText(/查看依据/))
    fireEvent.click(button('暂停使用'))
    await screen.findByText(/无法确认更改/)
    expect(screen.queryByText(/可见|查看依据/)).toBeNull()
    expect(call.mock.calls.filter(([key]) => key === 'preference.change')).toHaveLength(1)
    expect(sent()).toHaveLength(0)
  })

  it('单次跳过只在用户按发送后生效，下一次恢复，未绑定旧回复', async () => {
    await withUsage()
    fireEvent.click(await screen.findByText(/查看依据/))
    fireEvent.click(button('下条消息不用日常偏好'))
    expect(sent()).toHaveLength(0)
    fireEvent.click(button('取消跳过'))
    fireEvent.keyDown(window, { ctrlKey: true, key: 'k' })
    fireEvent.click(screen.getByRole('option', { name: /本次不用日常偏好/ }))
    change('消息输入框', '再给一个选项')
    fireEvent.click(button('发送'))
    await waitFor(() => expect(sent()).toHaveLength(1))
    expect(sent()[0][1]).toMatchObject({ skip_preference_once: true, content: '再给一个选项' })
    expect(sent()[0][1]).not.toHaveProperty('reply_to_result_id')
    await waitFor(() => expect(screen.queryByText('取消跳过')).toBeNull())
    change('消息输入框', '继续')
    fireEvent.click(button('发送'))
    await waitFor(() => expect(sent()).toHaveLength(2))
    expect(sent()[1][1]).not.toHaveProperty('skip_preference_once')
  })

  it.each([
    { ...history, preference_result_id: 'expired' },
    { ...history, messages: [{ role: 'user', name: 'taskmind_profile_0', content: '资料草稿' },
      { role: 'assistant', content: '{{姓名}}' }] },
  ])('无法对应或涉及资料的回复隐藏说明 %#', async data => {
    await withUsage(data)
    expect(screen.queryByText(/查看依据/)).toBeNull()
    expect(screen.queryByText('插画 · 颜色 · 橙色')).toBeNull()
  })

  it('桌面提交携带当前已展示正文的版本，断线原样重试沿用输入标识，编辑后换号', async () => {
    vi.stubGlobal('taskmind', { platform: 'win32' })
    await openChat(true, undefined, 'c1', method => {
      if (method === 'run.list') return { runs: [{ ...savedRun, verification: null }] }
      if (method === 'conversation.get') return history
      if (method === 'conversation.send') throw new RpcError(RpcErrorCode.NotConnected, '连接已断开')
    })
    await screen.findByText(reply.content)
    await screen.findByRole('button', { name: '执行详情' })
    change('消息输入框', '选第一个')
    fireEvent.click(button('发送'))
    await screen.findByText('连接已断开')
    await waitFor(() => expect(button('发送').disabled).toBe(false))
    const params = sent()[0][1] as Record<string, string>
    expect(params.reply_to_result_id).toBe('r1')
    expect(params.input_id).toMatch(/^[0-9a-f-]{36}$/)
    fireEvent.click(button('发送'))
    await waitFor(() => expect(sent()).toHaveLength(2))
    await waitFor(() => expect(button('发送').disabled).toBe(false))
    expect(sent()[1][1]).toEqual(params)
    change('消息输入框', '选第二个')
    fireEvent.click(button('发送'))
    await waitFor(() => expect(sent()).toHaveLength(3))
    expect(sent()[2][1]).not.toMatchObject({ input_id: params.input_id })
  })

  it.each([
    { ...history, preference_result_id: 'stale' },
    { ...history, messages: [{ role: 'user', content: '上一条消息' }] },
    { ...history, messages: [{ ...reply, tool_calls: [{ name: 'read_file' }] }] },
  ])('缺少对应可见结果不绑定旧回复 %#', async data => {
    vi.stubGlobal('taskmind', { platform: 'win32' })
    await openChat(true, undefined, 'c1', method => {
      if (method === 'run.list') return { runs: [{ ...savedRun, verification: null }] }
      if (method === 'conversation.get') return data
    })
    await screen.findByRole('button', { name: '执行详情' })
    change('消息输入框', '继续')
    fireEvent.click(button('发送'))
    await waitFor(() => expect(sent()).toHaveLength(1))
    expect(sent()[0][1]).toHaveProperty('input_id')
    expect(sent()[0][1]).not.toHaveProperty('reply_to_result_id')
  })

  it('核验失败不关联偏好反馈', async () => {
    vi.stubGlobal('taskmind', { platform: 'win32' })
    await openChat(true, undefined, 'c1', method => method === 'conversation.get' ? history : undefined)
    await screen.findByText('报告与重算结果不符')
    change('消息输入框', '选第二个')
    fireEvent.click(button('发送'))
    await waitFor(() => expect(sent()).toHaveLength(1))
    expect(sent()[0][1]).not.toHaveProperty('reply_to_result_id')
  })
})

describe('交付要求与回执', () => {
  it('复合指令先确认再发送，展示各项核验与回执', async () => {
    await openChat()
    change('消息输入框', request)
    fireEvent.keyDown(screen.getByLabelText('消息输入框'), { key: 'Enter' })
    expect(screen.getByRole('dialog', { name: '确认交付要求' })).toBeTruthy()
    expect(sent()).toHaveLength(0)
    expect(screen.getByDisplayValue('report.md')).toBeTruthy()
    expect(screen.getByDisplayValue('sales.csv')).toBeTruthy()
    expect(screen.getByDisplayValue('amount')).toBeTruthy()
    expect(screen.getByDisplayValue('必须新建')).toBeTruthy()
    fireEvent.click(button('授权读取并发送'))
    await screen.findByText('报告与重算结果不符')
    expect(sent()).toEqual([['conversation.send', {
      conversation_id: conversation.id, content: request, mode: 'normal',
      delivery_requirement: {
        path: 'report.md', require_write: true, create: true, publish: true, match_final: true,
        content_uncertain: false, csv_sum: { path: 'sales.csv', column: 'amount' },
      },
    }, { timeoutMs: 0 }]])
    expect(screen.getByText('输入版本')).toBeTruthy()
    expect(screen.getByText('输出文件')).toBeTruthy()
    expect(screen.getByText('发布')).toBeTruthy()
    expect(screen.getByText('业务结果 · 整数合计')).toBeTruthy()
    expect(screen.getByText('op-001')).toBeTruthy()
  })

  it('手动核验拦截非法路径、同一输入输出与空列，明确不发布', async () => {
    await openChat()
    change('消息输入框', '重新核对工作区内的报告')
    fireEvent.click(button('交付核验'))
    change('输出文件', '../report.md')
    expect(button('确认并发送').disabled).toBe(true)
    change('输出文件', 'REPORT.csv')
    change('文件要求', 'reuse')
    change('发布要求', 'private')
    change('内容核验', 'csv')
    change('输入文件', 'report.csv')
    expect(screen.getByRole('alert').textContent).toContain('不同路径')
    change('输出文件', 'reports\\result.md')
    expect(button('授权读取并发送').disabled).toBe(true)
    change('求和列名', 'profit')
    fireEvent.click(screen.getByLabelText('还有其他内容需人工复核'))
    fireEvent.click(button('授权读取并发送'))
    await waitFor(() => expect(sent()).toHaveLength(1))
    expect(sent()[0][1]).toMatchObject({ delivery_requirement: {
      path: 'reports/result.md', create: false, require_write: false, publish: false,
      match_final: true, content_uncertain: true, csv_sum: { path: 'report.csv', column: 'profit' },
    } })
  })

  it('更改内容要求后不发送旧的 CSV 读取授权，支持确认仅核对发布快照', async () => {
    await openChat()
    change('消息输入框', request)
    fireEvent.click(button('发送'))
    fireEvent.click(screen.getByLabelText('发布副本须与工作区最终版本一致'))
    change('内容核验', 'review')
    fireEvent.click(button('确认并发送'))
    await waitFor(() => expect(sent()).toHaveLength(1))
    expect(sent()[0][1]).toMatchObject({ delivery_requirement: {
      publish: true, match_final: false, content_uncertain: true,
    } })
    expect(sent()[0][1]).not.toHaveProperty('delivery_requirement.csv_sum')
  })

  it('返回编辑保留原文，选择按原文发送时省略核验参数', async () => {
    await openChat()
    change('消息输入框', request)
    fireEvent.click(button('发送'))
    fireEvent.click(button('返回编辑'))
    expect(sent()).toHaveLength(0)
    expect(screen.getByDisplayValue(request)).toBeTruthy()
    fireEvent.click(button('发送'))
    fireEvent.click(button('按原文发送'))
    await waitFor(() => expect(sent()).toHaveLength(1))
    expect(sent()[0][1]).not.toHaveProperty('delivery_requirement')
  })

  it.each(['创建 report.md，不发布。', '怎么将 sales.csv 写入 report.md？', '今天星期几？'])(
    '直接文件命令和普通问答沿用原接口 %s', async (content) => {
      await openChat()
      change('消息输入框', content)
      fireEvent.click(button('发送'))
      expect(screen.queryByRole('dialog')).toBeNull()
      await waitFor(() => expect(sent()).toHaveLength(1))
      expect(sent()[0][1]).toEqual({ conversation_id: conversation.id, content, mode: 'normal' })
    },
  )

  it('刷新后从 run.list 恢复核验结果，不重发消息', async () => {
    await openChat(true)
    await screen.findByText('报告与重算结果不符')
    expect(sent()).toHaveLength(0)
  })

  it('确认时外部切换会话，授权弹窗关闭，输入草稿按会话隔离', async () => {
    const switchTo = await openChat()
    change('消息输入框', request)
    fireEvent.click(button('发送'))
    change('输入文件', 'private/sales.csv')
    switchTo('c2')
    expect(screen.queryByRole('dialog')).toBeNull()
    expect((screen.getByLabelText('消息输入框') as HTMLTextAreaElement).value).toBe('')
    switchTo('c1')
    expect(screen.getByDisplayValue(request)).toBeTruthy()
    expect(screen.queryByRole('dialog')).toBeNull()
    fireEvent.click(button('发送'))
    expect(screen.getByDisplayValue('sales.csv')).toBeTruthy()
    expect(sent()).toHaveLength(0)
  })

  it('切换会话后，迟到的核验结果仅写回原运行', async () => {
    let finish!: () => void
    const pending = new Promise((resolve) => {
      finish = () => resolve({ conversation_id: conversation.id, run: savedRun })
    })
    await openChat(false, pending)
    change('消息输入框', request)
    fireEvent.click(button('发送'))
    fireEvent.click(button('授权读取并发送'))
    await waitFor(() => expect(sent()).toHaveLength(1))
    fireEvent.click(screen.getByText('其他会话'))
    finish()
    await waitFor(() => expect(useEventsStore.getState().verifications.r1).toEqual(savedRun.verification))
    expect((screen.getByLabelText('消息输入框') as HTMLTextAreaElement).disabled).toBe(false)
    expect(screen.queryByText('报告与重算结果不符')).toBeNull()
  })

  it('断线后显示原始错误，重试先复核上次编辑的读取范围', async () => {
    let disconnect!: () => void
    const pending = new Promise((_, reject) => {
      disconnect = () => reject(new Error('连接已断开'))
    })
    await openChat(false, pending)
    change('消息输入框', request)
    fireEvent.click(button('发送'))
    change('输入文件', 'reports/sales.csv')
    fireEvent.click(button('授权读取并发送'))
    await waitFor(() => expect(sent()).toHaveLength(1))
    disconnect()
    await screen.findByText('连接已断开')
    expect(screen.queryByRole('dialog')).toBeNull()
    fireEvent.click(button('发送'))
    expect(screen.getByDisplayValue('reports/sales.csv')).toBeTruthy()
    expect(sent()).toHaveLength(1)
  })
})

describe('工作区首发与执行状态', () => {
  it('新任务先确认再建会话，断线后重试保留编辑的路径和不发布选择', async () => {
    await openChat(false, undefined, null, method => {
      if (method === 'conversation.send') throw new Error('发送时断线')
    })
    change('消息输入框', request)
    fireEvent.click(button('发送'))
    fireEvent.click(button('返回编辑'))
    expect(call.mock.calls.some(([name]) => name === 'conversation.create')).toBe(false)
    fireEvent.click(button('发送'))
    change('输入文件', 'reports/sales.csv')
    change('发布要求', 'private')
    fireEvent.click(button('授权读取并发送'))
    await screen.findByText('发送时断线')
    await waitFor(() => expect(button('发送').disabled).toBe(false))
    expect(screen.getByDisplayValue(request)).toBeTruthy()
    fireEvent.click(button('发送'))
    expect(screen.getByDisplayValue('reports/sales.csv')).toBeTruthy()
    expect(screen.getByDisplayValue('不发布')).toBeTruthy()
    expect(sent()).toHaveLength(1)
    expect(call.mock.calls.filter(([name]) => name === 'conversation.create')).toHaveLength(1)
  })

  it('中文候选词确认和换行不触发发送，规划草稿切换后保留，连按回车只创建一次', async () => {
    const select = await openChat(false, undefined, null)
    change('执行模式', 'plan')
    change('消息输入框', '先调查日志')
    select('c2')
    select(null)
    const input = screen.getByDisplayValue('先调查日志')
    fireEvent.keyDown(input, { key: 'Enter', shiftKey: true })
    fireEvent.keyDown(input, { key: 'Enter', isComposing: true, keyCode: 229 })
    expect(button('发送').disabled).toBe(false)
    expect(screen.getByDisplayValue('规划')).toBeTruthy()
    fireEvent.keyDown(input, { key: 'Enter' })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(sent()).toHaveLength(1))
    expect(sent()[0][1]).toEqual({ conversation_id: 'c1', content: '先调查日志', mode: 'plan' })
    expect(call.mock.calls.filter(([name]) => name === 'conversation.create')).toHaveLength(1)
    expect(screen.getByDisplayValue('规划')).toBeTruthy()
  })

  it.each(['接受', '拒绝'])('规划首发后可以%s本轮计划，不会自动执行', async decision => {
    const task = { id: 'plan-1', title: '调查日志', steps: [], status: 'pending', run_ids: ['r1'] }
    await openChat(false, undefined, null, method => {
      if (method === 'conversation.send') return {
        run: { ...savedRun, mode: 'plan', verification: null }, plan_task_id: task.id,
      }
      if (method === 'task.get') return { task }
      if (method === 'task.plan_accept' || method === 'task.plan_reject') return { task }
    })
    change('执行模式', 'plan')
    change('消息输入框', '规划排查步骤')
    fireEvent.click(button('发送'))
    fireEvent.click(await screen.findByRole('button', { name: decision + '计划' }))
    await screen.findByText(new RegExp('已' + decision + '计划'))
    expect(call).toHaveBeenCalledWith(decision === '接受' ? 'task.plan_accept' : 'task.plan_reject', { task_id: task.id })
    expect(sent()).toHaveLength(1)
  })

  it('创建失败保留新任务草稿，等待用户重试', async () => {
    await openChat(false, undefined, null, method => {
      if (method === 'conversation.create') throw new Error('无法创建会话')
    })
    change('消息输入框', '请分析错误日志')
    fireEvent.click(button('发送'))
    await screen.findByText('无法创建会话')
    expect(screen.getByDisplayValue('请分析错误日志')).toBeTruthy()
    expect(sent()).toHaveLength(0)
  })

  it('重连时同步同一会话的全部状态，迟到的运行中快照不覆盖已结束事件', async () => {
    const initial = { ...savedRun, created_at: '2026-01-01', status: 'running', verification: null }
    const newer = { ...initial, id: 'r2', created_at: '2026-01-02' }
    let finish!: () => void
    let calls = 0
    await openChat(false, undefined, 'c1', method => {
      if (method !== 'run.list') return
      if (++calls === 1) return { runs: [initial] }
      return new Promise(resolve => {
        finish = () => resolve({ runs: [{ ...initial, status: 'interrupted' }, newer] })
      })
    })
    await screen.findByRole('button', { name: '暂停' })
    act(() => useEventsStore.setState({ connected: true }))
    await waitFor(() => expect(calls).toBe(2))
    act(() => {
      useEventsStore.getState().syncRunStatuses({ r2: 'completed' })
      finish()
    })
    await screen.findByText('运行结束 · 未启用核验')
    expect(useEventsStore.getState().runStatuses).toMatchObject({ r1: 'interrupted', r2: 'completed' })
    expect(screen.queryByRole('button', { name: '暂停' })).toBeNull()
  })

  it('先返回的终态与核验保持到会话写回，旧运行迟到的事件不会覆盖新回复', async () => {
    const old = { ...savedRun, created_at: '2026-01-01' }
    const current = { ...savedRun, id: 'r2', created_at: '2026-01-02' }
    const answer = '新报告需要核对合计。'
    const event = (run_id: string, event_time: string) => ({
      event_id: run_id + event_time, type: 'agent_started', run_id, conversation_id: 'c1', event_time,
    } as AgentEvent)
    let done = false
    let finish!: () => void
    await openChat(false, undefined, 'c1', method => {
      if (method === 'run.list') return { runs: [old] }
      if (method === 'conversation.get' && done) return { conversation, messages: [
        { role: 'user', content: '核对合计' }, { role: 'assistant', content: answer },
      ] }
      if (method === 'conversation.send') return new Promise(resolve => {
        finish = () => { done = true; resolve({ run: current }) }
      })
    })
    await screen.findByText('报告与重算结果不符')
    change('消息输入框', '核对合计')
    fireEvent.click(button('发送'))
    await waitFor(() => expect(sent()).toHaveLength(1))
    expect(screen.queryByText('报告与重算结果不符')).toBeNull()
    act(() => useEventsStore.setState({
      eventsByRun: { r1: [event('r1', '2026-01-01'), event('r1', '2026-01-03')], r2: [event('r2', '2026-01-02')] },
      runStatuses: { r1: 'completed', r2: 'completed' },
    }))
    await screen.findByText('运行结束 · 正在同步回执')
    expect(screen.queryByText('报告与重算结果不符')).toBeNull()
    finish()
    await screen.findByText(answer)
    expect(screen.getAllByText(answer)).toHaveLength(1)
    expect(screen.getAllByText('核对合计')).toHaveLength(1)
    expect(screen.getAllByText('报告与重算结果不符')).toHaveLength(1)
  })

  it('暂停保留断点，连续点击恢复只请求一次，恢复后显示新运行', async () => {
    const row = { ...savedRun, status: 'running', verification: null, created_at: '2026-01-01' }
    let finish!: () => void
    await openChat(false, undefined, 'c1', method => {
      if (method === 'run.list') return { runs: [row] }
      if (method === 'run.interrupt') return { run: { ...row, status: 'interrupted' } }
      if (method === 'run.recover') return new Promise(resolve => {
        finish = () => resolve({ run: { ...row, id: 'r2', created_at: '2026-01-02' } })
      })
    })
    fireEvent.click(await screen.findByRole('button', { name: '暂停' }))
    const resume = await screen.findByRole('button', { name: '从断点继续' })
    fireEvent.click(resume)
    fireEvent.click(resume)
    await waitFor(() => expect(call.mock.calls.filter(([name]) => name === 'run.recover')).toHaveLength(1))
    finish()
    await screen.findByRole('button', { name: '暂停' })
    expect(call.mock.calls.some(([name]) => name === 'run.cancel')).toBe(false)
    expect(useEventsStore.getState().runStatuses.r2).toBe('running')
  })
})

describe('长会话翻页', () => {
  const latest = {
    conversation: { ...conversation, message_count: 200 },
    messages: [{ role: 'user', content: '最近问题' }, { role: 'assistant', content: '最近回答' }],
    page: { before: 198, revision: '300', sequences: [198, 199], initial_profile: null },
  }

  it('按会话版本往前翻页，保留最新回答，末页隐藏按钮', async () => {
    await openChat(false, undefined, 'c1', method => method === 'conversation.get' ? latest : undefined)
    const earlier = await screen.findByRole('button', { name: '加载更早的消息' })
    expect(call).toHaveBeenCalledWith('conversation.get', { conversation_id: 'c1', page_size: 64 })
    call.mockResolvedValueOnce({
      conversation: latest.conversation,
      messages: [{ role: 'user', content: '旧问题' }],
      page: { ...latest.page, before: null, sequences: [0] },
    })
    fireEvent.click(earlier)
    await screen.findByText('旧问题')
    expect(call).toHaveBeenCalledWith('conversation.get', {
      conversation_id: 'c1', page_size: 64, before: 198, revision: '300',
    })
    expect(screen.getAllByText('最近回答')).toHaveLength(1)
    expect(screen.queryByText('加载更早的消息')).toBeNull()
  })

  it('满页断线重查按全局序号识别已保存输入', async () => {
    let committed = false
    await openChat(false, undefined, 'c1', method => {
      if (method === 'conversation.get') return committed ? {
        conversation: { ...conversation, message_count: 202 },
        messages: [{ role: 'user', content: '新问题' }, { role: 'assistant', content: '已完成' }],
        page: { ...latest.page, revision: '302', sequences: [200, 201] },
      } : latest
      if (method === 'conversation.send') {
        committed = true
        throw new RpcError(RpcErrorCode.NotConnected, '断线')
      }
    })
    await screen.findByText('最近问题')
    change('消息输入框', '新问题')
    fireEvent.click(button('发送'))
    await screen.findByText('已完成')
    await waitFor(() => expect((screen.getByLabelText('消息输入框') as HTMLTextAreaElement).value).toBe(''))
    expect(sent()).toHaveLength(1)
  })
})

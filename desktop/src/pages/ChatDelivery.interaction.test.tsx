// @vitest-environment happy-dom
/** 保留 ChatPage、Composer、查询缓存和 API 的真实连接，在 JSON-RPC 边界替换宿主。 */

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import ChatPage from './ChatPage'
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
  call.mockReset()
  useEventsStore.setState({ runStatuses: {}, verifications: {} })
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

async function openChat(history = false, pending?: Promise<unknown>): Promise<(id: string) => void> {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const other = { ...conversation, id: 'c2', title: '其他会话' }
  call.mockImplementation(async (method: string, params: {conversation_id?: string}) => {
    switch (method) {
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
  const chat = (id?: string) =>
    <QueryClientProvider client={client}><ChatPage initialConversationId={id} /></QueryClientProvider>
  const { rerender } = render(chat())
  await waitFor(() => expect((screen.getByLabelText('消息输入框') as HTMLTextAreaElement).disabled).toBe(false))
  return (id) => rerender(chat(id))
}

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
    await waitFor(() => expect((screen.getByLabelText('消息输入框') as HTMLTextAreaElement).disabled).toBe(false))
    expect(useEventsStore.getState().verifications.r1).toEqual(savedRun.verification)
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

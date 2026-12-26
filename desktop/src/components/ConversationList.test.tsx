// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'

import type { AgentEvent, ApprovalRequest, Conversation, Run } from '../api/types'
import { useEventsStore } from '../stores/events'
import ConversationList from './ConversationList'

const conversation: Conversation = {
  id: 'conv-1',
  title: 'Desktop redesign',
  message_count: 12,
  created_at: '2026-08-20T00:00:00+00:00',
  updated_at: '2026-08-20T01:00:00+00:00',
}
const second = { ...conversation, id: 'conv-2', title: '销售汇总' }
const props = { conversations: [conversation, second], selectedId: 'conv-1', onSelect: vi.fn() }
const run = { id: 'r1', conversation_id: 'conv-1', created_at: '2026-08-21', status: 'running' } as Run
const more = () => fireEvent.click(screen.getAllByRole('button', { name: '更多操作' })[0])

afterEach(() => {
  cleanup()
  localStorage.clear()
  useEventsStore.setState({ eventsByRun: {}, runStatuses: {}, verifications: {} })
  vi.clearAllMocks()
})

describe('ConversationList', () => {
  it('标识选中会话与工作状态，点击打开另一会话', () => {
    render(<ConversationList {...props} runs={[run]} />)
    expect(screen.getByTitle('Desktop redesign').getAttribute('aria-current')).toBe('true')
    expect(screen.getByText('工作中')).toBeTruthy()
    fireEvent.click(screen.getByText(second.title))
    expect(props.onSelect).toHaveBeenCalledWith('conv-2')
  })

  it('区分加载中、空列表和可重试错误', () => {
    const { rerender } = render(<ConversationList {...props} conversations={[]} loading />)
    expect(screen.getByText('正在加载会话…')).toBeTruthy()
    rerender(<ConversationList {...props} conversations={[]} />)
    expect(screen.getByText('暂无最近会话')).toBeTruthy()
    const onRetry = vi.fn()
    rerender(<ConversationList {...props} conversations={[]} onRetry={onRetry} />)
    fireEvent.click(screen.getByText('会话加载失败，重试'))
    expect(onRetry).toHaveBeenCalledOnce()
  })

  it('优先展示待审批，终态到达后不保留待审批状态', () => {
    const approvals = [{ id: 'a1', run_id: run.id }] as ApprovalRequest[]
    const { rerender } = render(<ConversationList {...props} runs={[run]} pendingApprovals={approvals} />)
    expect(screen.getByText('待审批')).toBeTruthy()
    rerender(<ConversationList {...props} runs={[{ ...run, status: 'interrupted' }]} pendingApprovals={approvals} />)
    expect(screen.getByText('已中断')).toBeTruthy()
    expect(screen.queryByText('待审批')).toBeNull()
  })

  it('区分未启用核验与待核实、已核实，迟到的旧事件不会覆盖新一轮', () => {
    useEventsStore.setState({
      eventsByRun: { earlier: [
        { event_time: '2026-08-19', conversation_id: 'conv-1' },
        { event_time: '2026-08-22', conversation_id: 'conv-1' },
      ] as AgentEvent[] },
      runStatuses: { earlier: 'running', r1: 'running' },
    })
    const completed: Run = { ...run, status: 'completed' }
    const { rerender } = render(<ConversationList {...props} runs={[completed]} />)
    expect(screen.getByText('已结束')).toBeTruthy()
    expect(screen.queryByText('工作中')).toBeNull()
    const report = { status: 'unknown' as const, path: 'report.md', checks: [] }
    rerender(<ConversationList {...props} runs={[{ ...completed, verification: report }]} />)
    expect(screen.getByText('待核实')).toBeTruthy()
    rerender(<ConversationList {...props} runs={[{ ...completed, verification: { ...report, status: 'satisfied' } }]} />)
    expect(screen.getByLabelText('已核实')).toBeTruthy()
  })

  it('置顶与最近会话分组，重新挂载后能读回置顶', () => {
    const { unmount } = render(<ConversationList {...props} />)
    more()
    fireEvent.click(screen.getByRole('menuitem', { name: '置顶' }))
    expect(localStorage.getItem('taskmind.pinnedConversations')).toBe('["conv-1"]')
    unmount()
    render(<ConversationList {...props} />)
    const favorites = screen.getByRole('region', { name: '置顶' })
    expect(within(favorites).getByText(conversation.title)).toBeTruthy()
    const recent = screen.getByRole('region', { name: '最近会话' })
    expect(within(recent).queryByText(conversation.title)).toBeNull()
    more()
    fireEvent.click(screen.getByRole('menuitem', { name: '取消置顶' }))
    expect(localStorage.getItem('taskmind.pinnedConversations')).toBe('[]')
  })

  it('搜索已加载会话，显示空结果并允许 Esc 退出', () => {
    render(<ConversationList {...props} />)
    fireEvent.click(screen.getByRole('button', { name: '搜索已加载会话' }))
    const input = screen.getByRole('searchbox')
    fireEvent.change(input, { target: { value: 'desktop' } })
    expect(screen.queryByText(second.title)).toBeNull()
    expect(screen.getByText(conversation.title)).toBeTruthy()
    fireEvent.change(input, { target: { value: '没有结果' } })
    expect(screen.getByText('未找到匹配会话')).toBeTruthy()
    fireEvent.keyDown(input, { key: 'Escape' })
    expect(screen.getByText(second.title)).toBeTruthy()
  })

  it('内联重命名支持 Escape 取消、Enter 确认且不切换会话', () => {
    const onRename = vi.fn()
    render(<ConversationList {...props} onRename={onRename} />)
    for (const key of ['Escape', 'Enter']) {
      more()
      fireEvent.click(screen.getByRole('menuitem', { name: '重命名' }))
      const input = screen.getByLabelText('编辑会话标题')
      fireEvent.change(input, { target: { value: ' 项目日志 ' } })
      fireEvent.keyDown(input, { key })
    }
    expect(onRename).toHaveBeenCalledOnce()
    expect(onRename).toHaveBeenCalledWith(conversation.id, '项目日志')
    expect(props.onSelect).not.toHaveBeenCalled()
  })
})

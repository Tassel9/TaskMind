// @vitest-environment happy-dom
/** LiveAgentTurn：实时执行过程与流式正文测试。 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { renderToStaticMarkup } from 'react-dom/server'

import type { AgentEvent } from '../api/types'
import LiveAgentTurn from './LiveAgentTurn'

function event(partial: Partial<AgentEvent>): AgentEvent {
  return {
    event_id: 'evt-1',
    run_id: 'run-1',
    conversation_id: 'conv-1',
    sequence: 1,
    type: 'model_started',
    event_time: '2026-08-20T00:00:00+00:00',
    step: 1,
    provider: 'fake',
    model: 'fake-model',
    message: null,
    tool_call: null,
    tool_result: null,
    usage: null,
    stop_reason: null,
    approval_decision: null,
    ...partial,
  }
}

afterEach(cleanup)

describe('LiveAgentTurn', () => {
  it('无事件时显示中文等待提示', () => {
    const html = renderToStaticMarkup(<LiveAgentTurn runId="run-1" step={1} events={[]} />)
    expect(html).toContain('TaskMind')
    expect(html).not.toContain('live-turn__pulse')
    expect(html).toContain('正在思考')
    expect(html).toContain('role="status"')
  })

  it('不再内联展示英文工具活动，只渲染流式正文', () => {
    const html = renderToStaticMarkup(
      <LiveAgentTurn
        runId="run-1"
        step={1}
        events={[
          event({
            type: 'tool_started',
            tool_call: { id: 't1', name: 'computer_observe', arguments: {} },
          }),
        ]}
        streamText="正在生成 **报告**"
      />,
    )
    expect(html).not.toContain('live-turn__activity')
    expect(html).not.toContain('Thinking')
    expect(html).toContain('正在生成')
    expect(html).toContain('<strong>报告</strong>')
    expect(html).toContain('stream-cursor')
  })

  it('不展示 Provider 原始 reasoning，只展示正文和结构化过程', () => {
    const html = renderToStaticMarkup(
      <LiveAgentTurn
        runId="run-1"
        step={1}
        events={[event({
          type: 'model_completed',
          message: {
            role: 'assistant',
            content: '回复',
            reasoning: '内部完整推理',
            tool_calls: [],
          },
        })]}
        streamText="回复"
      />,
    )
    expect(html).toContain('回复')
    expect(html).not.toContain('内部完整推理')
    expect(html).not.toContain('assistant-reasoning')
  })

  it('聊天消息不展示工具圆点和竖线时间线', () => {
    const html = renderToStaticMarkup(
      <LiveAgentTurn
        runId="run-1"
        step={1}
        events={[
          event({
            type: 'tool_started',
            tool_call: { id: 't1', name: 'computer_type', arguments: { text: '测试' } },
          }),
          event({
            type: 'tool_completed',
            tool_call: { id: 't1', name: 'computer_type', arguments: {} },
            tool_result: {
              tool_call_id: 't1',
              tool_name: 'computer_type',
              success: true,
              output: 'ok',
              error: null,
              duration_ms: 10,
            },
          }),
        ]}
      />,
    )
    expect(html).not.toContain('turn-timeline')
    expect(html).not.toContain('agent-action')
    expect(html).not.toContain('已输入 “测试”')
    expect(html).toContain('正在核实操作结果')
  })

  it('sandbox 审批期间消息显示明确的等待状态', () => {
    const html = renderToStaticMarkup(
      <LiveAgentTurn
        runId="run-1"
        step={1}
        events={[
          event({
            type: 'tool_started',
            tool_call: { id: 't1', name: 'run_shell_command', arguments: {} },
          }),
          event({
            type: 'tool_approval_required',
            tool_call: { id: 't1', name: 'run_shell_command', arguments: {} },
          }),
        ]}
      />,
    )
    expect(html).not.toContain('agent-action--waiting')
    expect(html).toContain('等待审批')
  })

  it('desktop 审批期间消息不重复浮窗中的操作过程', () => {
    const html = renderToStaticMarkup(
      <LiveAgentTurn
        runId="run-1"
        step={1}
        events={[
          event({
            type: 'tool_started',
            tool_call: { id: 't1', name: 'computer_type', arguments: {} },
          }),
          event({
            type: 'tool_approval_required',
            tool_call: { id: 't1', name: 'computer_type', arguments: {} },
          }),
        ]}
      />,
    )
    expect(html).not.toContain('等待电脑操作确认')
    expect(html).toContain('等待审批')
  })

  it('computer 验证状态不内嵌到聊天消息', () => {
    const html = renderToStaticMarkup(
      <LiveAgentTurn
        runId="run-1"
        step={1}
        events={[
          event({
            type: 'tool_started',
            tool_call: { id: 't1', name: 'computer_click', arguments: {} },
          }),
          event({
            type: 'tool_completed',
            tool_call: { id: 't1', name: 'computer_click', arguments: {} },
            tool_result: {
              tool_call_id: 't1',
              tool_name: 'computer_click',
              success: true,
              output: '{"verification_status":"unverified"}',
              error: null,
              duration_ms: 5,
            },
          }),
        ]}
      />,
    )
    expect(html).not.toContain('操作已发送 · 等待验证')
    expect(html).toContain('正在核实操作结果')
  })

  it('历史中断在没有事件时也可恢复，等待期间只发出一次请求', async () => {
    let finish!: () => void
    const recover = vi.fn(() => new Promise<void>((resolve) => { finish = resolve }))
    render(<LiveAgentTurn
      runId="run-1" step={null} events={[]} historyOnly runStatus="interrupted" onRecover={recover}
    />)
    const button = screen.getByRole('button', { name: '从断点继续' })
    fireEvent.click(button)
    fireEvent.click(button)
    expect(recover).toHaveBeenCalledOnce()
    expect(screen.getByText('正在恢复…')).toBeTruthy()
    finish()
    await waitFor(() => expect(screen.getByText('从断点继续')).toBeTruthy())
  })

  it('中断时发布回执缺失要先核对结果', () => {
    const html = renderToStaticMarkup(<LiveAgentTurn
      runId="run-1" step={1} events={[
        event({ type: 'tool_started', tool_call: { id: 't1', name: 'artifact_publish', arguments: {} } }),
        event({ type: 'agent_failed', stop_reason: 'interrupted' }),
      ]}
    />)
    expect(html).toContain('发布回执尚未收到')
    expect(html).not.toContain('交付已核实')
  })

  it('历史终态覆盖早到的工具事件与旧草稿，取消的运行无法继续', () => {
    const html = renderToStaticMarkup(<LiveAgentTurn
      runId="run-1" step={1} events={[event({
        type: 'tool_started', tool_call: { id: 't1', name: 'computer_type', arguments: { text: '隐私文本' } },
      })]} streamText="旧草稿" runStatus="cancelled" historyOnly onRecover={() => {}}
    />)
    expect(html).toContain('执行已取消')
    expect(html).not.toContain('从断点继续')
    expect(html).not.toContain('隐私文本')
    expect(html).not.toContain('旧草稿')
  })

  it('历史回复与实时回复各有一个渲染来源', () => {
    const props = {
      runId: 'run-1', step: 1,
      events: [event({ type: 'agent_completed', message: { role: 'assistant', content: '执行结论' } })],
    }
    expect(renderToStaticMarkup(<LiveAgentTurn {...props} />)).toContain('执行结论')
    expect(renderToStaticMarkup(<LiveAgentTurn {...props} historyOnly />)).not.toContain('执行结论')
  })

  it('完成后明确显示未启用核验，不标记交付成功', () => {
    const html = renderToStaticMarkup(
      <LiveAgentTurn
        runId="run-1"
        step={2}
        events={[
          event({ type: 'agent_started' }),
          event({
            type: 'agent_completed',
            stop_reason: 'final_answer',
          }),
        ]}
      />,
    )
    expect(html).toContain('data-status="completed"')
    expect(html).not.toContain('agent-turn__status')
    expect(html).not.toContain('交付已核实')
    expect(html).toContain('运行结束 · 未启用核验')
  })

  it.each([
    ['failed', 'agent_failed', '模型暂时无法响应'],
    ['interrupted', 'agent_failed', '执行已中断'],
  ] as const)('持久展示 %s 终态', (status, type, label) => {
    const html = renderToStaticMarkup(
      <LiveAgentTurn
        runId="run-1"
        step={2}
        events={[
          event({ type: 'agent_started' }),
          event({
            type,
            stop_reason: status === 'interrupted' ? 'interrupted' : status === 'failed' ? 'model_error' : 'final_answer',
          }),
        ]}
      />,
    )
    expect(html).toContain(`data-status="${status}"`)
    expect(html).toContain(label)
  })
})

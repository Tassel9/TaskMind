/** Context Inspector：验证后端事件数据可以直接形成可解释界面。 */

import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import type { AgentEvent } from '../api/types'
import ContextInspector from './ContextInspector'

function contextEvent(): AgentEvent {
  return {
    event_id: 'context-1',
    run_id: 'run-1',
    conversation_id: 'conversation-1',
    sequence: 1,
    type: 'model_started',
    event_time: '2026-08-22T00:00:00Z',
    step: 2,
    provider: 'fake',
    model: 'fake-model',
    message: null,
    tool_call: null,
    tool_result: null,
    usage: null,
    stop_reason: null,
    approval_decision: null,
    original_estimated_input_tokens: 12_400,
    prepared_input_tokens: 8_100,
    context_window: 128_000,
    input_budget: 24_000,
    working_input_budget: 16_000,
    trigger_tokens: 12_000,
    target_tokens: 8_000,
    prepared_usage_ratio: 0.3375,
    message_tokens_before: 8_700,
    message_tokens_after: 4_700,
    tool_schema_tokens: 3_200,
    tool_result_tokens_before: 6_800,
    tool_result_tokens_after: 2_100,
    skill_catalog_tokens: 300,
    active_skill_tokens: 500,
    compaction_stage: 'tool_results_and_rounds',
    compacted_tool_results: 4,
    removed_tool_rounds: 3,
    summary_updated: true,
    summary_provider: 'qwen',
    summary_model: 'qwen-turbo',
    summary_duration_ms: 810,
    summary_usage: {
      input_tokens: 900,
      output_tokens: 100,
      total_tokens: 1_000,
      model_calls: 1,
    },
  }
}

describe('ContextInspector', () => {
  it('展示窗口、预算与压缩动作', () => {
    const html = renderToStaticMarkup(<ContextInspector events={[contextEvent()]} />)
    expect(html).toContain('模型步骤')
    expect(html).toContain('128k')
    expect(html).toContain('6.3%')
    expect(html).toContain('50.6%')
    expect(html).toContain('工作预算')
    expect(html).toContain('12k / 8k')
    expect(html).toContain('4 个工具结果已压缩')
    expect(html).toContain('3 个旧工具轮已移除')
    expect(html).toContain('会话摘要已更新')
    expect(html).toContain('qwen / qwen-turbo')
    expect(html).toContain('810 ms')
    expect(html).toContain('1k')
    expect(html).toContain('记忆、任务与系统消息合并计入消息与注入内容')
    expect(html).not.toContain('为什么这轮可能更贵')
  })

  it('沿用历史事件的实际策略，区分提高上限和真正用到扩额', () => {
    const event = contextEvent()
    event.tool_budget_allocation = {
      mode: 'watermark', base: 10080, effective: 17280, reason: 'watermark',
    }
    const within = renderToStaticMarkup(<ContextInspector events={[event]} />)
    expect(within).toContain('高低水位')
    expect(within).toContain('未使用额外额度')
    expect(within).toContain('4,700 Token')
    const used = renderToStaticMarkup(<ContextInspector events={[{
      ...event, tool_result_tokens_before: 13000, tool_result_tokens_after: 13000,
    }]} />)
    expect(used).toContain('已使用额外额度')
    expect(used).toContain('17,280')
    expect(used).toContain('10,080')
    expect(used).toContain('0 Token')
    const old = renderToStaticMarkup(<ContextInspector events={[contextEvent()]} />)
    expect(old).not.toContain('工具结果预算')
  })

  it('区分余量不足时的字段预览和整轮移除', () => {
    const html = renderToStaticMarkup(<ContextInspector events={[{
      ...contextEvent(), tool_budget_allocation: {
        mode: 'watermark', base: 10080, effective: 10080, reason: 'field_preview',
      },
      tool_result_tokens_before: 14477,
      tool_result_tokens_after: 6341,
      compacted_tool_results: 3,
      removed_tool_rounds: 0,
    }]} />)
    expect(html).toContain('在基础额度内保留指定字段')
    expect(html).toContain('8,136 Token')
    expect(html).not.toContain('旧工具轮已移除')
  })

  it('没有模型请求时显示明确空状态', () => {
    const html = renderToStaticMarkup(<ContextInspector events={[]} />)
    expect(html).toContain('暂无上下文数据')
  })
})

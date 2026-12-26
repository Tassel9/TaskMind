// @vitest-environment happy-dom
/** Activity：人类可读事件描述 + 列表渲染测试。 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { renderToStaticMarkup } from 'react-dom/server'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { AgentEvent, Run } from '../api/types'
import * as runs from '../api/runs'
import * as artifacts from '../api/artifacts'
import { useEventsStore } from '../stores/events'
import RunActivity, {
  ActivityItems,
  ActivityTechnicalDetails,
  RunInspectorOverview,
  buildActivityEntries,
  describeActivity,
} from './RunActivity'

afterEach(cleanup)

function event(partial: Partial<AgentEvent>): AgentEvent {
  return {
    event_id: 'evt-1',
    run_id: 'run-1',
    conversation_id: null,
    sequence: 1,
    type: 'agent_started',
    event_time: '2026-08-20T00:00:00+00:00',
    step: null,
    provider: null,
    model: null,
    message: null,
    tool_call: null,
    tool_result: null,
    usage: null,
    stop_reason: null,
    approval_decision: null,
    ...partial,
  }
}

describe('执行详情抽屉', () => {
  it('运行结束后补取最后一轮用量和文件，恢复操作只在正文展示', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const runId = 'run-1'
    const original = useEventsStore.getState()
    const trace = vi.spyOn(runs, 'getRunTrace').mockResolvedValue({
      events: [event({ type: 'agent_started' })],
    } as Awaited<ReturnType<typeof runs.getRunTrace>>)
    const files = vi.spyOn(artifacts, 'listArtifacts').mockResolvedValue([])
    vi.spyOn(runs, 'getRun').mockResolvedValue({ id: runId, status: 'running' } as Run)
    try {
      useEventsStore.setState({ runStatuses: { [runId]: 'running' } })
      render(<QueryClientProvider client={client}><RunActivity runId={runId} /></QueryClientProvider>)
      await waitFor(() => expect(client.isFetching()).toBe(0))
      expect(trace).toHaveBeenCalledOnce()
      expect(files).toHaveBeenCalledOnce()
      files.mockResolvedValueOnce([{ id: 'copy' } as artifacts.Artifact])
      act(() => useEventsStore.setState({ runStatuses: { [runId]: 'interrupted' } }))
      await screen.findByText('已登记 1 个文件或链接')
      expect(trace).toHaveBeenCalledTimes(2)
      expect(files).toHaveBeenCalledTimes(2)
      expect(screen.getByText('已中断')).toBeTruthy()
      expect(screen.queryByText('从断点继续')).toBeNull()
    } finally {
      cleanup()
      client.clear()
      vi.restoreAllMocks()
      useEventsStore.setState(original)
    }
  })
})

describe('describeActivity', () => {
  it('工具事件转人话', () => {
    expect(
      describeActivity(
        event({
          type: 'tool_started',
          tool_call: { id: 'call-1', name: 'read_file', arguments: {} },
        }),
      ),
    ).toBe('运行 read_file')
    expect(
      describeActivity(
        event({
          type: 'tool_completed',
          tool_call: { id: 'call-1', name: 'read_file', arguments: {} },
          tool_result: {
            tool_call_id: 'call-1',
            tool_name: 'read_file',
            success: true,
            output: '...',
            error: null,
            duration_ms: 12,
          },
        }),
      ),
    ).toBe('完成 read_file')
    expect(
      describeActivity(
        event({
          type: 'tool_completed',
          tool_result: {
            tool_call_id: 'call-1',
            tool_name: 'bash',
            success: false,
            output: null,
            error: 'boom',
            duration_ms: 3,
          },
        }),
      ),
    ).toBe('失败 bash')
  })

  it('审批 / 完成 / 失败事件', () => {
    expect(
      describeActivity(
        event({
          type: 'tool_approval_required',
          tool_call: { id: 'c', name: 'run_command', arguments: {} },
        }),
      ),
    ).toContain('等待审批')
    expect(describeActivity(event({ type: 'agent_completed' }))).toBe('执行完成')
    expect(
      describeActivity(event({ type: 'agent_failed', stop_reason: 'model_error' })),
    ).toBe('执行失败')
  })
})

describe('ActivityItems', () => {
  it('空状态', () => {
    const html = renderToStaticMarkup(<ActivityItems events={[]} />)
    expect(html).toContain('暂无活动')
  })

  it('把同一个工具的开始与完成事件合成一条记录', () => {
    const events: AgentEvent[] = [
      event({
        event_id: 'e1',
        sequence: 1,
        type: 'tool_started',
        tool_call: { id: 'c1', name: 'read_file', arguments: { path: 'README.md' } },
      }),
      event({
        event_id: 'e2',
        sequence: 2,
        type: 'tool_completed',
        tool_call: { id: 'c1', name: 'read_file', arguments: {} },
        tool_result: {
          tool_call_id: 'c1',
          tool_name: 'read_file',
          success: true,
          output: 'ok',
          error: null,
          duration_ms: 5,
        },
      }),
    ]
    const entries = buildActivityEntries(events)
    expect(entries).toHaveLength(1)
    expect(entries[0]).toMatchObject({
      id: 'c1',
      label: '已读取文件',
      meta: 'read_file',
      state: 'done',
    })

    const html = renderToStaticMarkup(<ActivityItems events={events} />)
    expect(html.match(/已读取文件/g)).toHaveLength(1)
    expect(html).toContain('activity-item--done')
    expect(html).not.toContain('activity-item--active')
  })

  it('Technical details 默认折叠但保留原始分析证据', () => {
    const events = [event({ event_id: 'raw-1', provider: 'fake', model: 'test-model' })]
    const html = renderToStaticMarkup(<ActivityTechnicalDetails events={events} />)
    expect(html).toContain('<details class="activity-details activity-section">')
    expect(html).not.toContain('<details class="activity-details activity-section" open="">')
    expect(html).toContain('技术详情')
    expect(html).toContain('test-model')
  })

  it('审批完成进入执行时间线，不让等待状态成为最后一条证据', () => {
    const events = [
      event({ type: 'tool_approval_required', tool_call: { id: 'c1', name: 'computer_type', arguments: {} } }),
      event({ event_id: 'approved', sequence: 2, type: 'tool_approval_completed', approval_decision: 'approved', tool_call: { id: 'c1', name: 'computer_type', arguments: {} } }),
    ]
    const entries = buildActivityEntries(events)
    expect(entries.map((entry) => entry.label)).toEqual(['等待你的审批', '审批已通过'])
    expect(entries.at(-1)?.state).toBe('done')
  })

  it('执行抽屉按需切换上下文及用量，保留时间线、预算和缓存语义', () => {
    const events = [
      event({ event_id: 'started', sequence: 1, type: 'agent_started' }),
      event({
        event_id: 'model',
        sequence: 2,
        type: 'model_started',
        step: 1,
        prepared_input_tokens: 12_000,
        usage: null,
        working_input_budget: 24_000,
        tool_result_tokens_before: 8_000,
        tool_result_tokens_after: 2_000,
        compaction_stage: 'tool_results',
      }),
      ...Array.from({ length: 9 }, (_, index) => event({
        event_id: `tool-${index}`,
        sequence: index + 3,
        type: 'tool_started',
        tool_call: { id: `call-${index}`, name: 'read_file', arguments: {} },
      })),
    ]
    const { container } = render(
      <RunInspectorOverview
        events={events}
        usageSummary={{
          main_agent: { input_tokens: 10_000, output_tokens: 500, total_tokens: 10_500, model_calls: 2 },
          context_summary: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
          memory_reflection: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
          memory_maintenance: { input_tokens: 0, output_tokens: 0, total_tokens: 0 },
          provider_total: { input_tokens: 10_000, output_tokens: 500, total_tokens: 10_500, model_calls: 2 },
          tool_schema_tokens_estimated: 3_000,
          memory_reflection_status: 'not_run',
          memory_reflection_skip_reason: null,
          context_summary_status: 'not_run',
          context_summary_provider: null,
          context_summary_model: null,
          context_summary_duration_ms: 0,
          main_agent_chargeable_tokens: 2_500,
          run_budget_status: 'active',
          run_budget_reason: null,
          run_budget_warning_tokens: 50_000,
          run_budget_finalization_tokens: 75_000,
          run_budget_hard_tokens: 100_000,
          run_budget_warning_model_calls: 8,
          run_budget_finalization_model_calls: 10,
          run_budget_hard_model_calls: 12,
        }}
      />,
    )

    expect(container.textContent).toContain('另有 2 条活动')
    expect(container.querySelectorAll('.activity-item--active')).toHaveLength(8)
    expect(container.textContent).not.toContain('工作预算')
    fireEvent.click(screen.getByRole('button', { name: '上下文' }))
    expect(container.textContent).toContain('12k')
    expect(container.textContent).toContain('8k')
    expect(container.textContent).toContain('2k')
    fireEvent.click(screen.getByRole('button', { name: '用量' }))
    expect(container.textContent).toContain('2.5k 计入预算')
    expect(container.textContent).toContain('本轮没有摘要和后台记忆开销')
  })

  it('切换到用量显示本轮步骤的输入、输出和缓存命中率', () => {
    const events = [
      event({ type: 'agent_started' }),
      event({ type: 'model_started', event_id: 'evt-2', step: 1 }),
      event({ type: 'model_completed', event_id: 'evt-3', step: 1,
        usage: { input_tokens: 500, output_tokens: 300, total_tokens: 800, cached_input_tokens: 400 } }),
      event({ type: 'agent_completed', event_id: 'evt-4', event_time: '2026-08-20T00:00:10+00:00' }),
    ]
    const { container } = render(<RunInspectorOverview events={events} />)
    expect(container.textContent).toContain('模型步骤1')
    expect(container.textContent).toContain('工具调用0')
    expect(container.textContent).toContain('10.0s')
    fireEvent.click(screen.getByRole('button', { name: '用量' }))
    expect(container.textContent).toContain('输入 500 · 输出 300 · 缓存命中率 80%')
  })

  it('没有工具结果和压缩时显示实际计数和状态', () => {
    const { container } = render(<RunInspectorOverview events={[event({
      type: 'model_started', step: 1, prepared_input_tokens: 1_000, working_input_budget: 16_000,
      tool_result_tokens_before: 0, tool_result_tokens_after: 0, compaction_stage: 'none',
    })]} />)
    fireEvent.click(screen.getByRole('button', { name: '上下文' }))
    expect(container.textContent).toContain('工具结果0')
    expect(container.textContent).toContain('本步骤未触发压缩')
  })

  it('重连先收到持久终态与时间时，旧事件不再持续计时', () => {
    const events = [
      event({ type: 'agent_started' }),
      event({ type: 'tool_started', tool_call: { id: 'c1', name: 'write_file', arguments: {} } }),
    ]
    const { container } = render(<RunInspectorOverview
      events={events} status="interrupted" recordedSteps={3} finishedAt="2026-08-20T00:00:30+00:00"
    />)
    expect(container.textContent).toContain('模型步骤3')
    expect(container.textContent).toContain('30.0s')
    expect(container.querySelector('.activity-item--active')).toBeNull()
    expect(container.querySelector('.activity-item--done')).toBeNull()
  })

  it('中断时未收到回执的工具调用既未标记成功也不继续显示加载', () => {
    const entries = buildActivityEntries([
      event({ type: 'tool_started', tool_call: { id: 'write', name: 'write_file', arguments: {} } }),
      event({ type: 'agent_failed', stop_reason: 'interrupted' }),
    ])
    expect(entries.map((entry) => entry.state)).toEqual(['neutral', 'neutral'])
    expect(entries.at(-1)?.label).toBe('执行已中断')
  })
})

describe('Post-Run Memory 可观察性（未触发 / 跳过 / 失败 / 完成）', () => {
  it('reflection skipped 区分后台丢弃原因与普通跳过', () => {
    expect(
      describeActivity(
        event({
          type: 'memory_reflection_skipped',
          reflection_skip_reason: 'post_run_dropped:closed',
        }),
      ),
    ).toBe('上下文整理未执行（后台任务被丢弃：closed）')
    expect(
      describeActivity(
        event({
          type: 'memory_reflection_skipped',
          reflection_skip_reason: 'gate:smalltalk',
        }),
      ),
    ).toBe('上下文整理已跳过（gate:smalltalk）')
  })

  it('reflection failed 有独立标签', () => {
    expect(
      describeActivity(event({ type: 'memory_reflection_failed' })),
    ).toBe('上下文保存失败')
  })

  it('buildActivityEntries 把 started 的 active 项按终态收口', () => {
    const started = event({
      type: 'memory_reflection_started',
      event_id: 'evt-start',
    })
    const skipped = event({
      type: 'memory_reflection_skipped',
      event_id: 'evt-skip',
      reflection_skip_reason: 'post_run_dropped:saturated',
    })
    const entries = buildActivityEntries([started, skipped])
    const reflection = entries.find((entry) => entry.label === '保存有用上下文')
    expect(reflection?.state).toBe('done')
  })

  it('只有 skipped 没有 started 时也会生成一条记录', () => {
    const entries = buildActivityEntries([
      event({
        type: 'memory_reflection_skipped',
        reflection_skip_reason: 'post_run_dropped:closed',
      }),
    ])
    expect(
      entries.some((entry) => entry.label.includes('后台任务被丢弃')),
    ).toBe(true)
  })
})

import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'

import { listArtifacts } from '../api/artifacts'
import { getRun, getRunTrace } from '../api/runs'
import type { AgentEvent, Run, RunUsageSummary } from '../api/types'
import { mergeRunEvents } from '../agent/runAnalysis'
import {
  buildTurnView,
  deliveryLabel,
  formatDuration,
  formatTokens,
  formatCacheHitRate,
  toolActiveLabel,
  toolDoneLabel,
} from '../agent/turnPresentation'
import { useEventsStore } from '../stores/events'
import { Icon } from './Icon'
import ContextInspector from './ContextInspector'
import UsageInspector from './UsageInspector'
import { EmptyState } from './ui'
import './RunInspector.css'

export type ActivityState = 'active' | 'done' | 'failed' | 'waiting' | 'neutral'

export interface ActivityEntry {
  id: string
  label: string
  meta?: string
  state: ActivityState
  time?: string
}

/** 保留单事件到人类可读描述的转换，详细测试与 fallback 会复用。 */
export function describeActivity(event: AgentEvent): string {
  switch (event.type) {
    case 'agent_started':
      return '开始执行'
    case 'model_started':
      return '思考中'
    case 'model_completed':
      return event.message?.tool_calls?.length ? '选择下一步动作' : '生成回复'
    case 'run_budget_warning':
      return '执行用量达到预警线'
    case 'run_budget_finalizing':
      return '达到用量收口线，生成最终答复'
    case 'run_budget_exceeded':
      return '执行用量达到上限'
    case 'tool_started':
      return `运行 ${event.tool_call?.name ?? '工具'}`
    case 'tool_completed':
      return event.tool_result?.success
        ? `完成 ${event.tool_result.tool_name}`
        : `失败 ${event.tool_result?.tool_name ?? '工具'}`
    case 'tool_approval_required':
      return '等待审批'
    case 'tool_approval_completed':
      return event.approval_decision === 'approved' ? '已批准' : '已拒绝'
    case 'memory_reflection_started':
      return '保存有用上下文'
    case 'memory_reflection_completed':
      return '上下文已保存'
    case 'memory_reflection_failed':
      return '上下文保存失败'
    case 'memory_reflection_skipped':
      return event.reflection_skip_reason?.startsWith('post_run_dropped:')
        ? `上下文整理未执行（后台任务被丢弃：${event.reflection_skip_reason.slice('post_run_dropped:'.length)}）`
        : `上下文整理已跳过${event.reflection_skip_reason ? `（${event.reflection_skip_reason}）` : ''}`
    case 'agent_completed': {
      const report = event.verification ?? event.result?.verification
      return report ? deliveryLabel(report) : '执行完成'
    }
    case 'agent_cancelled':
      return '执行已取消'
    case 'agent_failed':
      return event.stop_reason === 'interrupted' ? '执行已中断' : '执行失败'
    default:
      return event.type.replaceAll('_', ' ')
  }
}

/**
 * 把 tool_started + tool_completed 合并成一条 Activity，隐藏模型协议噪声。
 * 原始事件仍保留在 details 中，不改变 Store 或 Trace。
 */
export function buildActivityEntries(events: AgentEvent[]): ActivityEntry[] {
  const entries: ActivityEntry[] = []
  const toolIndexes = new Map<string, number>()
  const toolArguments = new Map<string, unknown>()
  let lastThinkingIndex: number | null = null

  for (const event of events) {
    if (event.type === 'tool_started' && event.tool_call) {
      const entry: ActivityEntry = {
        id: event.tool_call.id,
        label: toolActiveLabel(event.tool_call.name, event.tool_call.name === 'computer_type' ? {} : event.tool_call.arguments),
        meta: event.tool_call.name,
        state: 'active',
        time: formatEventTime(event.event_time),
      }
      toolIndexes.set(event.tool_call.id, entries.length)
      toolArguments.set(event.tool_call.id, event.tool_call.arguments)
      entries.push(entry)
      lastThinkingIndex = null
      continue
    }

    if (event.type === 'tool_completed' && event.tool_result) {
      const callId = event.tool_result.tool_call_id
      const existingIndex = toolIndexes.get(callId)
      const state: ActivityState = event.tool_result.success ? 'done' : 'failed'
      const next: ActivityEntry = {
        id: callId,
        label: toolDoneLabel(
          event.tool_result.tool_name,
          event.tool_call?.arguments ?? toolArguments.get(callId),
          event.tool_result.success,
          event.tool_result.output,
        ),
        meta: event.tool_result.tool_name,
        state,
        time: formatEventTime(event.event_time),
      }
      if (existingIndex === undefined) entries.push(next)
      else entries[existingIndex] = next
      lastThinkingIndex = null
      continue
    }

    if (event.type === 'tool_approval_required') {
      entries.push({
        id: event.event_id,
        label: '等待你的审批',
        meta: event.tool_call?.name,
        state: 'waiting',
        time: formatEventTime(event.event_time),
      })
      lastThinkingIndex = null
      continue
    }

    if (event.type === 'tool_approval_completed') {
      const approved = event.approval_decision === 'approved'
      entries.push({
        id: event.event_id,
        label: approved ? '审批已通过' : '审批已拒绝',
        meta: event.tool_call?.name,
        state: approved ? 'done' : 'failed',
        time: formatEventTime(event.event_time),
      })
      lastThinkingIndex = null
      continue
    }

    if (event.type === 'model_started') {
      const entry: ActivityEntry = {
        id: event.event_id,
        label: '思考下一步',
        state: 'active',
        time: formatEventTime(event.event_time),
      }
      lastThinkingIndex = entries.length
      entries.push(entry)
      continue
    }

    if (event.type.startsWith('run_budget_')) {
      const failed = event.type === 'run_budget_exceeded'
      entries.push({
        id: event.event_id,
        label: describeActivity(event),
        meta: typeof event.run_budget_reason === 'string'
          ? event.run_budget_reason
          : undefined,
        state: failed ? 'failed' : event.type === 'run_budget_warning' ? 'waiting' : 'active',
        time: formatEventTime(event.event_time),
      })
      lastThinkingIndex = null
      continue
    }

    if (event.type === 'model_completed' && lastThinkingIndex !== null) {
      const hasTools = (event.message?.tool_calls?.length ?? 0) > 0
      entries[lastThinkingIndex] = {
        ...entries[lastThinkingIndex],
        label: hasTools ? '已选择下一步动作' : '已生成回复',
        state: 'done',
      }
      continue
    }

    if (event.type === 'memory_reflection_started') {
      entries.push({
        id: event.event_id,
        label: '保存有用上下文',
        state: 'active',
        time: formatEventTime(event.event_time),
      })
      continue
    }

    if (
      event.type === 'memory_reflection_completed' ||
      event.type === 'memory_reflection_failed' ||
      event.type === 'memory_reflection_skipped'
    ) {
      // 收口 Reflection 时间线：started 留下的 active 项置为终态。
      const startIndex = entries.findIndex(
        (entry) => entry.label === '保存有用上下文' && entry.state === 'active',
      )
      if (startIndex >= 0) {
        entries[startIndex] = {
          ...entries[startIndex],
          state:
            event.type === 'memory_reflection_completed'
              ? 'done'
              : event.type === 'memory_reflection_failed'
                ? 'failed'
                : 'done',
        }
      } else {
        entries.push({
          id: event.event_id,
          label: describeActivity(event),
          state: event.type === 'memory_reflection_failed' ? 'failed' : 'done',
          time: formatEventTime(event.event_time),
        })
      }
      continue
    }

    if (event.type === 'agent_completed' || event.type === 'agent_failed' || event.type === 'agent_cancelled') {
      // 中断时没有回执的操作保持未知，避免在终态继续显示加载或成功标记。
      for (const entry of entries) {
        if (entry.state === 'active') entry.state = 'neutral'
      }
      const report = event.verification ?? event.result?.verification
      entries.push({
        id: event.event_id,
        label: describeActivity(event),
        state: event.type === 'agent_cancelled' || event.stop_reason === 'interrupted' ? 'neutral'
          : event.type === 'agent_failed' || report?.status === 'unsatisfied' ? 'failed'
          : report?.status === 'unknown' ? 'neutral' : 'done',
        time: formatEventTime(event.event_time),
      })
    }
  }

  return entries
}

function formatEventTime(iso: string): string {
  const date = new Date(iso)
  return Number.isNaN(date.getTime())
    ? ''
    : date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

function rawDetail(event: AgentEvent): string {
  const parts = [`#${event.sequence}`, event.type]
  if (event.step != null) parts.push(`step ${event.step}`)
  if (event.tool_call?.name) parts.push(event.tool_call.name)
  return parts.join(' · ')
}

export function ActivityTechnicalDetails({
  events,
}: {
  events: AgentEvent[]
}): React.JSX.Element | null {
  if (events.length === 0) return null
  const providerEvent = events.find((event) => event.provider || event.model)
  return (
    <details className="activity-details activity-section">
      <summary>技术详情</summary>
      <dl className="activity-technical-meta">
        <div><dt>提供方</dt><dd>{providerEvent?.provider ?? '—'}</dd></div>
        <div><dt>模型</dt><dd>{providerEvent?.model ?? '—'}</dd></div>
      </dl>
      <div className="activity-details__list">
        {events.map((event) => (
          <details key={event.event_id}>
            <summary>{rawDetail(event)}</summary>
            <pre>{JSON.stringify(event, null, 2)}</pre>
          </details>
        ))}
      </div>
    </details>
  )
}

export function ActivityItems({
  events,
  limit,
  terminal = false,
}: {
  events: AgentEvent[]
  limit?: number
  terminal?: boolean
}): React.JSX.Element {
  const entries = buildActivityEntries(events)
  if (terminal) {
    // 重连后的终态有时先于对应事件到达。没有回执的操作保持未确认。
    for (const entry of entries) {
      if (entry.state === 'active') entry.state = 'neutral'
    }
  }
  if (entries.length === 0) {
    return <EmptyState title="暂无活动" hint="运行进度会显示在这里。" />
  }
  const visible = limit === undefined ? entries : entries.slice(-limit)
  const hiddenCount = entries.length - visible.length
  return (
    <>
      <ol className="activity-list">
        {visible.map((entry) => (
          <li key={entry.id} className={`activity-item activity-item--${entry.state}`}>
            <span className="activity-item__marker">
              {entry.state === 'done' && <Icon name="check" size={12} />}
              {entry.state === 'failed' && <Icon name="alert" size={13} />}
              {entry.state === 'waiting' && <Icon name="pause" size={12} />}
            </span>
            <div className="activity-item__content">
              <div>{entry.label}</div>
              {entry.time ? <time>{entry.time}</time> : null}
            </div>
          </li>
        ))}
      </ol>
      {hiddenCount > 0 ? (
        <p className="activity-list__more">另有 {hiddenCount} 条活动，可在完整详情中查看</p>
      ) : null}
    </>
  )
}

const STATUS_LABEL: Record<string, string> = {
  pending: '准备中',
  running: '执行中',
  completed: '运行已结束',
  failed: '失败',
  cancelled: '已取消',
  interrupted: '已中断',
}

function isRunning(status?: string): boolean {
  return status === 'running' || status === 'pending'
}

type InspectorTab = '过程' | '上下文' | '用量'
const INSPECTOR_TABS: InspectorTab[] = ['过程', '上下文', '用量']

export function RunInspectorOverview({
  events,
  verification,
  artifactCount = 0,
  usageSummary,
  status,
  finishedAt,
  recordedSteps,
}: {
  events: AgentEvent[]
  status?: string
  finishedAt?: string | null
  recordedSteps?: number
  verification?: Run['verification']
  artifactCount?: number
  usageSummary?: RunUsageSummary | null
}): React.JSX.Element {
  const [selected, setSelected] = useState<InspectorTab>('过程')
  const end = finishedAt && Date.parse(finishedAt)
  const terminal = Boolean(status && !isRunning(status))
  const view = buildTurnView(events, { now: end || Date.now() })
  const missingEnd = terminal && !end && !events.some((event) =>
    ['agent_completed', 'agent_failed', 'agent_cancelled'].includes(event.type),
  )
  const report = verification ?? view.verification
  return (
    <>
      <div className="tm-inspector-nav" role="group" aria-label="执行详情栏目">
        {INSPECTOR_TABS.map((tab) => (
          <button key={tab} type="button" aria-pressed={tab === selected} onClick={() => setSelected(tab)}>
            {tab}
          </button>
        ))}
      </div>
      <div className="tm-inspector-body" key={selected}>
        {selected === '过程' && (
          <>
            <dl className="tm-inspector-overview">
              <div><dt>模型步骤</dt><dd>{view.steps || recordedSteps || 0}</dd></div>
              <div><dt>工具调用</dt><dd>{view.toolCount}</dd></div>
              <div><dt>耗时</dt><dd>{formatDuration(missingEnd ? null : view.durationMs) || '—'}</dd></div>
              {view.targetApp && <div><dt>目标</dt><dd>{view.targetApp}</dd></div>}
            </dl>
            {view.error && <p className="tm-inspector-note">{view.error.message}</p>}
            {report && <p className="tm-inspector-note">{deliveryLabel(report)} · {report.path}</p>}
            {artifactCount > 0 && <p className="tm-inspector-note">已登记 {artifactCount} 个文件或链接</p>}
            <h3>最近活动</h3>
            <ActivityItems events={events} limit={8} terminal={terminal} />
          </>
        )}
        {selected === '上下文' && <ContextInspector events={events} />}
        {selected === '用量' && (
          <>
            {view.usage && (
              <p className="tm-inspector-note">
                输入 {formatTokens(view.usage.inputTokens)} · 输出 {formatTokens(view.usage.outputTokens)}
                {' · '}缓存命中率 {formatCacheHitRate(view.usage.cacheHitRate)}
              </p>
            )}
            {(usageSummary || !view.usage) && <UsageInspector summary={usageSummary} />}
          </>
        )}
      </div>
    </>
  )
}

export default function RunActivity({
  runId,
  onClose,
  onOpenFullDetail,
}: {
  runId: string | null
  onClose?: () => void
  onOpenFullDetail?: (runId: string) => void
}): React.JSX.Element {
  const liveEvents = useEventsStore((state) => runId ? state.eventsByRun[runId] : undefined)
  const liveStatus = useEventsStore((state) => runId ? state.runStatuses[runId] : undefined)
  const runQuery = useQuery({
    queryKey: ['run', runId],
    queryFn: () => getRun(runId!),
    enabled: runId !== null,
    refetchInterval: (query) => isRunning(query.state.data?.status ?? liveStatus) ? 2500 : false,
  })
  const run = runQuery.data
  const status = isRunning(run?.status) && liveStatus ? liveStatus : run?.status ?? liveStatus
  const running = isRunning(status)
  const traceQuery = useQuery({
    queryKey: ['run-trace', runId],
    queryFn: () => getRunTrace(runId!),
    enabled: runId !== null,
    refetchInterval: running ? 2500 : false,
  })
  const artifactsQuery = useQuery({
    queryKey: ['artifacts', 'run', runId],
    queryFn: () => listArtifacts({ runId: runId!, limit: 100 }),
    enabled: runId !== null,
    refetchInterval: running ? 3000 : false,
  })
  const events = mergeRunEvents(traceQuery.data?.events ?? [], liveEvents ?? [])
  const previous = useRef({ runId, running })
  const refreshTrace = traceQuery.refetch
  const refreshArtifacts = artifactsQuery.refetch
  useEffect(() => {
    // 最后一次定时刷新可能早于终态。核对本次用量和文件后停止轮询。
    if (previous.current.runId === runId && previous.current.running && !running) {
      void refreshTrace()
      void refreshArtifacts()
    }
    previous.current = { runId, running }
  }, [runId, running, refreshTrace, refreshArtifacts])
  const report = useEventsStore((state) => runId ? state.verifications[runId] : null)

  return (
    <aside id="tm-execution-detail" className="tm-inspector" aria-label="执行详情">
      <header>
        <strong>执行详情</strong>
        {status && <span>{STATUS_LABEL[status] ?? status}</span>}
        {onClose && (
          <button type="button" data-execution-close onClick={onClose} aria-label="关闭执行详情">
            <Icon name="close" />
          </button>
        )}
      </header>
      {runQuery.isError || traceQuery.isError ? (
        <p className="tm-inspector-note" role="status">部分历史数据暂时无法加载，已保留收到的实时事件。</p>
      ) : null}
      {!runId ? (
        <EmptyState title="暂无执行记录" hint="开始执行任务后可在这里查看过程。" />
      ) : (
        <RunInspectorOverview
          key={runId}
          events={events}
          verification={run?.verification ?? report}
          artifactCount={artifactsQuery.data?.length ?? 0}
          usageSummary={traceQuery.data?.usage}
          status={status}
          recordedSteps={traceQuery.data?.run?.steps}
          finishedAt={run?.completed_at ?? traceQuery.data?.run?.completed_at}
        />
      )}
      {runId && onOpenFullDetail && (
        <footer>
          <span className="mono">{runId.slice(0, 8)}</span>
          <button type="button" onClick={() => onOpenFullDetail(runId)}>
            查看完整记录 <Icon name="external" size={14} />
          </button>
        </footer>
      )}
    </aside>
  )
}

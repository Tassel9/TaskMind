import { useMemo, useState } from 'react'

import type { AgentEvent, Task, VerificationReport } from '../api/types'
import { buildTurnView, humanizeRunError, type TurnView } from '../agent/turnPresentation'
import { useEventsStore } from '../stores/events'
import AssistantAuthor from './AssistantAuthor'
import { AssistantContent } from './AssistantContent'
import CurrentTaskPanel from './CurrentTaskPanel'
import { Icon } from './Icon'
import './ConversationTurn.css'

interface LiveAgentTurnProps {
  runId: string | null
  runStatus?: string
  step: number | null
  events: AgentEvent[]
  verification?: VerificationReport | null
  tasks?: Task[]
  awaitingReceipt?: boolean
  historyOnly?: boolean
  streamText?: string
  onRecover?: () => void | Promise<void>
}

// 断线后可能只收到 run.list，不能继续显示旧的“正在执行”或沿用过期增量。
function effectiveStatus(view: TurnView, persisted?: string): TurnView['status'] {
  switch (persisted) {
    case 'interrupted':
    case 'cancelled':
    case 'failed':
    case 'completed':
      return persisted
    default:
      return view.status
  }
}

export default function LiveAgentTurn({
  runId, step, events, runStatus, verification, tasks = [], historyOnly = false,
  streamText, onRecover, awaitingReceipt,
}: LiveAgentTurnProps): React.JSX.Element | null {
  const liveText = useEventsStore((state) =>
    runId && step !== null ? (state.streamTextByRun[runId]?.[step] ?? '') : '',
  )
  const [recovering, setRecovering] = useState(false)
  const view = useMemo(() => buildTurnView(events), [events])
  const status = effectiveStatus(view, runStatus)
  const pendingPublication = status === 'interrupted' && view.tools.some(
    (tool) => tool.name === 'artifact_publish' && tool.state === 'active',
  )
  const report = verification ?? view.verification
  const terminal = ['completed', 'failed', 'interrupted', 'cancelled'].includes(status)
  const text = terminal || report ? view.finalText : streamText ?? liveText
  const error = status === 'interrupted' || status === 'failed'
    ? (view.status === status ? view.error : null) ?? humanizeRunError(status === 'failed' ? null : status)
    : null
  // 进度摘要不显示正在输入的文字或工具参数，审批细节由对应的审批控件呈现。
  const operatingComputer = view.tools.some((tool) => tool.state === 'active' && tool.isComputer)
  const action = operatingComputer ? '正在操作电脑' : view.currentAction
  const labels: Record<TurnView['status'], string | null> = {
    thinking: text ? '正在生成回复' : '正在思考',
    working: action || '正在执行',
    waiting_approval: '等待审批',
    verifying: '正在核实操作结果',
    completed: report || historyOnly ? null : awaitingReceipt ? '运行结束 · 正在同步回执' : '运行结束 · 未启用核验',
    failed: error?.title ?? '执行失败',
    interrupted: '执行已中断',
    cancelled: '执行已取消',
  }
  const label = labels[status]
  const showTask = Boolean(runId && tasks.length)
  const statusIcon = status === 'interrupted' ? 'pause' : error || status === 'cancelled' ? 'alert' : null
  const showAuthor = !historyOnly && (!terminal || Boolean(text) || Boolean(error))
  const recover = async (): Promise<void> => {
    if (recovering || status !== 'interrupted' || !onRecover) return
    setRecovering(true)
    try {
      await onRecover()
    } finally {
      setRecovering(false)
    }
  }
  if (historyOnly && !runStatus && !events.length) return null
  if (!showTask && !showAuthor && !label) return null

  return (
    <section className="tm-turn" aria-label="本轮执行" data-status={status}>
      {showAuthor && <AssistantAuthor />}
      {showTask ? (
        <CurrentTaskPanel
          runId={runId}
          tasks={tasks}
          statusLabel={label}
          statusIcon={statusIcon}
          terminal={terminal}
          recentTools={view.tools}
        />
      ) : label && (
        <div className="tm-turn-state" role="status">
          {statusIcon
            ? <Icon name={statusIcon} size={15} />
            : !terminal && <span className="tm-thinking" aria-hidden="true" />}
          {label}
        </div>
      )}
      {error && (
        <div className="tm-turn-error">
          <p>{pendingPublication ? '发布回执尚未收到，继续后请先核对发布结果。' : error.message}</p>
          {error.technical && status === 'failed' && (
            <details>
              <summary>查看技术详情</summary>
              <code>{error.technical}</code>
            </details>
          )}
        </div>
      )}
      {!historyOnly && text && (
        <div className="tm-response">
          <AssistantContent content={text} streaming={!terminal} />
          {!terminal && <span className="stream-cursor" aria-hidden="true" />}
        </div>
      )}
      {status === 'interrupted' && onRecover && (
        <button type="button" className="tm-resume" disabled={recovering} onClick={() => void recover()}>
          {recovering ? '正在恢复…' : '从断点继续'}
        </button>
      )}
    </section>
  )
}

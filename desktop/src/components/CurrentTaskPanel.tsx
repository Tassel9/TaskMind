/** 任务步骤来自 Task，模型轮次和工具次数在执行详情中单独呈现。 */

import type { Task, TaskStatus } from '../api/types'
import { formatDuration, type ToolStepVM } from '../agent/turnPresentation'
import { Icon } from './Icon'
import './ConversationTurn.css'

const STATUS_LABEL: Record<TaskStatus, string> = {
  pending: '等待确认',
  active: '进行中',
  paused: '已暂停',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
}

const STATUS_ORDER: Record<TaskStatus, number> = {
  active: 0,
  pending: 1,
  paused: 2,
  failed: 3,
  completed: 4,
  cancelled: 5,
}

function currentStep(task: Task): string | null {
  return task.steps.find((step) => step.status === 'in_progress')?.title
    ?? task.steps.find((step) => step.status === 'blocked')?.title
    ?? task.steps.find((step) => step.status === 'todo')?.title
    ?? null
}

export function orderConversationTasks(tasks: Task[]): Task[] {
  return [...tasks].sort((left, right) => {
    const status = STATUS_ORDER[left.status] - STATUS_ORDER[right.status]
    return status || right.updated_at.localeCompare(left.updated_at)
  })
}

interface CurrentTaskPanelProps {
  tasks: Task[]
  runId?: string | null
  statusLabel?: string | null
  statusIcon?: 'alert' | 'pause' | null
  terminal?: boolean
  recentTools?: ToolStepVM[]
}

export default function CurrentTaskPanel({
  tasks, runId, statusLabel, statusIcon, terminal, recentTools = [],
}: CurrentTaskPanelProps): React.JSX.Element | null {
  const ordered = orderConversationTasks(tasks)
  // 会话可包含先前已结束的任务，优先选择明确关联该次运行的任务。
  const current = runId
    ? ordered.find((task) => task.run_ids.includes(runId))
      ?? ordered.find((task) => task.run_ids.length === 0 && task.status === 'active')
    : ordered[0]
  if (ordered.length === 0) return null

  const steps = current?.steps ?? []
  const done = steps.filter((step) => step.status === 'done').length
  const progress = steps.length > 0 ? `已完成 ${done}/${steps.length} 步` : null
  const step = current && !terminal ? currentStep(current) : null
  const phase = step && (!statusLabel || statusLabel === '正在思考')
    ? `当前步骤：${step}`
    : statusLabel ?? (progress ? null : current?.title)
  const summary = [progress, phase].filter(Boolean).join(' · ')

  const visibleTasks = current ? [current, ...ordered.filter((task) => task !== current)] : ordered
  return (
    <details className="tm-task" aria-label="当前会话任务">
      <summary>
        {steps.length > 0 && steps.length <= 10 ? (
          <span className="tm-task-bars" aria-hidden="true">
            {steps.map((item) => <i key={item.id} data-done={item.status === 'done'} />)}
          </span>
        ) : !statusIcon && <Icon name="runs" size={16} />}
        {statusIcon && <Icon name={statusIcon} size={15} />}
        <span>{summary || '会话任务'}</span>
        <Icon name="chevronDown" size={14} />
      </summary>
      <div className="tm-task-list">
        {recentTools.length > 0 && (
          <div className="tm-task-tools">
            <strong>最近操作</strong>
            <ol>
              {recentTools.slice(-3).map((tool) => {
                const pending = tool.state === 'active' || tool.state === 'waiting'
                const label = tool.name === 'computer_type' && tool.durationMs == null ? '输入文本' : tool.label
                return (
                  <li key={tool.id}>
                    <div>
                      {label}
                      {tool.approval === 'denied' && <small>审批已拒绝</small>}
                      {pending && terminal && <small>未收到回执</small>}
                      {tool.durationMs != null && <small>{formatDuration(tool.durationMs)}</small>}
                    </div>
                  </li>
                )
              })}
            </ol>
          </div>
        )}
        {ordered.length > 1 && <small>{ordered.length} 个任务</small>}
        {visibleTasks.map((task) => (
          <div key={task.id}>
            <strong>{task.title}</strong>
            <small>{task === current ? '当前任务 · ' : ''}{STATUS_LABEL[task.status]}</small>
            {task.goal && <p>{task.goal}</p>}
            <ol>
              {task.steps.map((item) => (
                <li key={item.id}>
                  <span aria-label={STEP_LABEL[item.status]} role="img">{STEP_MARK[item.status]}</span>
                  <div>{item.title}{item.note && <small>{item.note}</small>}</div>
                </li>
              ))}
            </ol>
          </div>
        ))}
      </div>
    </details>
  )
}

const STEP_LABEL = { done: '已完成', blocked: '受阻', in_progress: '进行中', todo: '待执行' }
const STEP_MARK = { done: '✓', blocked: '!', in_progress: '→', todo: '·' }

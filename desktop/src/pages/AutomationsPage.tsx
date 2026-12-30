import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'

import type { TaskRef } from '../api/dependencies'
import {
  cancelAutomation,
  listAutomations,
  pauseAutomation,
  resumeAutomation,
} from '../api/automations'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { EmptyState, ErrorState, LoadingState } from '../components/PageStates'
import { Icon } from '../components/Icon'
import { MandateHistory, type FollowupProps } from '../components/MandatePanel'
import TaskDependencies from '../components/TaskDependencies'
import { PageShell } from '../components/PageShell'
import { toast } from '../stores/toasts'

function scheduleText(schedule: {
  kind: string
  run_at: string | null
  interval_seconds: number | null
  cron_expr: string | null
  timezone: string
}): string {
  if (schedule.kind === 'once') {
    return schedule.run_at
      ? `单次 · ${new Date(schedule.run_at).toLocaleString('zh-CN')}`
      : '单次 · 未设置时间'
  }
  if (schedule.kind === 'interval') {
    const seconds = schedule.interval_seconds ?? 0
    if (seconds % 86_400 === 0) return `每 ${seconds / 86_400} 天`
    if (seconds % 3600 === 0) return `每 ${seconds / 3600} 小时`
    if (seconds % 60 === 0) return `每 ${seconds / 60} 分钟`
    return `每 ${seconds} 秒`
  }
  return `${schedule.cron_expr ?? 'Cron'} · ${schedule.timezone}`
}

function formatTime(iso: string | null): string {
  if (!iso) return '-'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString('zh-CN')
}

function automationStatusLabel(status: string): string {
  if (status === 'active') return '已启用'
  if (status === 'paused') return '已暂停'
  if (status === 'cancelled') return '已取消'
  if (status === 'completed') return '已触发'
  return status
}

export default function AutomationsPage({ focus, onOpenConversation }: FollowupProps): React.JSX.Element {
  const queryClient = useQueryClient()
  const [cancelTarget, setCancelTarget] = useState<string | null>(null)
  const [view, setView] = useState<'plans' | 'follow' | 'dependencies'>(focus ? 'follow' : 'plans')
  const [target, setTarget] = useState<TaskRef>()
  useEffect(() => {
    if (focus) setView('follow')
  }, [focus])

  const automationsQuery = useQuery({
    queryKey: ['automations'],
    queryFn: () => listAutomations(),
    refetchInterval: 4000,
  })
  const automations = automationsQuery.data ?? []

  const invalidate = (): void => {
    void queryClient.invalidateQueries({ queryKey: ['automations'] })
    void queryClient.invalidateQueries({ queryKey: ['runs'] })
  }

  const controlMutation = useMutation({
    mutationFn: (action: { id: string; op: 'pause' | 'resume' | 'cancel' }) => {
      if (action.op === 'pause') return pauseAutomation(action.id)
      if (action.op === 'resume') return resumeAutomation(action.id)
      return cancelAutomation(action.id)
    },
    onSuccess: (_data, action) => {
      const verb =
        action.op === 'pause' ? '已暂停' : action.op === 'resume' ? '已恢复' : '已取消'
      toast.info(`自动化${verb}`)
      invalidate()
    },
    onError: (err: unknown) => {
      toast.error(err instanceof Error ? err.message : String(err))
    },
  })

  return (
    <PageShell
      title="自动化"
      subtitle="管理定时计划、条件提醒和任务间的交付依赖。"
    >
      <div className="follow-tabs" role="group" aria-label="自动化视图">
        <button aria-pressed={view === 'plans'} onClick={() => setView('plans')}>定时计划</button>
        <button aria-pressed={view === 'follow'} onClick={() => setView('follow')}>条件跟进</button>
        <button aria-pressed={view === 'dependencies'} onClick={() => {
          setTarget(undefined)
          setView('dependencies')
        }}>交付依赖</button>
      </div>
      {view === 'follow' ? <MandateHistory focus={focus} onOpenConversation={onOpenConversation}
        onInspect={task => { setTarget(task); setView('dependencies') }} />
        : view === 'dependencies' ? <TaskDependencies initial={target} /> : automationsQuery.isPending ? (
        <LoadingState label="正在加载自动化…" />
      ) : automationsQuery.isError ? (
        <ErrorState
          message={String(automationsQuery.error)}
          onRetry={() => void automationsQuery.refetch()}
        />
      ) : automations.length === 0 ? (
        <EmptyState
          title="暂无自动化"
          hint="在对话中告诉 TaskMind 需要何时执行什么工作，创建后会显示在这里。"
          icon="automations"
        />
      ) : (
        <div className="automation-list">
          {automations.map((automation) => (
            <article key={automation.id} className={`automation-card automation-card--${automation.status}`}>
              <header className="automation-card__header">
                <div className="automation-card__identity">
                  <span className="automation-card__icon"><Icon name="automations" size={16} /></span>
                  <div>
                    <strong>{automation.title}</strong>
                    <span className="mono">{automation.id.slice(0, 8)}</span>
                  </div>
                </div>
                <span className={`automation-state automation-state--${automation.status}`}>{automationStatusLabel(automation.status)}</span>
              </header>

              <dl className="schedule-overview">
                <div><dt>执行计划</dt><dd>{scheduleText(automation.schedule)}</dd></div>
                <div><dt>下次执行</dt><dd>{formatTime(automation.next_run_at)}</dd></div>
                <div><dt>上次执行</dt><dd>{formatTime(automation.last_run_at)}</dd></div>
              </dl>
              <details className="schedule-description">
                <summary>任务内容与计划详情</summary>
                <p>{automation.prompt}</p>
                <dl className="schedule-overview">
                  <div><dt>类型</dt><dd>{automation.schedule.kind === 'once' ? '单次' : automation.schedule.kind === 'interval' ? '固定间隔' : 'Cron'}</dd></div>
                  <div><dt>时区</dt><dd>{automation.schedule.timezone}</dd></div>
                  <div><dt>调度值</dt><dd className="mono">{automation.schedule.cron_expr ?? automation.schedule.interval_seconds ?? automation.schedule.run_at ?? '—'}</dd></div>
                  <div><dt>最近执行</dt><dd className="mono">{automation.last_run_id?.slice(0, 8) ?? '—'}</dd></div>
                </dl>
              </details>

              <footer className="automation-card__footer">
                <span className="automation-card__updated">更新于 {formatTime(automation.updated_at)}</span>
                {(automation.status === 'active' || automation.status === 'paused') && (
                  <div className="automation-row__actions">
                    <button
                      className="btn btn-sm"
                      disabled={controlMutation.isPending}
                      onClick={() => controlMutation.mutate({ id: automation.id, op: automation.status === 'active' ? 'pause' : 'resume' })}
                    >
                      {automation.status === 'active' ? '暂停' : '恢复'}
                    </button>
                    <button className="btn btn-sm btn-danger" disabled={controlMutation.isPending} onClick={() => setCancelTarget(automation.id)}>
                      取消计划
                    </button>
                  </div>
                )}
              </footer>
            </article>
          ))}
        </div>
      )}
      <ConfirmDialog
        open={cancelTarget !== null}
        title="取消这个自动化？"
        message="取消后该定时任务将不再触发，且无法恢复。"
        confirmLabel="取消自动化"
        cancelLabel="保留计划"
        busy={controlMutation.isPending}
        onConfirm={() => {
          if (cancelTarget) {
            controlMutation.mutate({ id: cancelTarget, op: 'cancel' })
          }
          setCancelTarget(null)
        }}
        onCancel={() => setCancelTarget(null)}
      />
    </PageShell>
  )
}

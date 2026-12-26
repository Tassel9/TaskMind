/** 执行历史：Run 是一次执行，不重复 Conversation 历史。 */

import { useQuery } from '@tanstack/react-query'
import { useMemo, useState } from 'react'
import { ChevronRight } from 'lucide-react'

import { listRuns } from '../api/runs'
import type { RunStatus } from '../api/types'
import { humanizeRunError } from '../agent/turnPresentation'
import { EmptyState, ErrorState, LoadingState } from '../components/PageStates'
import { PageShell } from '../components/PageShell'
import RunBadge from '../components/RunBadge'
import { useEventsStore } from '../stores/events'
import { recoveryLinks } from './recovery'

type RunFilter = 'all' | 'running' | 'attention'

export default function RunsPage({
  openRun,
}: {
  openRun: (runId: string) => void
}): React.JSX.Element {
  const [filter, setFilter] = useState<RunFilter>('all')
  const runStatuses = useEventsStore((state) => state.runStatuses)
  const verifications = useEventsStore((state) => state.verifications)
  const query = useQuery({
    queryKey: ['runs'],
    queryFn: () => listRuns({ limit: 100 }),
    refetchInterval: 4000,
  })
  const runs = useMemo(() => {
    const effective = (query.data ?? []).map((run) => ({
      ...run,
      status: (['pending', 'running'].includes(run.status) ? runStatuses[run.id] ?? run.status : run.status) as RunStatus,
      verification: run.verification ?? verifications[run.id],
    }))
    const links = recoveryLinks(effective)
    return effective
      .map((run) => ({ ...run, successor: links.get(run.id) }))
      .filter((run) => filter === 'all'
        || (filter === 'running' && ['running', 'pending'].includes(run.status))
        || (filter === 'attention' && (
          (!run.successor && ['failed', 'interrupted'].includes(run.status))
          || (run.verification && run.verification.reporting !== 'plan' &&
            (run.verification.status !== 'satisfied' || run.verification.extra_artifact_ids?.length))
        )))
      .sort((a, b) => {
        const activeA = !a.successor && ['running', 'pending', 'interrupted'].includes(a.status) ? 1 : 0
        const activeB = !b.successor && ['running', 'pending', 'interrupted'].includes(b.status) ? 1 : 0
        return activeB - activeA || b.created_at.localeCompare(a.created_at)
      })
  }, [filter, query.data, runStatuses, verifications])

  return (
    <PageShell
      title="执行历史"
      subtitle="最近 100 次执行，进行中和中断的任务排在前面。"
      maxWidth={1080}
      actions={
        <div className="segmented-control" role="group" aria-label="按执行状态筛选">
          {(['all', 'running', 'attention'] as const).map((item) => (
            <button
              key={item}
              aria-pressed={filter === item}
              className={filter === item ? 'active' : ''}
              onClick={() => setFilter(item)}
            >
              {item === 'all' ? '全部' : item === 'running' ? '运行中' : '需要关注'}
            </button>
          ))}
        </div>
      }
    >
      {query.isPending ? <LoadingState label="正在加载执行历史…" />
        : query.isError ? <ErrorState message={String(query.error)} onRetry={() => void query.refetch()} />
          : runs.length === 0 ? (
            <EmptyState
              title={filter === 'running' ? '暂无运行中的任务' : filter === 'attention' ? '暂无需要关注的任务' : '暂无执行记录'}
              hint={filter === 'all' ? '在工作区发送第一条任务后，这里会保留执行记录。' : undefined}
              icon="runs"
            />
          ) : (
            <div className="run-history">
              {runs.map((run) => {
                const failed = ['failed', 'interrupted'].includes(run.status)
                const reason = failed ? humanizeRunError(run.stop_reason ?? run.status, run.error) : null
                return (
                  <article key={run.id} className="history-entry">
                    <button type="button" onClick={() => openRun(run.id)}>
                      <span className="history-entry__copy">
                        <strong>{run.user_message || '未命名执行'}</strong>
                        <span>
                          {run.mode === 'plan' ? '规划' : '普通'} · {run.source === 'automation' ? '自动化触发' : '会话触发'}
                          {' · '}<time dateTime={run.created_at} title={new Date(run.created_at).toLocaleString('zh-CN')}>{relativeTime(run.created_at)}</time>
                          {' · '}<code>{run.id.slice(0, 8)}</code>
                        </span>
                        {run.successor ? <span>已由执行 {run.successor.slice(0, 8)} 续接</span> : reason && <span>{reason.message}</span>}
                        {run.verification?.extra_artifact_ids?.length ? <span>另有 {run.verification.extra_artifact_ids.length} 个已发布的副本或链接</span> : null}
                      </span>
                      <RunBadge status={run.status} verification={run.verification} />
                      <ChevronRight size={17} aria-hidden="true" />
                    </button>
                  </article>
                )
              })}
            </div>
          )}
    </PageShell>
  )
}

function relativeTime(iso: string): string {
  const time = new Date(iso).getTime()
  if (Number.isNaN(time)) return iso
  const minutes = Math.max(0, Math.floor((Date.now() - time) / 60_000))
  if (minutes < 1) return '刚刚'
  if (minutes < 60) return `${minutes} 分钟前`
  if (minutes < 1440) return `${Math.floor(minutes / 60)} 小时前`
  return `${Math.floor(minutes / 1440)} 天前`
}

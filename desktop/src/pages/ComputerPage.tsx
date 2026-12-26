/** Live Computer Workspace：Session、Target、Preview、动作与权限。 */

import { useQuery } from '@tanstack/react-query'

import { SERVER_URL } from '../api/config'
import {
  getComputerStatus,
  getLatestComputerObservation,
} from '../api/computer'
import { getRun } from '../api/runs'
import {
  buildComputerContext,
  type ComputerContextVM,
} from '../agent/turnPresentation'
import ComputerObservationPanel from '../components/ComputerObservationPanel'
import ComputerStatusView from '../components/ComputerStatusView'
import { PageShell } from '../components/PageShell'
import { ErrorState, LoadingState } from '../components/PageStates'
import { Icon } from '../components/Icon'
import { useEventsStore } from '../stores/events'

export function ComputerSessionOverview({
  active,
  available,
  context,
  runLabel,
  acquiredAt,
}: {
  active: boolean
  available: boolean
  context: ComputerContextVM
  runLabel: string | null
  acquiredAt: string | null
}): React.JSX.Element {
  if (!active) {
    return (
      <section className="computer-ready">
        <Icon name="computer" size={20} />
        <div>
          <h2>{available ? '电脑操作已就绪' : '电脑操作不可用'}</h2>
          <p>
            {available
              ? 'TaskMind 当前没有控制任何应用。'
              : '电脑操作运行时当前不可用。'}
          </p>
        </div>
      </section>
    )
  }

  return (
    <section className="computer-session">
      <div className="section-heading">
        <div><h2>当前控制会话</h2><p>查看正在操作的应用与窗口</p></div>
        <span className="computer-session__live">实时</span>
      </div>
      <dl className="computer-session__grid">
        <div><dt>目标应用</dt><dd>{context.target ?? '等待确定目标'}</dd></div>
        <div><dt>窗口</dt><dd>{context.window ?? '—'}</dd></div>
        <div className="computer-session__wide">
          <dt>任务</dt><dd>{runLabel ?? '正在执行电脑操作'}</dd>
        </div>
        <div><dt>会话</dt><dd>活动中{acquiredAt ? ` · ${new Date(acquiredAt).toLocaleTimeString('zh-CN')} 开始` : ''}</dd></div>
        <div><dt>模式</dt><dd>{context.executionMode ?? '定向操作'}</dd></div>
        <div><dt>最近动作</dt><dd>{context.lastAction ?? '正在准备'}</dd></div>
        <div><dt>验证</dt><dd>{context.verification ?? '暂无待验证动作'}</dd></div>
      </dl>
    </section>
  )
}

export default function ComputerPage(): React.JSX.Element {
  const eventsByRun = useEventsStore((state) => state.eventsByRun)
  const statusQuery = useQuery({
    queryKey: ['computer-status'],
    queryFn: getComputerStatus,
    refetchInterval: 2500,
    retry: false,
  })
  const active = Boolean(statusQuery.data?.lease?.busy)
  const activeRunId = active ? statusQuery.data?.lease?.owner_run_id || null : null
  const observationQuery = useQuery({
    queryKey: ['computer-observation', activeRunId],
    queryFn: () => getLatestComputerObservation(activeRunId ?? undefined),
    enabled: Boolean(statusQuery.data) && (!active || Boolean(activeRunId)),
    refetchInterval: 2500,
    retry: false,
  })
  const runQuery = useQuery({
    queryKey: ['run', activeRunId],
    queryFn: () => getRun(activeRunId!),
    enabled: Boolean(activeRunId),
    refetchInterval: 3000,
  })
  const latest = active && (!activeRunId || observationQuery.data?.run_id !== activeRunId) ? undefined : observationQuery.data
  const context = buildComputerContext(
    activeRunId ? (eventsByRun[activeRunId] ?? []) : [],
    activeRunId ? latest?.observation ?? null : null,
  )
  const acquiredAt = statusQuery.data?.lease?.acquired_at

  return (
    <PageShell
      title="电脑控制"
      subtitle="查看当前占用状态、目标窗口和电脑操作记录。"
      actions={statusQuery.data &&
        <span className={`page-live-status ${active ? 'active' : ''}`}>
          <span />{active ? '控制中' : statusQuery.data?.available ? '已就绪' : '不可用'}
        </span>
      }
    >
      {statusQuery.isPending ? <LoadingState label="正在检查电脑状态…" />
        : statusQuery.isError ? <ErrorState message={statusQuery.error.message} onRetry={() => void statusQuery.refetch()} />
        : (
          <>
            <ComputerSessionOverview
              active={active}
              available={Boolean(statusQuery.data?.available)}
              context={context}
              runLabel={runQuery.data?.user_message || activeRunId?.slice(0, 8) || null}
              acquiredAt={acquiredAt ?? null}
            />

            <div className="computer-workspace-grid">
              {observationQuery.isError ? (
                <ErrorState message="无法加载电脑快照" onRetry={() => void observationQuery.refetch()} />
              ) : observationQuery.isLoading ? (
                <LoadingState label="正在加载电脑快照…" />
              ) : (
                <ComputerObservationPanel
                  title={active ? '目标预览' : '上次操作快照'}
                  observation={latest?.observation ?? null}
                  runId={latest?.run_id ?? null}
                  eventTime={latest?.event_time ?? null}
                  serverUrl={SERVER_URL}
                />
              )}
              <aside className="computer-actions">
                <div className="section-heading"><div><h3>最近动作</h3><p>本次执行中的电脑操作</p></div></div>
                {context.recentActions.length === 0 ? (
                  <p className="empty-inline">暂无电脑操作。</p>
                ) : (
                  <ol>
                    {context.recentActions.map((action) => (
                      <li key={action.id} className={`computer-action computer-action--${action.state}`}>
                        <span>{action.state === 'done' ? '✓' : action.state === 'failed' ? '×' : '·'}</span>
                        <div><strong>{action.label}</strong>{action.verification ? <small>{action.verification}</small> : null}</div>
                      </li>
                    ))}
                  </ol>
                )}
              </aside>
            </div>

            <section className="computer-permissions">
              <div className="section-heading"><div><h3>运行时与权限</h3><p>Windows 运行时环境</p></div></div>
              <ComputerStatusView
                status={statusQuery.data ?? null}
                loading={statusQuery.isLoading}
              />
            </section>
          </>
        )}
    </PageShell>
  )
}

import { CollaborationProgress } from '../components/Collaboration'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { ArrowLeft } from 'lucide-react'

import { listArtifacts } from '../api/artifacts'
import { modelKey, readModel } from '../api/chatModel'
import { SERVER_URL } from '../api/config'
import { getLatestComputerObservation } from '../api/computer'
import { cancelRun, getRun, getRunTrace, listRuns, recoverRun } from '../api/runs'
import { buildTurnView, formatDuration, formatTokens, humanizeRunError } from '../agent/turnPresentation'
import ComputerObservationPanel from '../components/ComputerObservationPanel'
import ContextInspector from '../components/ContextInspector'
import DeliveryEvidence from '../components/DeliveryEvidence'
import { ConfirmDialog } from '../components/ConfirmDialog'
import ExecutionTrace from '../components/ExecutionTrace'
import { Icon } from '../components/Icon'
import { ErrorState, LoadingState } from '../components/PageStates'
import { PageShell } from '../components/PageShell'
import { ActivityItems } from '../components/RunActivity'
import RunBadge from '../components/RunBadge'
import UsageInspector from '../components/UsageInspector'
import { toast } from '../stores/toasts'
import type { VerificationReport } from '../api/types'
import { recoveryLinks } from './recovery'

export default function RunDetailPage({
  runId,
  onBack,
  onOpenConversation,
  onOpenRun,
}: {
  runId: string
  onBack: () => void
  onOpenConversation: (conversationId: string) => void
  onOpenRun?: (runId: string) => void
}): React.JSX.Element {
  const queryClient = useQueryClient()
  const [confirmCancel, setConfirmCancel] = useState(false)
  const runQuery = useQuery({ queryKey: ['run', runId], queryFn: () => getRun(runId), refetchInterval: 3000 })
  const traceQuery = useQuery({ queryKey: ['run-trace', runId], queryFn: () => getRunTrace(runId), refetchInterval: 3000 })
  const run = runQuery.data
  const active = run?.status === 'pending' || run?.status === 'running'
  const computerQuery = useQuery({
    queryKey: ['computer-observation', runId],
    queryFn: () => getLatestComputerObservation(runId),
    refetchInterval: active ? 3000 : false,
    retry: false,
  })
  const artifactsQuery = useQuery({
    queryKey: ['artifacts', 'run', runId],
    queryFn: () => listArtifacts({ runId, limit: 100 }),
    refetchInterval: active ? 3000 : false,
  })
  // 最后一个轮询间隔内生成的文件和快照，随执行结束再同步一次。
  const activeId = useRef<string | null>(null)
  useEffect(() => {
    if (activeId.current === runId && !active) {
      void queryClient.invalidateQueries({ queryKey: ['artifacts', 'run', runId] })
      void queryClient.invalidateQueries({ queryKey: ['computer-observation', runId] })
    }
    activeId.current = active ? runId : null
  }, [active, queryClient, runId])
  const history = useQuery({
    queryKey: ['runs'],
    queryFn: () => listRuns({ limit: 100 }),
    enabled: run?.status === 'interrupted',
    refetchInterval: 4000,
  })
  const events = traceQuery.data?.events ?? []
  const turn = buildTurnView(events)
  const error = run && ['failed', 'interrupted'].includes(run.status)
    ? humanizeRunError(run.stop_reason ?? run.status, run.error)
    : null

  const report = run?.verification ?? turn.verification
  const refresh = (): void => {
    void queryClient.invalidateQueries({ queryKey: ['runs'] })
    void queryClient.invalidateQueries({ queryKey: ['run', runId] })
    void queryClient.invalidateQueries({ queryKey: ['artifacts', 'run', runId] })
    if (run?.conversation_id) {
      void queryClient.invalidateQueries({ queryKey: ['chat-latest', run.conversation_id] })
      void queryClient.invalidateQueries({ queryKey: ['conversation', run.conversation_id] })
    }
  }
  const cancel = useMutation({
    mutationFn: cancelRun,
    onSuccess: () => toast.info('已取消运行'),
    onError: (cause) => toast.error(cause.message),
    onSettled: () => { setConfirmCancel(false); refresh() },
  })
  const recover = useMutation({
    mutationFn: (runId: string) => recoverRun(runId,
      window.taskmind && run?.conversation_id ? readModel(modelKey(run.conversation_id, '')) : undefined),
    onSuccess: ({ run: next }) => {
      queryClient.setQueryData(['run', next.id], next)
      toast.success(`已从断点继续 · 新执行 ${next.id.slice(0, 8)}`)
    },
    onError: (cause) => toast.error(cause.message),
    onSettled: refresh,
  })
  // 执行历史优先于本次恢复的返回值，以便续接失败后重试。
  const knownLinks = recoveryLinks(history.data ?? [])
  const freshRun = recover.variables === runId ? recover.data?.run : undefined
  const successor = knownLinks.get(runId) ?? (
    freshRun && !['failed', 'cancelled'].includes(freshRun.status) &&
    !history.data?.some((row) => row.id === freshRun.id) ? freshRun.id : undefined
  )
  const previous = run?.recovered_from_run_id
  const conversationId = run?.conversation_id

  return (
    <PageShell
      title="执行详情"
      subtitle={`执行编号 · ${runId.slice(0, 8)}`}
      actions={
        <div className="page-actions">
          <button className="btn btn-sm" onClick={onBack}><ArrowLeft aria-hidden="true" size={15} /> 执行历史</button>
          {conversationId && (
            <button type="button" className="btn btn-sm" onClick={() => onOpenConversation(conversationId)}>
              <Icon name="chat" size={15} /> 回到会话
            </button>
          )}
          {run?.status === 'running' && (
            <button className="btn btn-danger btn-sm" disabled={cancel.isPending} onClick={() => setConfirmCancel(true)}>取消运行</button>
          )}
        </div>
      }
    >
      {runQuery.isPending ? <LoadingState label="正在加载执行详情…" />
        : runQuery.isError ? <ErrorState message={runQuery.error.message} onRetry={() => void runQuery.refetch()} />
          : run ? (
            <div className="run-detail">
              {conversationId && window.taskmind && (
                <CollaborationProgress key={runId} id={conversationId} runId={runId} running={run.status === 'running'} />
              )}
              <section className="run-summary">
                <div className="section-heading">
                  <h2>{run.user_message || '未命名执行'}</h2>
                  <RunBadge status={run.status} verification={report} />
                </div>
                {previous && onOpenRun && (
                  <button className="btn btn-sm" onClick={() => onOpenRun(previous)}>
                    查看上次中断 · {previous.slice(0, 8)}
                  </button>
                )}
                {successor ? (
                  <button className="btn btn-sm" disabled={!onOpenRun} onClick={() => onOpenRun?.(successor)}>
                    查看续接记录 · {successor.slice(0, 8)}
                  </button>
                ) : error && (
                  <div className="run-error">
                    <div><strong>{error.title}</strong><p>{error.message}</p></div>
                    {run.status === 'interrupted' && (
                      <button className="btn btn-primary" disabled={recover.isPending} onClick={() => recover.mutate(runId)}>
                        {recover.isPending ? '正在恢复…' : '从断点继续'}
                      </button>
                    )}
                  </div>
                )}
                <RunArtifactsSection artifacts={artifactsQuery.data ?? []} report={report} />
                {artifactsQuery.isError && (
                  <ErrorState message="无法加载交付物" onRetry={() => void artifactsQuery.refetch()} />
                )}
              </section>

              {traceQuery.isPending ? <LoadingState label="正在加载执行记录…" />
                : traceQuery.isError ? <ErrorState message="无法加载执行记录" onRetry={() => void traceQuery.refetch()} />
                  : (
                    <>
                      <section className="run-detail-section">
                        <h2>执行过程</h2>
                        <dl className="stat-strip">
                          <div><dt>模式</dt><dd>{run.mode === 'plan' ? '规划' : '普通'}</dd></div>
                          <div><dt>模型步骤</dt><dd>{turn.steps || traceQuery.data.run.steps || 0}</dd></div>
                          <div><dt>工具调用</dt><dd>{turn.toolCount}</dd></div>
                          <div><dt>本轮 Token</dt><dd>{formatTokens(turn.usage?.totalTokens ?? traceQuery.data.run.total_tokens ?? 0)}</dd></div>
                          <div><dt>耗时</dt><dd>{formatDuration(turn.durationMs) || '—'}</dd></div>
                        </dl>
                        <ActivityItems events={events} />
                      </section>
                      <details className="run-detail-section">
                        <summary>用量</summary>
                        <UsageInspector summary={traceQuery.data.usage} />
                      </details>
                      <details className="run-detail-section">
                        <summary>上下文</summary>
                        <ContextInspector events={events} />
                      </details>
                      <details className="run-detail-section">
                        <summary>完整事件与技术信息</summary>
                        <dl className="technical-grid">
                          <div><dt>执行编号</dt><dd>{run.id}</dd></div>
                          <div><dt>会话编号</dt><dd>{conversationId ?? '—'}</dd></div>
                          <div><dt>模型提供商</dt><dd>{traceQuery.data.run.provider ?? '—'}</dd></div>
                          <div><dt>模型</dt><dd>{traceQuery.data.run.model ?? '—'}</dd></div>
                          <div><dt>停止原因</dt><dd>{run.stop_reason ?? '—'}</dd></div>
                          <div><dt>原始错误</dt><dd>{run.error ?? '—'}</dd></div>
                        </dl>
                        <ExecutionTrace events={events} />
                      </details>
                    </>
                  )}
              {computerQuery.data?.run_id === runId && computerQuery.data.observation && (
                <ComputerObservationPanel
                  observation={computerQuery.data.observation}
                  runId={computerQuery.data.run_id}
                  eventTime={computerQuery.data.event_time}
                  serverUrl={SERVER_URL}
                  title="电脑操作"
                />
              )}
            </div>
          ) : null}
      <ConfirmDialog
        open={confirmCancel}
        title="取消这次运行？"
        message="取消后，本次运行将停止。已经执行的操作会保留。"
        confirmLabel="取消运行"
        cancelLabel="保留运行"
        busy={cancel.isPending}
        onConfirm={() => cancel.mutate(runId)}
        onCancel={() => setConfirmCancel(false)}
      />
    </PageShell>
  )
}

export function RunArtifactsSection({
  artifacts,
  report,
}: {
  artifacts: Awaited<ReturnType<typeof listArtifacts>>
  report?: VerificationReport | null
}): React.JSX.Element | null {
  if (!artifacts.length && (!report || report.reporting === 'plan')) return null
  return (
    <section className="run-deliveries" aria-label="交付物">
      <DeliveryEvidence report={report} artifacts={artifacts} />
    </section>
  )
}

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useCallback, useEffect } from 'react'

import {
  approveApproval,
  denyApproval,
  listApprovals,
} from '../api/approvals'
import type { ApprovalRequest, ApprovalScope, ApprovalStatus } from '../api/types'
import { computerActionLabel, computerActionSummary, isDesktopApproval } from '../approval/computerApproval'
import { PageShell } from '../components/PageShell'
import ApprovalCard, { ExecutionDetails, sandboxApprovalLabel } from '../components/ApprovalCard'
import { Icon } from '../components/Icon'
import { EmptyState, ErrorState, LoadingState } from '../components/PageStates'
import { Badge } from '../components/ui'
import { rpcClient } from '../rpc'
import { toast } from '../stores/toasts'

function formatTime(iso: string | null): string {
  if (!iso) return '-'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString('zh-CN')
}

function formatArguments(argumentsValue: Record<string, unknown>): string {
  try {
    return JSON.stringify(argumentsValue, null, 2)
  } catch {
    return String(argumentsValue)
  }
}

const STATUS_TONE: Record<ApprovalStatus, 'warning' | 'success' | 'danger'> = {
  pending: 'warning',
  approved: 'success',
  denied: 'danger',
}

const STATUS_LABEL: Record<ApprovalStatus, string> = {
  pending: '待处理',
  approved: '已批准',
  denied: '已拒绝',
}

export function ApprovalItem({
  approval,
  busy,
  onApprove,
  onDeny,
}: {
  approval: ApprovalRequest
  busy: boolean
  onApprove: (id: string, scope?: ApprovalScope) => void
  onDeny: (id: string) => void
}): React.JSX.Element {
  const desktop = isDesktopApproval(approval)
  const title = desktop ? computerActionLabel(approval) : sandboxApprovalLabel(approval)
  const summary = desktop ? computerActionSummary(approval) : null
  const pending = approval.status === 'pending'

  if (pending && !desktop) {
    return <ApprovalCard approval={approval} busy={busy} onApprove={onApprove} onDeny={onDeny} />
  }

  return (
    <article className="decision-entry">
      <Icon name={desktop ? 'computer' : 'approvals'} size={18} />
      <div>
        <div className="decision-entry__title">
          <strong>{title}</strong>
          <Badge tone={STATUS_TONE[approval.status]}>{STATUS_LABEL[approval.status]}</Badge>
        </div>
        {pending ? <p>请在独立浮窗核对目标并决定是否允许本次电脑操作。</p> : null}
        <details>
          <summary>查看详情</summary>
          {approval.reason && approval.tool_name !== 'http_request' && <p>{approval.reason}</p>}
          {summary && pending && <pre>{summary}</pre>}
          <p>工具 · {approval.tool_name}{approval.run_id && `　执行 · ${approval.run_id.slice(0, 8)}`}</p>
          <ExecutionDetails approval={approval} />
          {!approval.execution_info && !pending && approval.tool_name !== 'http_request' &&
            <pre>{formatArguments(approval.arguments)}</pre>}
        </details>
      </div>
      <time>{formatTime(approval.resolved_at ?? approval.created_at)}</time>
    </article>
  )
}

/** Approvals 页面：Pending 与 History 分段。 */
export default function ApprovalsPage(): React.JSX.Element {
  const queryClient = useQueryClient()

  const pendingQuery = useQuery({
    queryKey: ['approvals', 'pending'],
    queryFn: () => listApprovals('pending'),
    refetchInterval: 2000,
  })
  const historyQuery = useQuery({
    queryKey: ['approvals', 'history'],
    queryFn: () => listApprovals(undefined, 50),
    refetchInterval: 5000,
  })
  const pending = pendingQuery.data ?? []
  const history = (historyQuery.data ?? [])
    .filter((approval) => approval.status !== 'pending')
    .slice(0, 20)

  const refresh = useCallback(() => {
    for (const key of ['approvals', 'sidebar-approvals', 'chat-approvals', 'runs']) {
      void queryClient.invalidateQueries({ queryKey: [key] })
    }
  }, [queryClient])

  useEffect(() => {
    const offRequired = rpcClient.on('approval.required', refresh)
    const offResolved = rpcClient.on('approval.resolved', refresh)
    return () => {
      offRequired()
      offResolved()
    }
  }, [refresh])

  const resolveMutation = useMutation({
    mutationFn: (action: { id: string; decision: 'approve' | 'deny'; scope?: ApprovalScope }) =>
      action.decision === 'approve'
        ? approveApproval(action.id, action.scope)
        : denyApproval(action.id),
    onSuccess: (approval, action) => {
      toast.success(
        action.decision === 'approve'
          ? `已批准${sandboxApprovalLabel(approval)}`
          : `已拒绝${sandboxApprovalLabel(approval)}`,
      )
      refresh()
    },
    onError: (err: unknown) => {
      toast.error(err instanceof Error ? err.message : String(err))
    },
  })

  return (
    <PageShell
      title="审批"
      subtitle="核对工具、目标文件和权限范围。电脑操作在独立浮窗中确认。"
    >
      <section className="approvals-section">
        <h2 className="approvals-section__title">
          待处理 {pending.length > 0 ? `(${pending.length})` : ''}
        </h2>
        {pendingQuery.isPending ? (
          <LoadingState label="正在加载审批…" />
        ) : pendingQuery.isError ? (
          <ErrorState
            message={String(pendingQuery.error)}
            onRetry={() =>
              void queryClient.invalidateQueries({
                queryKey: ['approvals'],
              })
            }
          />
        ) : pending.length === 0 ? (
          <EmptyState
            title="暂无待处理审批"
            hint="需要确认的操作会出现在这里。"
            icon="approvals"
          />
        ) : (
          <div className="approvals-list">
            {pending.map((approval) => (
              <ApprovalItem
                key={approval.id}
                approval={approval}
                busy={resolveMutation.isPending}
                onApprove={(id, scope) =>
                  resolveMutation.mutate({ id, decision: 'approve', scope })
                }
                onDeny={(id) =>
                  resolveMutation.mutate({ id, decision: 'deny' })
                }
              />
            ))}
          </div>
        )}
      </section>

      <section className="approvals-section">
        <h2 className="approvals-section__title">最近记录</h2>
        {historyQuery.isPending ? <LoadingState /> : historyQuery.isError ? (
          <ErrorState message={historyQuery.error.message} onRetry={() => void historyQuery.refetch()} />
        ) : history.length === 0 ? (
          <div className="approval-history-empty">
            暂无最近审批记录。
          </div>
        ) : (
          <div className="approvals-list">
            {history.map((approval) => (
              <ApprovalItem
                key={approval.id}
                approval={approval}
                busy={false}
                onApprove={() => {}}
                onDeny={() => {}}
              />
            ))}
          </div>
        )}
      </section>
    </PageShell>
  )
}

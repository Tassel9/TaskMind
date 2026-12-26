import type { RunStatus, VerificationReport } from '../api/types'
import { deliveryLabel } from '../agent/turnPresentation'
import './ConversationTurn.css'

const ORDER: RunStatus[] = [
  'pending',
  'running',
  'completed',
  'failed',
  'cancelled',
  'interrupted',
]

export default function RunBadge({ status, verification }: {
  status: RunStatus
  verification?: VerificationReport | null
}): React.JSX.Element {
  if (status === 'completed' && verification) {
    const tone = verification.status === 'satisfied' ? 'completed'
      : verification.status === 'unsatisfied' ? 'failed' : 'interrupted'
    return <span className={`tm-run-badge badge badge-${tone}`}>{deliveryLabel(verification)}</span>
  }
  const labels: Record<RunStatus, string> = {
    pending: '准备中',
    running: '运行中',
    completed: '运行结束 · 未启用核验',
    failed: '失败',
    cancelled: '已取消',
    interrupted: '已中断',
  }
  return <span className={`tm-run-badge badge badge-${status}`}>{labels[status]}</span>
}

export { ORDER }

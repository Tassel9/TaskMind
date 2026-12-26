import type { VerificationReport, VerificationStatus } from '../api/types'
import { deliveryLabel } from '../agent/turnPresentation'
import { buildArtifactDownloadUrl } from '../api/artifacts'

const CHECK_LABEL: Record<VerificationStatus, string> = {
  satisfied: '已满足',
  unsatisfied: '未满足',
  unknown: '待核实',
}

export default function DeliveryEvidence({
  report,
}: {
  report?: VerificationReport | null
}): React.JSX.Element | null {
  if (!report || report.reporting === 'plan') return null
  const extras = report.extra_artifact_ids?.length ?? 0
  return (
    <details className="delivery-evidence" data-status={report.status} open={report.status !== 'satisfied' || extras > 0}>
      <summary>
        <strong>{deliveryLabel(report)}</strong> · <code>{report.path}</code>
      </summary>
      <ul>
        {report.checks.map((check, index) => (
          <li key={`${check.name}-${index}`} data-status={check.status}>
            <span>{CHECK_LABEL[check.status]}</span> {check.detail}
          </li>
        ))}
      </ul>
      {report.artifact_id && report.status === 'satisfied' ? (
        <a href={buildArtifactDownloadUrl(report.artifact_id)} download>
          下载核实的副本 · {report.artifact_id.slice(0, 8)}
        </a>
      ) : null}
      {extras > 0 ? <p>另有 {extras} 个已发布的副本或链接。</p> : null}
      {report.invalidated_task_ids?.length ? <p>文件变更后，先前的任务核验已失效。</p> : null}
      {report.sha256 ? <p>SHA-256 <code>{report.sha256}</code></p> : null}
    </details>
  )
}

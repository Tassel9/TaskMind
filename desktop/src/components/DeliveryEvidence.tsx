import type { VerificationReport, VerificationStatus } from '../api/types'
import { deliveryLabel } from '../agent/turnPresentation'
import { buildArtifactDownloadUrl } from '../api/artifacts'

const CHECK_LABEL: Record<VerificationStatus, string> = {
  satisfied: '已满足',
  unsatisfied: '未满足',
  unknown: '待核实',
}

const CHECK_NAME: Record<string, string> = {
  file: '输出文件',
  create: '新建条件',
  write: '写入回执',
  publication: '发布',
  version: '最终版本',
  input: '输入版本',
  csv_sum: '业务结果 · 整数合计',
  content: '指定文本',
  scope: '人工复核',
  workspace: '工作区',
  operation: '操作回执',
  evidence: '核验凭证',
  computer_type: '桌面输入',
}

export default function DeliveryEvidence({
  report,
}: {
  report?: VerificationReport | null
}): React.JSX.Element | null {
  if (!report || report.reporting === 'plan') return null
  const extras = report.extra_artifact_ids?.length ?? 0
  return (
    <details className="delivery-evidence" data-status={report.status}
      open={report.status !== 'satisfied' || extras > 0 || report.checks.some((check) => check.name === 'csv_sum')}>
      <summary>
        <strong>{deliveryLabel(report)}</strong> · <code>{report.path}</code>
      </summary>
      <ul>
        {report.checks.map((check, index) => (
          <li key={`${check.name}-${index}`} data-status={check.status}>
            <b>{CHECK_NAME[check.name] ?? '其他核验'}</b>
            <span>{CHECK_LABEL[check.status]}</span>
            <div>{check.detail}</div>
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
      {report.operation_ids?.length ? (
        <details>
          <summary>操作回执 · {report.operation_ids.length} 条</summary>
          {report.operation_ids.map((id) => <p key={id}><code>{id}</code></p>)}
        </details>
      ) : null}
      {report.sha256 ? <p>SHA-256 <code>{report.sha256}</code></p> : null}
    </details>
  )
}

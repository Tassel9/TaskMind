import type { VerificationReport, VerificationStatus } from '../api/types'
import { deliveryLabel } from '../agent/turnPresentation'
import type { Artifact } from '../api/artifacts'
import { ArtifactActions } from './ArtifactLayout'
import ResultCard from './ResultCard'
import { Icon } from './Icon'
import './ConversationTurn.css'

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

function VerificationCard({ report }: { report: VerificationReport }): React.JSX.Element {
  const extras = report.extra_artifact_ids?.length ?? 0
  const verified = report.status === 'satisfied'
  const expandChecks = !verified || extras > 0 || Boolean(report.invalidated_task_ids?.length)
    || report.checks.some((check) => check.name === 'scope')
  const desktopInput = report.checks.length === 1 && report.checks[0].name === 'computer_type'
  const statusIcon = verified ? 'check' : report.status === 'unknown' ? 'pause' : 'alert'
  return (
    <section className="tm-proof" data-status={report.status}>
      <details open={expandChecks}>
        <summary>
          <Icon name={desktopInput || !report.path ? 'computer' : 'file'} />
          <strong>{report.path || '电脑操作'}</strong>
          <span><Icon name={statusIcon} size={14} />{deliveryLabel(report)}</span>
          <Icon name="chevronDown" size={14} />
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
        {extras > 0 && <p>另有 {extras} 个已发布的副本或链接。</p>}
        {Boolean(report.invalidated_task_ids?.length) && <p>文件变更后，先前的任务核验已失效。</p>}
        {Boolean(report.operation_ids?.length || report.sha256) && (
          <details className="tm-proof-receipts">
            <summary>{report.operation_ids?.length ? `操作回执 · ${report.operation_ids.length} 条` : '文件摘要'}</summary>
            {report.operation_ids?.map((id) => <p key={id}><code>{id}</code></p>)}
            {report.sha256 && <p>SHA-256 <code>{report.sha256}</code></p>}
          </details>
        )}
      </details>
      {verified && report.artifact_id && (
        <div className="tm-proof-actions">
          <ArtifactActions id={report.artifact_id} name={report.path || '已核实副本'} verified />
        </div>
      )}
    </section>
  )
}

export default function DeliveryEvidence({
  report,
  artifacts = [],
}: {
  report?: VerificationReport | null
  artifacts?: Artifact[]
}): React.JSX.Element | null {
  const evidence = report?.reporting === 'plan' ? null : report
  // 对应副本由核验卡片独占，避免同一文件既给出待核实提示又出现普通下载入口。
  const other = artifacts.filter((artifact) => artifact.id !== evidence?.artifact_id)
  if (!evidence && !other.length) return null
  return (
    <>
      {evidence && <VerificationCard key={evidence.path} report={evidence} />}
      {other.length > 0 && (
        <section className="tm-registered" aria-label="已登记的文件与链接">
          <h3>{evidence ? '其他登记记录' : '已登记的文件与链接'}</h3>
          {other.map((artifact) => <ResultCard artifact={artifact} key={artifact.id} />)}
        </section>
      )}
    </>
  )
}

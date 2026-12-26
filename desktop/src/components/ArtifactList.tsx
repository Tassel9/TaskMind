/** 交付结果：按日期组织 Artifact，不呈现数据库表。 */

import type { Artifact } from '../api/artifacts'
import type { Run } from '../api/types'
import ResultCard from './ResultCard'

function dayLabel(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return '更早'
  const today = new Date()
  if (date.toDateString() === today.toDateString()) return '今天'
  return date.toLocaleDateString('zh-CN', { month: 'long', day: 'numeric', year: 'numeric' })
}

export default function ArtifactList({
  artifacts,
  compact = false,
  runs = [],
  onOpenRun,
}: {
  artifacts: Artifact[]
  compact?: boolean
  runs?: Run[]
  onOpenRun?: (id: string) => void
}): React.JSX.Element {
  if (artifacts.length === 0) return <div className="empty-inline">暂无交付结果。</div>
  if (compact) {
    return <div className="results-list">{artifacts.map((item) => <ResultCard key={item.id} artifact={item} />)}</div>
  }

  const byRun = new Map(runs.map((run) => [run.id, run]))
  const groups = new Map<string, Artifact[]>()
  for (const artifact of artifacts) {
    const label = dayLabel(artifact.created_at)
    groups.set(label, [...(groups.get(label) ?? []), artifact])
  }
  return (
    <div className="delivered-results">
      {[...groups.entries()].map(([label, items]) => (
        <section key={label} className="result-group">
          <h2>{label}</h2>
          <div className="results-list">
            {items.map((item) => {
              const run = item.run_id ? byRun.get(item.run_id) : undefined
              const report = run?.verification
              const verified = item.kind === 'file' && run?.status === 'completed' &&
                report?.status === 'satisfied' && report.reporting !== 'plan' &&
                report.artifact_id === item.id
              const runId = item.run_id
              return (
                <article className="delivery-entry" key={item.id}>
                  <ResultCard artifact={item} />
                  <div className="result-origin">
                    <strong>{verified ? '✓ 已核实副本' : '已登记'}</strong>
                    {runId && onOpenRun
                      ? <button type="button" onClick={() => onOpenRun(runId)}>查看执行 {runId.slice(0, 8)}</button>
                      : <span>{runId ? `执行 ${runId.slice(0, 8)}` : '执行记录不可用'}</span>}
                    {item.conversation_id && <span>会话 {item.conversation_id.slice(0, 8)}</span>}
                  </div>
                </article>
              )
            })}
          </div>
        </section>
      ))}
    </div>
  )
}

export function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

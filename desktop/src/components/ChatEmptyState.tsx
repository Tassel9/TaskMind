import type { ReactNode } from 'react'
import { FileSearch, Folder, Sheet } from 'lucide-react'

import mark from '../../design/taskmind-mark.svg'

const starters = [
  { icon: Sheet, label: '汇总表格', prompt: '请汇总 sales.csv 的 amount 列，按“合计=整数”格式在根目录新建 report.md，并发布该文件。' },
  { icon: FileSearch, label: '排查日志', prompt: '请在工作区的日志中查找订单接口超时记录，列出可能的原因和对应的日志行号。' },
  { icon: Folder, label: '整理文件', prompt: '请按用途整理工作区的文件清单，先给出分类建议，保留所有原文件。' },
]

export default function ChatEmptyState({
  onSelectPrompt, children, busy, home = true,
}: {
  onSelectPrompt: (prompt: string) => void
  children: ReactNode
  busy: boolean
  home?: boolean
}): React.JSX.Element {
  return (
    <section className="task-entry" aria-label={home ? '新建任务' : '继续对话'}>
      {home && <img width="48" height="48" src={mark} alt="" />}
      {home && <h1>要完成什么任务？</h1>}
      {children}
      {home && <div className="start-task__examples" role="group" aria-label="示例任务">
        {starters.map(({ label, icon: Symbol, prompt }) => (
          <button key={label} type="button" title={prompt} disabled={busy}
            onClick={() => onSelectPrompt(prompt)}>
            <Symbol size={16} aria-hidden="true" />{label}
          </button>
        ))}
      </div>}
    </section>
  )
}

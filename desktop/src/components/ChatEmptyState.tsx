import type { ReactNode } from 'react'
import mark from '../../design/taskmind-mark.svg'

export default function ChatEmptyState({ children, home = true }: {
  children: ReactNode
  home?: boolean
}): React.JSX.Element {
  return (
    <section className="task-entry" aria-label={home ? '新建任务' : '继续对话'}>
      {home && <img width="48" height="48" src={mark} alt="" />}
      {home && <h1>要完成什么任务？</h1>}
      {children}
    </section>
  )
}

import {
  Blocks, Brain, ChevronDown, Files, History, Monitor, PanelLeftClose,
  Plus, Settings2, ShieldCheck, Workflow, type LucideIcon,
} from 'lucide-react'
import type { ReactElement, ReactNode } from 'react'

import mark from '../../design/taskmind-mark.svg'
import type { PageKey } from '../App'

type NavigationItem = { key: PageKey; label: string; icon: LucideIcon }

const primary: NavigationItem[] = [
  { key: 'runs', label: '执行历史', icon: History },
  { key: 'approvals', label: '待审批', icon: ShieldCheck },
  { key: 'artifacts', label: '交付物', icon: Files },
]
const tools: NavigationItem[] = [
  { key: 'automations', label: '自动化', icon: Workflow },
  { key: 'memory', label: '长期记忆', icon: Brain },
  { key: 'computer', label: '电脑控制', icon: Monitor },
]

export interface SidebarProps {
  open: boolean
  current: PageKey
  onNavigate: (page: PageKey) => void
  onNew: () => void
  onToggle: () => void
  connected: boolean
  badges?: Partial<Record<'runs' | 'approvals', number>>
  dots?: Partial<Record<'artifacts' | 'computer', boolean>>
  children: ReactNode
}

export default function Sidebar({
  open, current, onNavigate, onNew, onToggle, connected, badges, dots, children,
}: SidebarProps): ReactElement {
  const showTool = tools.some(item => item.key === current)

  const item = ({ key, icon: Icon, label }: NavigationItem): ReactElement => {
    const count = key === 'runs' || key === 'approvals' ? badges?.[key] ?? 0 : 0
    const hint = key === 'artifacts' && dots?.artifacts ? '有交付记录'
      : key === 'computer' && dots?.computer ? '使用中' : ''
    return (
      <button
        type="button"
        className="workspace-link"
        key={key}
        onClick={() => onNavigate(key)}
        aria-current={key === current ? 'page' : undefined}
        title={hint ? `${label} · ${hint}` : label}
      >
        <Icon size={17} aria-hidden="true" />{label}
        {count > 0 && (
          <span className="workspace-count" aria-label={key === 'runs' ? `${count} 项运行中` : `${count} 项待审批`}>
            {count > 99 ? '99+' : count}
          </span>
        )}
        {hint && <span className="workspace-indicator" role="img" aria-label={hint} />}
      </button>
    )
  }

  return (
    <aside className="workspace-sidebar" id="workspace-sidebar" aria-label="工作区侧栏" hidden={!open}>
      <div className="workspace-brand">
        <button
          type="button" onClick={() => onNavigate('chat')}
          aria-current={current === 'chat' ? 'page' : undefined}
          title="返回工作区" aria-label="返回工作区"
        >
          <img src={mark} width={26} height={26} alt="" />TaskMind
          {import.meta.env.VITE_TASKMIND_LIVE === '1' && <small className="workspace-live">开发版</small>}
        </button>
        {current !== 'chat' && (
          <button className="workspace-icon" type="button" title="收起侧栏" aria-label="收起侧栏" onClick={onToggle}>
            <PanelLeftClose size={17} aria-hidden="true" />
          </button>
        )}
      </div>
      <button type="button" className="workspace-new" onClick={onNew}>
        <Plus size={17} aria-hidden="true" />新建任务
      </button>
      <nav aria-label="主导航" className="workspace-links">
        {primary.map(item)}
        <details className="workspace-tools" open={showTool}>
          <summary className="workspace-link">
            <Blocks size={17} aria-hidden="true" />更多工具
            {dots?.computer && <span className="workspace-indicator" role="img" aria-label="电脑使用中" />}
            <ChevronDown className="workspace-chevron" aria-hidden="true" size={15} />
          </summary>
          {tools.map(item)}
        </details>
      </nav>
      {children}
      <footer className="workspace-footer">
        {item({ key: 'settings', label: '设置', icon: Settings2 })}
        <span className="workspace-connection" role="status" title={connected ? '本地服务已连接' : '本地服务离线'}>
          <span className={connected ? 'workspace-indicator' : 'workspace-offline'} />
          {connected ? '已连接' : '已离线'}
        </span>
      </footer>
    </aside>
  )
}

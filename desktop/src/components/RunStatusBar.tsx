import { useRef, useState } from 'react'
import { ListTree, PanelLeft } from 'lucide-react'
import { WorkspacePicker } from './WorkspaceSession'

import { ConfirmDialog } from './ConfirmDialog'
import { Icon } from './Icon'
import './ConversationTurn.css'

interface RunStatusBarProps {
  title: string
  conversationSidebarOpen: boolean
  onToggleConversationSidebar: () => void
  home?: boolean
  runStatus?: string
  hasRun?: boolean
  activityOpen: boolean
  onToggleActivity: () => void
  onStop?: () => Promise<void> | void
}

function CancelRunMenu({ onStop }: { onStop: NonNullable<RunStatusBarProps['onStop']> }): React.JSX.Element {
  const menu = useRef<HTMLDetailsElement>(null)
  const [confirm, setConfirm] = useState(false)
  const [busy, setBusy] = useState(false)

  function closeMenu(): void {
    if (!menu.current) return
    menu.current.open = false
    menu.current.querySelector('summary')?.focus()
  }

  async function cancel(): Promise<void> {
    if (busy) return
    setBusy(true)
    try {
      await onStop()
    } finally {
      setBusy(false)
      setConfirm(false)
    }
  }

  return (
    <>
      <details
        className="tm-run-menu"
        ref={menu}
        onBlur={(e) => {
          if (!e.currentTarget.contains(e.relatedTarget)) e.currentTarget.open = false
        }}
        onKeyDown={(e) => {
          if (e.key === 'Escape' && e.currentTarget.open) {
            e.stopPropagation()
            closeMenu()
          }
        }}
      >
        <summary aria-label="更多运行操作"><Icon name="more" size={18} /></summary>
        <button
          type="button"
          data-cancel-run
          onClick={() => { closeMenu(); setConfirm(true) }}
        >
          <Icon name="close" />取消运行
        </button>
      </details>
      <ConfirmDialog
        open={confirm}
        title="取消本次运行？"
        message="取消会结束当前运行。想从断点继续时，请返回并使用输入框中的暂停按钮。"
        confirmLabel="确认取消运行"
        cancelLabel="返回"
        busy={busy}
        onConfirm={() => void cancel()}
        onCancel={() => setConfirm(false)}
      />
    </>
  )
}

export default function RunStatusBar({
  title, conversationSidebarOpen, onToggleConversationSidebar,
  home = false, runStatus, hasRun = Boolean(runStatus), activityOpen, onToggleActivity, onStop,
}: RunStatusBarProps): React.JSX.Element {
  return (
    <header className="tm-run-head">
      <button
        type="button"
        onClick={onToggleConversationSidebar}
        aria-expanded={conversationSidebarOpen}
        aria-label={conversationSidebarOpen ? '收起侧栏' : '展开侧栏'}
        title={conversationSidebarOpen ? '收起侧栏' : '展开侧栏'}
      >
        <PanelLeft size={18} aria-hidden />
      </button>
      <WorkspacePicker home={home} />
      <span className="tm-run-heading" title={home ? undefined : title}>{!home && title}</span>
      {!home && hasRun && (
        <button
          type="button"
          data-execution-toggle
          onClick={onToggleActivity}
          aria-expanded={activityOpen}
          aria-controls={activityOpen ? 'tm-execution-detail' : undefined}
        >
          <ListTree size={16} aria-hidden />
          执行详情
        </button>
      )}
      {(runStatus === 'running' || runStatus === 'pending') && onStop && (
        <CancelRunMenu onStop={onStop} />
      )}
    </header>
  )
}

import { Clock3, Pin, Search, X } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'

import { buildTurnView } from '../agent/turnPresentation'
import type { ApprovalRequest, Conversation, Run } from '../api/types'
import { useEventsStore } from '../stores/events'
import { ConfirmDialog } from './ConfirmDialog'
import { Icon } from './Icon'

const PINNED_KEY = 'taskmind.pinnedConversations'
const STATUS: Record<string, string> = {
  running: '工作中',
  pending: '等待中',
  waiting: '待审批',
  interrupted: '已中断',
  failed: '失败',
  cancelled: '已取消',
  completed: '已结束',
  satisfied: '已核实',
  unsatisfied: '未满足',
  unknown: '待核实',
}

function loadPinned(): string[] {
  try {
    const parsed: unknown = JSON.parse(localStorage.getItem(PINNED_KEY) || '[]')
    return Array.isArray(parsed) ? parsed.filter(x => typeof x === 'string') : []
  } catch {
    return []
  }
}

function useConversationActivity(runs?: Run[], approvals?: ApprovalRequest[]) {
  const eventsByRun = useEventsStore(state => state.eventsByRun)
  const statuses = useEventsStore(state => state.runStatuses)
  const reports = useEventsStore(state => state.verifications)

  return useMemo(() => {
    // 按运行创建时间选择最近一次执行。旧运行迟到的反思或工具回执不能覆盖新运行。
    const latest = new Map<string, { id: string; created: string; status: string }>()
    const persisted = new Set<string>()
    for (const run of runs ?? []) {
      const id = run.conversation_id
      persisted.add(run.id)
      if (!id || (latest.get(id)?.created ?? '') >= run.created_at) continue
      const active = run.status === 'running' || run.status === 'pending'
      const status = active ? statuses[run.id] ?? run.status : run.status
      const report = run.verification ?? reports[run.id]
      latest.set(id, {
        id: run.id,
        created: run.created_at,
        status: status === 'completed' && report && report.reporting !== 'plan' ? report.status : status,
      })
    }
    for (const [runId, events] of Object.entries(eventsByRun)) {
      const first = events[0]
      const id = first?.conversation_id
      if (!id || !statuses[runId] || persisted.has(runId) || (latest.get(id)?.created ?? '') >= first.event_time) continue
      const report = reports[runId]
      latest.set(id, {
        id: runId,
        created: first.event_time,
        status: statuses[runId] === 'completed' && report && report.reporting !== 'plan'
          ? report.status : statuses[runId],
      })
    }
    const pending = new Set(approvals?.map(a => a.run_id))
    const result = new Map<string, { status: string; action?: string | null }>()
    for (const [id, run] of latest) {
      if (run.status === 'running' || run.status === 'pending') {
        const turn = buildTurnView(eventsByRun[run.id] ?? [])
        result.set(id, {
          status: pending.has(run.id) || turn.status === 'waiting_approval' ? 'waiting' : run.status,
          action: turn.currentAction ?? turn.targetApp,
        })
      } else {
        result.set(id, { status: run.status })
      }
    }
    return result
  }, [runs, approvals, eventsByRun, statuses, reports])
}

interface ConversationListProps {
  conversations: Conversation[]
  selectedId: string | null
  onSelect: (id: string) => void
  onRename?: (id: string, title: string) => void | Promise<void>
  onDelete?: (id: string) => void | Promise<void>
  runs?: Run[]
  pendingApprovals?: ApprovalRequest[]
  loading?: boolean
  onRetry?: () => void
}

export default function ConversationList({
  conversations, selectedId, onSelect, onRename, onDelete, runs, pendingApprovals, loading, onRetry,
}: ConversationListProps): React.JSX.Element {
  const activity = useConversationActivity(runs, pendingApprovals)
  const [pinned, setPinned] = useState<string[]>(loadPinned)
  const [search, setSearch] = useState<string | null>(null)
  const [menu, setMenu] = useState<{ id: string; top: number; left: number } | null>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement | null>(null)
  const [editing, setEditing] = useState<string | null>(null)
  const [target, setTarget] = useState<Conversation | null>(null)
  const [deleting, setDeleting] = useState(false)

  useEffect(() => {
    if (!menu) return
    const outside = (event: Event): void => {
      const node = event.target as Node
      if (!menuRef.current?.contains(node) && !triggerRef.current?.contains(node)) setMenu(null)
    }
    const close = (): void => setMenu(null)
    const escape = (event: KeyboardEvent): void => {
      if (event.key === 'Escape') {
        event.preventDefault()
        close()
        triggerRef.current?.focus()
      }
    }
    document.addEventListener('pointerdown', outside)
    document.addEventListener('focusin', outside)
    document.addEventListener('keydown', escape)
    window.addEventListener('resize', close)
    return () => {
      document.removeEventListener('pointerdown', outside)
      document.removeEventListener('focusin', outside)
      document.removeEventListener('keydown', escape)
      window.removeEventListener('resize', close)
    }
  }, [menu])

  const savePins = (next: string[]): void => {
    setPinned(next)
    try {
      localStorage.setItem(PINNED_KEY, JSON.stringify(next))
    } catch {
      // 关闭持久化时仍允许本窗口内置顶。
    }
  }

  const confirmDelete = async (): Promise<void> => {
    if (!target || deleting || !onDelete) return
    setDeleting(true)
    try {
      await onDelete(target.id)
      if (pinned.includes(target.id)) savePins(pinned.filter(id => id !== target.id))
    } catch {
      // App 提示具体失败原因。失败时保留会话、置顶与草稿。
    } finally {
      setDeleting(false)
      setTarget(null)
    }
  }

  const query = search?.trim().toLowerCase() ?? ''
  const matches = conversations.filter(c => !query || c.title.toLowerCase().includes(query))
  const favorites = matches.filter(c => pinned.includes(c.id))
  const recent = matches.filter(c => !pinned.includes(c.id))

  const row = (conversation: Conversation): React.JSX.Element => {
    const { id } = conversation
    const title = conversation.title || '未命名会话'
    const state = activity.get(id)
    const status = state?.status
    const isPinned = pinned.includes(id)
    const isOpen = menu?.id === id
    return (
      <div className="workspace-row" key={id} data-selected={selectedId === id} data-open={isOpen}>
        {editing === id ? (
          <input
            className="workspace-rename"
            defaultValue={title}
            aria-label="编辑会话标题"
            autoFocus
            onFocus={event => event.currentTarget.select()}
            onBlur={event => {
              setEditing(null)
              const value = event.currentTarget.value.trim()
              if (value && value !== title) void onRename?.(id, value)
            }}
            onKeyDown={event => {
              if (event.nativeEvent.isComposing) return
              if (event.key === 'Escape') event.currentTarget.value = title
              if (event.key === 'Enter' || event.key === 'Escape') {
                event.preventDefault()
                event.currentTarget.blur()
              }
            }}
          />
        ) : (
          <>
            <button
              type="button" className="workspace-select" title={title}
              aria-current={selectedId === id ? 'true' : undefined}
              onClick={() => onSelect(id)}
            >
              <span className="workspace-name">{title}</span>
              {status && STATUS[status] && (
                <span className="workspace-state" data-status={status}>
                  {status === 'satisfied' ? <Icon name="check" size={14} aria-label="已核实" aria-hidden={false} /> : STATUS[status]}
                </span>
              )}
              {state?.action && <span className="workspace-action">{state.action}</span>}
            </button>
            <button
              type="button" className="workspace-icon workspace-more" aria-label="更多操作"
              title={`${title} · 更多操作`} aria-haspopup="menu" aria-expanded={isOpen}
              onClick={event => {
                triggerRef.current = event.currentTarget
                const rect = event.currentTarget.getBoundingClientRect()
                setMenu(isOpen ? null : {
                  id,
                  top: Math.max(8, Math.min(rect.bottom + 2, window.innerHeight - 130)),
                  left: Math.max(8, rect.right - 136),
                })
              }}
            >
              <Icon name="more" size={16} />
            </button>
            {isOpen && (
              <div className="workspace-menu" role="menu" ref={menuRef} style={{ top: menu.top, left: menu.left }}>
                <button type="button" role="menuitem" autoFocus onClick={() => {
                  setMenu(null)
                  savePins(isPinned ? pinned.filter(key => key !== id) : [id, ...pinned])
                }}>
                  <Icon name="pin" size={14} />{isPinned ? '取消置顶' : '置顶'}
                </button>
                {onRename && (
                  <button type="button" role="menuitem" onClick={() => { setEditing(id); setMenu(null) }}>
                    <Icon name="pencil" size={14} />重命名
                  </button>
                )}
                {onDelete && (
                  <button type="button" role="menuitem" onClick={() => { setTarget(conversation); setMenu(null) }}>
                    <Icon name="trash" size={14} />删除
                  </button>
                )}
              </div>
            )}
          </>
        )}
      </div>
    )
  }

  return (
    <section className="workspace-history" aria-label="会话列表">
      <div className="workspace-scroll" onScroll={() => setMenu(null)}>
        {search !== null ? (
          <div className="workspace-search">
            <Search size={15} aria-hidden="true" />
            <input
              type="search" aria-label="搜索已加载会话" placeholder="搜索已加载会话"
              value={search} autoFocus onChange={event => setSearch(event.currentTarget.value)}
              onKeyDown={event => {
                if (event.key === 'Escape' && !event.nativeEvent.isComposing) {
                  event.preventDefault()
                  setSearch(null)
                }
              }}
            />
            <button type="button" aria-label="关闭搜索" className="workspace-icon" onClick={() => setSearch(null)}>
              <X size={14} aria-hidden="true" />
            </button>
          </div>
        ) : (
          <button
            className="workspace-icon workspace-find" type="button"
            aria-label="搜索已加载会话" title="搜索已加载会话" onClick={() => setSearch('')}
          >
            <Search size={15} aria-hidden="true" />
          </button>
        )}
        {favorites.length > 0 && (
          <section aria-label="置顶">
            <h2><Pin size={14} aria-hidden="true" />置顶</h2>
            {favorites.map(row)}
          </section>
        )}
        <section aria-label="最近会话">
          <h2><Clock3 size={14} aria-hidden="true" />最近会话</h2>
          {recent.map(row)}
          {onRetry ? (
            <button className="workspace-retry" type="button" onClick={onRetry}>会话加载失败，重试</button>
          ) : recent.length === 0 && (
            <p>{loading ? '正在加载会话…' : query && !matches.length ? '未找到匹配会话' : '暂无最近会话'}</p>
          )}
        </section>
      </div>
      <ConfirmDialog
        open={target !== null}
        title="删除会话"
        message={
          <div className="workspace-confirm">
            <p>将永久删除会话「{target?.title || '未命名会话'}」并清理相关数据。</p>
            <p>包括消息与摘要、Run 记录、Task、Trace、Checkpoint、Evidence、自动化、审批、Artifact 文件与相关截图。</p>
            <strong>此操作不可恢复。</strong>
          </div>
        }
        confirmLabel={deleting ? '删除中…' : '删除'}
        cancelLabel="取消"
        tone="danger"
        busy={deleting}
        onConfirm={() => void confirmDelete()}
        onCancel={() => { if (!deleting) setTarget(null) }}
      />
    </section>
  )
}

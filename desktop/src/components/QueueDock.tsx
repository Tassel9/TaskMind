import { Check, ChevronDown, ChevronUp, ListOrdered, Pencil, Send, Trash2, X } from 'lucide-react'
import { useEffect, useId, useState } from 'react'
import { attachmentSummary } from '../api/attachments'
import type { InboxAction, InboxItem } from '../api/conversations'
import type { AgentMode } from '../api/types'
import './QueueDock.css'

interface Props {
  rows: InboxItem[]
  runId: string | null
  mode: AgentMode
  paused: boolean
  busy: boolean
  change: (action: InboxAction) => Promise<boolean>
  restore: (text: string) => void
}

/** 只展示宿主确认的排队项。已取走的消息不能再修改，保留未保存的文字。 */
export default function QueueDock({ rows, runId, mode, paused, busy, change, restore }: Props) {
  const [edit, setEdit] = useState<{ id: string; original: string; text: string }>()
  const [expanded, setExpanded] = useState(false)
  const listId = useId()
  useEffect(() => {
    if (!rows.length) setExpanded(false)
    if (busy || !edit || rows.some(row => row.id === edit.id)) return
    if (edit.text.trim() && edit.text !== edit.original) restore(edit.text)
    setEdit(undefined)
  }, [busy, edit, rows, restore])

  async function save() {
    if (!edit || !edit.text.trim() || busy) return
    if (edit.text === edit.original || await change({ action: 'edit', item_id: edit.id, content: edit.text.trim() })) {
      setEdit(undefined)
    }
  }

  if (!rows.length) return null
  const visible = rows.length === 1 || expanded || !!edit
  return (
    <aside className="queue-dock" aria-label="排队消息">
      {paused && <div role="status">队列已暂停。点击继续发送，或发送新消息恢复队列。</div>}
      {rows.length > 1 && (
        <button type="button" className="queue-dock__toggle" aria-expanded={visible} aria-controls={listId}
          disabled={!!edit} onClick={() => setExpanded(!expanded)}>
          <ListOrdered size={16} />{rows.length} 条排队消息
          {visible ? <ChevronDown size={15} /> : <ChevronUp size={15} />}
        </button>
      )}
      <ul id={listId} hidden={!visible}>
        {visible && rows.map(row => (
          <li key={row.id}>
            {rows.length === 1 && <ListOrdered aria-label="排队中" size={16} />}
            {edit?.id === row.id ? (
              <>
                <label>
                  {row.verified && <small>修改原文会清除原交付核验要求</small>}
                  <textarea rows={2} autoFocus aria-label="编辑排队消息" value={edit.text} readOnly={busy}
                    onChange={event => setEdit({ ...edit, text: event.target.value })}
                    onKeyDown={event => {
                      if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229 || busy) return
                      if (event.key === 'Escape') setEdit(undefined)
                      if (event.key === 'Enter' && !event.shiftKey) {
                        event.preventDefault()
                        void save()
                      }
                    }} />
                </label>
                <button type="button" aria-label="保存排队消息" title="保存" disabled={busy || !edit.text.trim()}
                  onClick={() => void save()}><Check size={16} /></button>
                <button type="button" aria-label="取消编辑" title="取消编辑" disabled={busy}
                  onClick={() => setEdit(undefined)}><X size={16} /></button>
              </>
            ) : (
              <>
                <span title={row.content}>{row.mode === 'plan' && '规划 · '}{row.verified && '交付核验 · '}{attachmentSummary(row.content)}</span>
                <button type="button" aria-label="编辑排队消息" title="编辑" disabled={busy || !!edit}
                  onClick={() => setEdit({ id: row.id, text: row.content, original: row.content })}><Pencil size={14} /></button>
                <button type="button" aria-label="删除排队消息" title="删除" disabled={busy}
                  onClick={() => void change({ action: 'remove', item_id: row.id })}><Trash2 size={14} /></button>
                <button type="button" aria-label="将排队消息插话发送"
                  title={row.verified ? '独立交付核验需要新一轮对话' : !runId ? '运行中可插话发送'
                    : row.mode !== mode ? '执行模式不同，保留在队列中' : '插话发送'}
                  disabled={busy || !runId || row.verified || row.mode !== mode}
                  onClick={() => runId && void change({ action: 'steer', item_id: row.id, run_id: runId })}>
                  <Send size={15} />
                </button>
              </>
            )}
          </li>
        ))}
      </ul>
    </aside>
  )
}

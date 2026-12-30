import { useEffect, useRef, useState } from 'react'

import type { AgentMode, DeliveryRequirement } from '../api/types'
import { ArrowUp, ChevronDown, ClipboardCheck, Pause, SlidersHorizontal } from 'lucide-react'

import { suggestDelivery, type DeliveryDraft } from '../agent/deliveryDraft'
import { profileEdit, type ProfileEdit } from '../agent/profileEdit'
import CommandPalette, { type ComposerCommand } from './CommandPalette'
import DeliveryDialog from './DeliveryDialog'
import SaveDetailsDialog from './SaveDetailsDialog'
import './Composer.css'

export type { ComposerCommand }

export interface ComposerProps {
  disabled: boolean
  home?: boolean
  sending?: boolean
  /** 当前 run 正在执行中：发送按钮转为暂停按钮。 */
  running?: boolean
  onStop?: () => void
  mode?: AgentMode
  onModeChange?: (mode: AgentMode) => void
  onSend: (content: string, delivery?: DeliveryRequirement, review?: DeliveryDraft) => Promise<void>
  retryDraft?: DeliveryDraft
  value?: string
  onValueChange?: (value: string) => void
  /** 轻量 Command palette 项（CtrlK）。 */
  commands?: ComposerCommand[]
}

export default function Composer({
  disabled,
  home = false,
  sending = false,
  running = false,
  onStop,
  mode = 'normal',
  onModeChange,
  onSend,
  retryDraft,
  value,
  onValueChange,
  commands,
}: ComposerProps): React.JSX.Element {
  const [internalValue, setInternalValue] = useState('')
  const [commandOpen, setCommandOpen] = useState(false)
  const [review, setReview] = useState<DeliveryDraft | null>(null)
  const [edit, setEdit] = useState<ProfileEdit | null>(null)
  const [notice, setNotice] = useState('')
  const retry = useRef<{ content: string; draft: DeliveryDraft } | null>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const draft = value ?? internalValue
  const submitting = useRef(false)
  const busy = disabled || sending
  const canSend = draft.trim() !== '' && !busy && !running
  const fileTask = /保存为|输出到|写入|(?:新建|生成|导出|发布|交付|核对|核验).{0,14}(?:工作区|文件|报告|表格|文档)|(?:新建|生成|保存|创建|发布|导出|交付|核对|核验|create|save|write|publish).{0,260}\.[a-z][a-z0-9]{0,11}\b/i.test(draft)
  const actions = canSend && mode === 'normal' ? [
    ...(commands ?? []),
    { id: 'check-delivery', label: '设置文件交付要求', onSelect: () => { openReview(true) } },
  ] : commands ?? []

  useEffect(() => {
    const onKey = (event: KeyboardEvent): void => {
      if (!review && !event.isComposing && !document.querySelector('dialog[open]') && event.ctrlKey && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        setCommandOpen((open) => !open)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [review])

  const setDraft = (next: string): void => {
    setNotice('')
    if (value === undefined) setInternalValue(next)
    onValueChange?.(next)
  }

  useEffect(() => {
    const textarea = textareaRef.current
    if (!textarea) return
    textarea.style.height = '0px'
    textarea.style.height = `${Math.min(textarea.scrollHeight, 160)}px`
  }, [draft])

  const openReview = (manual: boolean): boolean => {
    const content = draft.trim()
    const saved = retryDraft ? { content, draft: retryDraft } : retry.current
    const suggestion = saved?.content === content
      ? { prompt: true, draft: saved.draft }
      : suggestDelivery(content)
    if (!manual && !suggestion.prompt) return false
    setReview(suggestion.draft)
    return true
  }

  const submit = async (confirmed?: DeliveryDraft, delivery?: DeliveryRequirement, ordinary = false): Promise<void> => {
    const content = draft.trim()
    if (!canSend || submitting.current) return
    const local = !ordinary && profileEdit(content)
    if (local) {
      setReview(null)
      setEdit(local)
      return
    }
    if (mode === 'normal' && !confirmed && openReview(false)) return
    submitting.current = true
    retry.current = null
    setReview(null)
    setDraft('')
    try {
      await onSend(content, delivery, delivery ? confirmed : undefined)
    } catch {
      // 会话切换后组件已卸载，旧请求不能修改新会话草稿。
      if (!textareaRef.current || value !== undefined) return
      setDraft(content)
      // 断线时先让用户看见运行记录，只有再次点击发送才重新确认读取范围。
      if (confirmed && delivery) retry.current = { content, draft: confirmed }
    } finally {
      submitting.current = false
    }
  }

  return (
    <div className="composer-dock" data-home={home}>
      {notice && <div className="composer__notice" role="status">{notice}</div>}
      <div className={`composer ${busy ? 'composer--busy' : ''}`}>
        <textarea
          ref={textareaRef}
          className="composer__input"
          value={draft}
          onChange={(event) => {
            retry.current = null
            setDraft(event.target.value)
          }}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) {
              event.preventDefault()
              void submit()
            }
          }}
          placeholder={home ? '直接说说你想做什么…' : '继续对话…'}
          autoFocus
          rows={1}
          disabled={busy}
          aria-label="消息输入框"
        />
        <div className="composer__footer">
          <label className="composer__mode">
            <SlidersHorizontal size={15} aria-hidden="true" />
            <select aria-label="执行模式" value={mode} disabled={busy || running || !onModeChange}
              onChange={(event) => onModeChange?.(event.target.value as AgentMode)}>
              <option value="normal">普通</option>
              <option value="plan">规划</option>
            </select>
            <ChevronDown size={13} aria-hidden="true" />
          </label>
          {mode === 'plan' && <small>先调查并生成计划，等你确认后执行</small>}
          {mode === 'normal' && canSend && fileTask ? (
            <button
              type="button" className="composer__delivery"
              onClick={() => openReview(true)}
              title="填写消息后可设置文件、发布和内容要求"
            >
              <ClipboardCheck size={15} aria-hidden="true" />交付核验
            </button>
          ) : null}
          {running ? (
            <button
              type="button"
              className="composer__send composer__stop"
              onClick={() => onStop?.()}
              aria-label="暂停"
              title="暂停"
            >
              <Pause size={16} aria-hidden="true" />
            </button>
          ) : (
            <button
              type="button"
              className="composer__send"
              onClick={() => void submit()}
              disabled={!canSend}
              aria-label={sending ? '正在发送' : '发送'}
              title="发送"
            >
              {sending ? <span className="spinner spinner--light" /> : <ArrowUp size={19} aria-hidden="true" />}
            </button>
          )}
        </div>
      </div>
      {edit && <SaveDetailsDialog changes={edit} onCancel={() => setEdit(null)}
        onChat={() => { setEdit(null); void submit(undefined, undefined, true) }}
        onSaved={message => { setEdit(null); setDraft(''); setNotice(message) }} />}
      {review && canSend && mode === 'normal' ? (
        <DeliveryDialog
          initial={review}
          onCancel={() => setReview(null)}
          onSend={(edited, delivery) => void submit(edited, delivery)}
        />
      ) : null}
      <CommandPalette
        open={Boolean(actions.length) && commandOpen}
        commands={actions}
        onClose={() => setCommandOpen(false)}
      />
    </div>
  )
}

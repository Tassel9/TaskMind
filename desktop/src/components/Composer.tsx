import { useEffect, useRef, useState } from 'react'

import type { AgentMode, DeliveryRequirement } from '../api/types'
import { suggestDelivery, type DeliveryDraft } from '../agent/deliveryDraft'
import CommandPalette, { type ComposerCommand } from './CommandPalette'
import DeliveryDialog from './DeliveryDialog'
import { Icon } from './Icon'

export type { ComposerCommand }

export interface ComposerProps {
  disabled: boolean
  sending?: boolean
  /** 当前 run 正在执行中：发送按钮转为暂停按钮。 */
  running?: boolean
  onStop?: () => void
  mode?: AgentMode
  onModeChange?: (mode: AgentMode) => void
  onSend: (content: string, delivery?: DeliveryRequirement) => Promise<void>
  value?: string
  onValueChange?: (value: string) => void
  /** 轻量 Command palette 项（CtrlK）。 */
  commands?: ComposerCommand[]
}

export default function Composer({
  disabled,
  sending = false,
  running = false,
  onStop,
  mode = 'normal',
  onModeChange,
  onSend,
  value,
  onValueChange,
  commands,
}: ComposerProps): React.JSX.Element {
  const [internalValue, setInternalValue] = useState('')
  const [commandOpen, setCommandOpen] = useState(false)
  const [review, setReview] = useState<DeliveryDraft | null>(null)
  const retry = useRef<{ content: string; draft: DeliveryDraft } | null>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const draft = value ?? internalValue
  const busy = disabled || sending
  const canSend = draft.trim() !== '' && !busy && !running

  useEffect(() => {
    const onKey = (event: KeyboardEvent): void => {
      if (!review && event.ctrlKey && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        setCommandOpen((open) => !open)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [review])

  const setDraft = (next: string): void => {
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
    const saved = retry.current
    const suggestion = saved?.content === content
      ? { prompt: true, draft: saved.draft }
      : suggestDelivery(content)
    if (!manual && !suggestion.prompt) return false
    setReview(suggestion.draft)
    return true
  }

  const submit = async (confirmed?: DeliveryDraft, delivery?: DeliveryRequirement): Promise<void> => {
    const content = draft.trim()
    if (!canSend) return
    if (mode === 'normal' && !confirmed && openReview(false)) return
    retry.current = null
    setReview(null)
    setDraft('')
    try {
      await onSend(content, delivery)
    } catch {
      // 会话切换后组件已卸载，旧请求不能修改新会话草稿。
      if (!textareaRef.current) return
      setDraft(content)
      // 断线时先让用户看见运行记录，只有再次点击发送才重新确认读取范围。
      if (confirmed && delivery) retry.current = { content, draft: confirmed }
    }
  }

  return (
    <div className="composer-dock">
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
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault()
              void submit()
            }
          }}
          placeholder="告诉 TaskMind 你想完成什么…"
          rows={1}
          disabled={busy}
          aria-label="消息输入框"
        />
        <div className="composer__footer">
          <div className="mode-switch" aria-label="执行模式">
            {(['normal', 'plan'] as const).map((item) => (
              <button
                key={item}
                type="button"
                className={`mode-switch__item ${mode === item ? 'active' : ''}`}
                onClick={() => onModeChange?.(item)}
                aria-pressed={mode === item}
                title={
                  item === 'plan'
                    ? '规划模式会先调查并生成计划，等待你确认后再执行。'
                    : '普通模式会直接执行你的请求。'
                }
                disabled={busy || !onModeChange}
              >
                {item === 'normal' ? '普通' : '规划'}
              </button>
            ))}
          </div>
          {mode === 'normal' && !running ? (
            <button
              type="button" className="composer__delivery"
              disabled={!canSend}
              onClick={() => openReview(true)}
              title="填写消息后可设置文件、发布和内容要求"
            >
              <Icon name="runs" size={14} />交付核验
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
              <Icon name="pause" size={16} />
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
              {sending ? <span className="spinner spinner--light" /> : <Icon name="send" size={16} />}
            </button>
          )}
        </div>
      </div>
      {review && canSend && mode === 'normal' ? (
        <DeliveryDialog
          initial={review}
          onCancel={() => setReview(null)}
          onSend={(edited, delivery) => void submit(edited, delivery)}
        />
      ) : null}
      <CommandPalette
        open={Boolean(commands?.length) && commandOpen}
        commands={commands ?? []}
        onClose={() => setCommandOpen(false)}
      />
    </div>
  )
}

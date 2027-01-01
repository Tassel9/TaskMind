import { useEffect, useRef, useState, type ReactNode } from 'react'

import type { AgentMode, DeliveryRequirement } from '../api/types'
import type { InboxDelivery } from '../api/conversations'
import { ArrowUp, ChevronDown, ClipboardCheck, ListPlus, Pause, Play, ShieldCheck, ShieldAlert, SlidersHorizontal } from 'lucide-react'

import { suggestDelivery, type DeliveryDraft } from '../agent/deliveryDraft'
import { profileEdit, type ProfileEdit } from '../agent/profileEdit'
import { splitCapabilities, withCapabilities, type Capability } from '../agent/slash'
import { useBusyEnter } from '../stores/busyEnter'
import CommandPalette, { type ComposerCommand } from './CommandPalette'
import { useAttachments } from './Attachments'
import DeliveryDialog from './DeliveryDialog'
import SaveDetailsDialog from './SaveDetailsDialog'
import { CapabilityTags, useSlashMenu } from './SlashMenu'
import './Composer.css'

export type { ComposerCommand }

export interface ComposerProps {
  disabled: boolean
  home?: boolean
  sending?: boolean
  /** 运行时空草稿保留暂停入口，有草稿时允许排队或插话。 */
  running?: boolean
  onStop?: () => void
  onEnqueue?: (content: string, delivery: InboxDelivery, requirement?: DeliveryRequirement, review?: DeliveryDraft) => Promise<void>
  onSteerQueue?: () => void
  onResumeQueue?: () => void
  queueBusy?: boolean
  mode?: AgentMode
  onModeChange?: (mode: AgentMode) => void
  onSend: (content: string, delivery?: DeliveryRequirement, review?: DeliveryDraft) => Promise<void>
  retryDraft?: DeliveryDraft
  value?: string
  onValueChange?: (value: string) => void
  workspaceRoot?: string
  files?: File[]
  onFilesChange?: (files: File[]) => void
  modelPicker?: ReactNode
  fullControl?: boolean
  onFullControlChange?: (on: boolean) => void
  onOpenModel?: () => void
  onOpenExtensions?: (kind?: Capability['kind']) => void
  /** 轻量 Command palette 项（CtrlK）。 */
  commands?: ComposerCommand[]
}

export default function Composer({
  disabled,
  home = false,
  sending = false,
  running = false,
  onStop,
  onEnqueue,
  onSteerQueue,
  onResumeQueue,
  queueBusy = false,
  mode = 'normal',
  onModeChange,
  onSend,
  retryDraft,
  value,
  onValueChange,
  workspaceRoot,
  files = [],
  onFilesChange,
  modelPicker,
  fullControl, onFullControlChange,
  onOpenModel,
  onOpenExtensions,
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
  const { items, text } = splitCapabilities(draft, true)
  const submitting = useRef(false)
  const preferred = useBusyEnter(state => state.primary)
  const primary = running ? preferred : 'followup'
  const alternative = primary === 'followup' ? 'steer' : 'followup'
  const labels = { followup: '排队发送', steer: '插话发送' }
  const shortcut = typeof window !== 'undefined' && window.taskmind?.platform === 'darwin' ? '⌘+Enter' : 'Ctrl+Enter'
  const locked = disabled || (sending && !onEnqueue)
  const attachments = useAttachments(files, next => onFilesChange?.(next), locked || queueBusy, workspaceRoot)
  const busy = locked || attachments.busy
  const empty = !draft.trim() && !files.length
  const modeConflict = mode === 'plan' && items.length > 0
  const canSend = !empty && !busy && !queueBusy && !modeConflict && (!running || !!onEnqueue)
  const resume = !running && empty && !!onResumeQueue
  const sendLabel = resume ? '继续发送队列' : queueBusy || busy && sending ? '正在发送'
    : onEnqueue && !empty ? labels[primary] : '发送'
  const placeholder = items.length ? '补充任务要求，或输入 / 继续添加…'
    : home ? '直接说说你想做什么，输入 / 选择技能或工具…'
    : onSteerQueue ? `${shortcut} 插话发送全部排队消息`
    : running && onEnqueue ? `Enter ${labels[primary]}，${shortcut} ${labels[alternative]}` : '继续对话，输入 / 选择技能或工具…'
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

  const slash = useSlashMenu({
    input: textareaRef, text, items,
    change: next => { retry.current = null; setDraft(next) },
    disabled: busy || queueBusy || commandOpen || !!review || !!edit,
    planning: mode === 'plan',
    pickFile: workspaceRoot ? attachments.pick : undefined,
    togglePlan: !running && (!items.length || mode === 'plan') && onModeChange
      ? () => onModeChange(mode === 'plan' ? 'normal' : 'plan') : undefined,
    openModel: onOpenModel,
    openExtensions: onOpenExtensions,
    newChat: commands?.find(cmd => cmd.id === 'new' && !cmd.disabled)?.onSelect,
    artifacts: commands?.find(cmd => cmd.id === 'artifacts' && !cmd.disabled)?.onSelect,
  })

  useEffect(() => {
    const textarea = textareaRef.current
    if (!textarea) return
    textarea.style.height = '0px'
    textarea.style.height = `${Math.min(textarea.scrollHeight, 160)}px`
  }, [draft])

  const openReview = (manual: boolean): boolean => {
    const content = draft.trim() || (files.length ? '请查看附件。' : '')
    const saved = retryDraft ? { content, draft: retryDraft } : retry.current
    const suggestion = saved?.content === content
      ? { prompt: true, draft: saved.draft }
      : suggestDelivery(text.trim())
    if (!manual && !suggestion.prompt) return false
    setReview(suggestion.draft)
    return true
  }

  const submit = async (target: InboxDelivery = primary, confirmed?: DeliveryDraft,
    delivery?: DeliveryRequirement, ordinary = false): Promise<void> => {
    if (!canSend || (!onEnqueue && submitting.current)) return
    slash.close()
    const local = !ordinary && !files.length && profileEdit(text.trim())
    if (local) {
      setReview(null)
      setEdit(local)
      return
    }
    if ((!onEnqueue || target === 'followup' || retryDraft) && mode === 'normal' && !confirmed && openReview(false)) return
    const content = files.length ? await attachments.prepare(draft.trim()) : draft.trim()
    if (content === null) return
    if (onEnqueue) {
      setReview(null)
      await onEnqueue(content, target, delivery, delivery ? confirmed : undefined)
      return
    }
    submitting.current = true
    retry.current = null
    setReview(null)
    setDraft('')
    if (files.length) onFilesChange?.([])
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
      {slash.menu}
      {modeConflict && <div className="composer__notice" role="status">切换到普通模式或移除已选扩展后再发送。</div>}
      {notice && <div className="composer__notice" role="status">{notice}</div>}
      <div className={`composer ${busy ? 'composer--busy' : ''}`} {...attachments.handlers}>
        {attachments.tray}
        <CapabilityTags items={items} remove={slash.remove} />
        <textarea
          ref={textareaRef}
          className="composer__input"
          value={text}
          {...slash.controls}
          onBlur={slash.close}
          onClick={event => slash.inspect(event.currentTarget)}
          onCompositionStart={slash.close}
          onCompositionEnd={event => slash.inspect(event.currentTarget)}
          onChange={(event) => {
            retry.current = null
            setDraft(withCapabilities(items, event.target.value))
            if (!(event.nativeEvent as InputEvent).isComposing) slash.inspect(event.currentTarget)
          }}
          onKeyUp={event => {
            if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key) && !event.nativeEvent.isComposing) {
              slash.inspect(event.currentTarget)
            }
          }}
          onKeyDown={(event) => {
            if (slash.keyDown(event)) return
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) {
              event.preventDefault()
              if (event.repeat || busy || queueBusy) return
              const accelerated = running && (event.ctrlKey || event.metaKey)
              if (accelerated && empty) onSteerQueue?.()
              else void submit(accelerated ? alternative : primary)
            }
          }}
          placeholder={placeholder}
          autoFocus
          rows={1}
          disabled={busy}
          aria-label="消息输入框"
        />
        <div className="composer__footer">
          {workspaceRoot && attachments.button}
          <label className="composer__mode">
            <SlidersHorizontal size={15} aria-hidden="true" />
            <select aria-label="执行模式" value={mode} disabled={busy || running || !onModeChange}
              onChange={(event) => onModeChange?.(event.target.value as AgentMode)}>
              <option value="normal">普通</option>
              <option value="plan">规划</option>
            </select>
            <ChevronDown size={13} aria-hidden="true" />
          </label>
          {mode === 'normal' && onFullControlChange && (
            <label className={`composer__mode${fullControl ? ' composer__mode--full' : ''}`}
              title={fullControl ? '命令可直接访问本机和网络。切换会话或断开连接后重置。' : '命令在离线沙箱中执行，敏感操作需要审批'}>
              {fullControl ? <ShieldAlert size={15} /> : <ShieldCheck size={15} />}
              <select aria-label="权限模式" value={fullControl ? 'full' : 'standard'} disabled={busy || running}
                onChange={event => {
                  const enable = event.target.value === 'full'
                  if (!enable || window.confirm('为当前会话开启完全控制？\n\nTaskMind 将自动执行工具，可直接在本机运行命令、读写文件和访问网络。网页或文件中的恶意指令可能导致数据丢失或泄露。\n\n仅对当前会话的手动发送生效。切换会话、进入规划或断线后恢复标准审批。')) {
                    onFullControlChange(enable)
                  }
                }}>
                <option value="standard">标准审批</option>
                <option value="full">完全控制</option>
              </select>
              <ChevronDown size={13} aria-hidden="true" />
            </label>
          )}
          {mode === 'plan' && !running && <small>先调查并生成计划，等你确认后执行</small>}
          {mode === 'normal' && canSend && fileTask ? (
            <button
              type="button" className="composer__delivery"
              onClick={() => openReview(true)}
              title="填写消息后可设置文件、发布和内容要求"
            >
              <ClipboardCheck size={15} aria-hidden="true" />交付核验
            </button>
          ) : null}
          {modelPicker}
          {running && onEnqueue && !empty && (
            <button type="button" className="composer__delivery composer__alternative"
              disabled={!canSend} onClick={() => void submit(alternative)} title={`${labels[alternative]} (${shortcut})`}>
              {labels[alternative]} <kbd>{shortcut}</kbd>
            </button>
          )}
          {running && (empty || !onEnqueue) ? (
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
              onClick={() => resume ? onResumeQueue?.() : void submit()}
              disabled={resume ? busy || queueBusy : !canSend}
              aria-label={sendLabel}
              title={sendLabel}
            >
              {queueBusy || busy && sending ? <span className="spinner spinner--light" />
                : resume ? <Play size={17} aria-hidden="true" />
                : onEnqueue && primary === 'followup' ? <ListPlus size={19} aria-hidden="true" />
                : <ArrowUp size={19} aria-hidden="true" />}
            </button>
          )}
        </div>
      </div>
      {edit && <SaveDetailsDialog changes={edit} onCancel={() => setEdit(null)}
        onChat={() => { setEdit(null); void submit(primary, undefined, undefined, true) }}
        onSaved={message => { setEdit(null); setDraft(''); setNotice(message) }} />}
      {review && canSend && mode === 'normal' ? (
        <DeliveryDialog
          initial={review}
          onCancel={() => setReview(null)}
          onSend={(edited, delivery) => void submit('followup', edited, delivery)}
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

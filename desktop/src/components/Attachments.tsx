import { useEffect, useRef, useState, type HTMLAttributes } from 'react'
import { FileText, Image, Paperclip, X } from 'lucide-react'

import { attachmentError, uploadAttachments } from '../api/attachments'
import { getModelSettings } from '../api/modelSettings'
import './Attachments.css'

function sizeLabel(bytes: number): string {
  if (bytes < 1024) return bytes + ' B'
  if (bytes < 1024 * 1024) return Math.ceil(bytes / 1024) + ' KiB'
  return (bytes / 1024 / 1024).toFixed(1) + ' MiB'
}

function transferredFiles(data: DataTransfer | null): File[] {
  if (!data) return []
  if (data.files?.length) return Array.from(data.files)
  return Array.from(data.items ?? []).flatMap(item => {
    const file = item.kind === 'file' ? item.getAsFile() : null
    return file ? [file] : []
  })
}

/** Keep File objects in the conversation draft. Only copy them on submit. */
export function useAttachments(
  files: File[],
  onChange: (files: File[]) => void,
  disabled: boolean,
  workspaceRoot?: string,
) {
  const picker = useRef<HTMLInputElement>(null)
  const pending = useRef<symbol | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [dragging, setDragging] = useState(false)
  const locked = disabled || busy || !workspaceRoot
  const [target, setTarget] = useState('')
  const [consent, setConsent] = useState<File[]>()
  const hasImages = files.some(file => /\.(png|jpe?g|webp|gif)$/i.test(file.name))
  useEffect(() => {
    setTarget('')
    setConsent(undefined)
    if (!window.taskmind || !workspaceRoot || !hasImages) return
    let active = true
    void getModelSettings().then(settings => {
      const role = settings.active_roles?.vision
      if (active && role?.enabled && role.provider && role.model && !role.provider.startsWith('local-')) {
        setTarget(role.provider + ' / ' + role.model)
      }
    }).catch(() => {})
    return () => { active = false }
  }, [workspaceRoot, hasImages])

  useEffect(() => {
    setError('')
    setBusy(false)
    setDragging(false)
    return () => { pending.current = null }
  }, [workspaceRoot])

  function update(next: File[]) {
    const problem = attachmentError(next)
    setError(problem)
    if (!problem) {
      setConsent(undefined)
      onChange(next)
    }
  }

  const handlers: HTMLAttributes<HTMLDivElement> = {
    onPaste(event) {
      const incoming = transferredFiles(event.clipboardData)
      if (!incoming.length) return
      event.preventDefault()
      if (!locked) update([...files, ...incoming])
    },
    onDragOver(event) {
      if (!Array.from(event.dataTransfer.types ?? []).includes('Files')) return
      event.preventDefault()
      event.dataTransfer.dropEffect = locked ? 'none' : 'copy'
      setDragging(!locked)
    },
    onDragLeave(event) {
      if (!(event.relatedTarget instanceof Node) || !event.currentTarget.contains(event.relatedTarget)) {
        setDragging(false)
      }
    },
    onDrop(event) {
      setDragging(false)
      const incoming = transferredFiles(event.dataTransfer)
      if (!incoming.length) return
      event.preventDefault()
      if (!locked) update([...files, ...incoming])
    },
  }

  async function prepare(text: string): Promise<string | null> {
    if (pending.current) return null
    if (!files.length) return text
    if (!workspaceRoot || disabled) {
      setError('请在工作区连接完成后发送附件。')
      return null
    }
    const token = Symbol()
    pending.current = token
    setBusy(true)
    setError('')
    try {
      const message = await uploadAttachments(text, files, workspaceRoot, files === consent ? target : undefined)
      return pending.current === token ? message : null
    } catch (err) {
      if (pending.current === token) setError(err instanceof Error ? err.message : '附件上传失败，请重试。')
      return null
    } finally {
      if (pending.current === token) {
        pending.current = null
        setBusy(false)
      }
    }
  }

  const pick = () => { if (!locked) picker.current?.click() }
  const button = <>
    <input ref={picker} type="file" multiple hidden disabled={locked} aria-label="选择附件"
      onChange={event => {
        const incoming = Array.from(event.currentTarget.files ?? [])
        event.currentTarget.value = ''
        if (!locked && incoming.length) update([...files, ...incoming])
      }} />
    <button type="button" className="attachment-button" aria-label="添加附件"
      title="选择、拖入或粘贴附件（最多 8 个，共 8 MiB）。支持文本、PDF 和 Office 文字提取，在 Windows 上可识别图片文字。"
      disabled={locked} onClick={pick}>
      <Paperclip size={18} aria-hidden="true" />
    </button>
  </>

  const tray = files.length || error || dragging || busy ? (
    <div className="attachment-tray">
      {files.map((file, index) => {
        const Icon = file.type.startsWith('image/') ? Image : FileText
        return (
          <span className="attachment-chip" key={index} title={file.name}>
            <Icon size={16} aria-hidden="true" />
            <span>{file.name}</span>
            <small>{sizeLabel(file.size)}</small>
            <button type="button" disabled={disabled || busy} aria-label={'移除附件 ' + file.name}
              onClick={() => update(files.filter((_, position) => index !== position))}>
              <X size={14} aria-hidden="true" />
            </button>
          </span>
        )
      })}
      {target && hasImages && <label>
        <input type="checkbox" disabled={locked} checked={files === consent}
          onChange={event => setConsent(event.target.checked ? files : undefined)} />
        本次发送原图给 {target} 识别文字（PNG、JPEG、WebP、GIF，单张 ≤ 4 MiB，可能计费）
      </label>}
      {dragging && <span className="attachment-drop" role="status">松开以添加附件</span>}
      {busy && <span role="status">正在保存附件并提取文字…</span>}
      {error && <span role="alert">{error}</span>}
    </div>
  ) : null

  return { button, tray, handlers, busy, prepare, pick }
}

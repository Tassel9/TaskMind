import { CalendarClock, FileText, Laptop, Paperclip, Send, X } from 'lucide-react'
import { useEffect, useRef, useState, type FormEvent } from 'react'

import { dateLabel, type Draft, type Grant } from './types'

interface Props {
  draft: Draft
  change: (draft: Draft) => void
  grants: Grant[]
  writer?: string
  connected: boolean
  busy: boolean
  submit: (params: Record<string, unknown>) => void
}

export default function Composer({ draft, change, grants, writer, connected, busy, submit }: Props) {
  const [error, setError] = useState('')
  const [reading, setReading] = useState(false)
  const picker = useRef<HTMLInputElement>(null)
  const loaded = useRef(false)
  useEffect(() => {
    loaded.current = true
    return () => { loaded.current = false }
  }, [])

  function edit(updates: Partial<Draft>) {
    setError('')
    change({ ...draft, ...updates, submittedKey: undefined })
  }

  async function selectFile(file?: File) {
    if (!file) return
    if (file.size > 8192 || !file.size || file.name.length > 128 || /[/\\\x00-\x1f]/.test(file.name)) {
      setError('请选择 1 至 8192 字节的文本文件，文件名最多 128 个字符。')
      return
    }
    setReading(true)
    try {
      const content = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer())
      if (!loaded.current) return
      if (!content.trim() || content.includes('\0')) throw new Error()
      edit({ file: { filename: file.name, content }, consent: false, grantId: '' })
    } catch {
      setError('无法读取附件，请选择有内容的 UTF-8 文本文件。')
    } finally {
      setReading(false)
    }
  }

  function send(event: FormEvent) {
    event.preventDefault()
    if (!draft.title.trim() || busy || reading || !connected || !writer) return
    const runAt = draft.schedule && new Date(draft.schedule).getTime() / 1000
    if (draft.schedule && (!runAt || (!draft.submittedKey && runAt * 1000 <= Date.now()))) {
      setError('请选择未来的执行时间，或清空时间立即执行。')
      return
    }
    if (draft.file && !draft.consent) {
      setError('请确认允许上传所选文件，或移除附件。')
      return
    }
    if (draft.grantId && !draft.submittedKey && !grants.some(g => g.grant_id === draft.grantId)) {
      setError('这项设备授权已不可用，请重新选择。')
      return
    }
    const key = draft.submittedKey || crypto.randomUUID()
    change({ ...draft, submittedKey: key })
    submit({
      request_key: key, title: draft.title.trim(), description: draft.description.trim(),
      ...(runAt ? { run_at: runAt } : {}),
      ...(draft.file ?? {}),
      ...(draft.grantId ? { grant_id: draft.grantId } : {}),
    })
  }

  return (
    <form className="server-compose" onSubmit={send}>
      <h1>新建任务</h1>
      <p>任务由服务器执行。离开后可以在其他设备上继续审批。</p>
      <fieldset disabled={busy || reading}>
        <label>任务名称
          <input required maxLength={200} value={draft.title} placeholder="例如，整理本周项目进展"
            onChange={e => edit({ title: e.target.value })} />
        </label>
        <label>任务说明
          <textarea rows={6} maxLength={4000} value={draft.description}
            placeholder="写下目标、要点和希望交付的格式…"
            onChange={e => edit({ description: e.target.value })} />
        </label>
        <div className="server-options">
          <label><span><CalendarClock size={15} /> 执行时间</span>
            <input type="datetime-local" value={draft.schedule}
              onChange={e => edit({ schedule: e.target.value })} />
            <small>使用本机时区，留空立即执行</small>
          </label>
          <label><span><Laptop size={15} /> 设备文件</span>
            <select disabled={!!draft.file} value={draft.grantId}
              onChange={e => edit({ grantId: e.target.value })}>
              <option value="">不使用设备</option>
              {draft.grantId && !grants.some(g => g.grant_id === draft.grantId) &&
                <option value={draft.grantId} disabled>授权已不可用</option>}
              {grants.map(g => <option key={g.grant_id} value={g.grant_id}>
                {g.device_name} · {g.label} · {dateLabel(g.expires_at)} 到期
              </option>)}
            </select>
            <small>{draft.grantId ? '执行时读取，设备离线则等待' : '可以选择已授权的单个文件'}</small>
          </label>
        </div>
        {draft.file ? (
          <div className="server-file">
            <div><FileText size={16} /> <strong>{draft.file.filename}</strong>
              <button type="button" aria-label="移除附件"
                onClick={() => edit({ file: undefined, consent: false })}><X size={16} /></button>
            </div>
            <label>
              <input type="checkbox" checked={draft.consent}
                onChange={e => { setError(''); change({ ...draft, consent: e.target.checked }) }} />
              允许将文件名和全文上传到当前服务器，用于本次任务
            </label>
          </div>
        ) : (
          <div className="server-attach">
            <input hidden ref={picker} type="file" accept=".txt,.md,.csv,.json,text/plain"
              aria-label="选择文本文件" onChange={e => {
                const file = e.target.files?.[0]
                e.target.value = ''
                void selectFile(file)
              }} />
            <button type="button" disabled={!!draft.grantId} onClick={() => picker.current?.click()}>
              <Paperclip size={15} />添加文本附件
            </button>
            <small>UTF-8，最多 8 KiB</small>
          </div>
        )}
        {error && <p role="alert">{error}</p>}
        {connected && !writer && <p role="alert">服务器未启用写作 Agent，请联系管理员。</p>}
        {draft.submittedKey && !busy &&
          <p role="alert">未确认提交结果，请先核对任务列表。直接重试会沿用原请求，修改内容后将创建新任务。</p>}
        <footer>
          <small>{connected ? writer && '写作 Agent · ' + writer : '未提交，草稿仅保留在本窗口'}</small>
          <button type="submit" className="server-primary"
            disabled={!connected || !writer || !draft.title.trim() || (!!draft.file && !draft.consent)}>
            <Send size={15} />{busy ? '正在提交…' : draft.submittedKey ? '重试提交' : '提交任务'}
          </button>
        </footer>
      </fieldset>
    </form>
  )
}

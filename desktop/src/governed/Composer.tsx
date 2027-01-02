import { CalendarClock, ChevronDown, FileText, Laptop, Paperclip, PenLine, Send, X } from 'lucide-react'
import { useEffect, useRef, useState, type FormEvent } from 'react'

import { dateLabel, type Bridge, type Draft, type Grant } from './types'

interface PreferenceProps {
  bridge: Bridge
  connected: boolean
  expired: (error: unknown) => boolean
  description: string
  insert: (description: string) => void
}

interface Preference {
  revision: number
  text: string
}

function WriterPreferences({ bridge, connected, expired, description, insert }: PreferenceProps) {
  const [open, setOpen] = useState(false)
  const [saved, setSaved] = useState<Preference>()
  // Keep edits separate from the last server version, including during reload.
  const [edit, setEdit] = useState<string>()
  const [pending, setPending] = useState(false)
  const [confirm, setConfirm] = useState(false)
  const [error, setError] = useState('')
  const [status, setStatus] = useState('')
  const turn = useRef(0)
  useEffect(() => () => { ++turn.current }, [])

  const value = edit ?? saved?.text ?? ''
  const dirty = value !== saved?.text
  const size = [...value].length
  const combined = [description, value.trim()].filter(Boolean).join('\n\n')
  const tooLong = [...combined].length > 4000

  async function sync(text?: string) {
    if (pending || !connected || (text !== undefined && (!saved || [...text].length > 1000))) return
    const id = ++turn.current
    setPending(true)
    setConfirm(false)
    setError('')
    setStatus('')
    try {
      const reply = (text === undefined
        ? await bridge.rpc('writer.memory.get', {})
        : await bridge.rpc('writer.memory.set', { revision: saved!.revision, text })) as Preference
      if (id !== turn.current) return
      if (!Number.isSafeInteger(reply?.revision) || reply.revision < 0 ||
          typeof reply.text !== 'string' || [...reply.text].length > 1000) throw new Error()
      setSaved(reply)
      if (text === undefined) {
        // Typing and then undoing an edit should not shadow a newer server value.
        setEdit(current => current === saved?.text || current === reply.text ? undefined : current)
      } else {
        // A later keystroke wins over an older save response.
        setEdit(current => current === edit ? undefined : current)
        setStatus(text ? '已保存到当前工作区。' : '已清空服务器上的偏好。')
      }
    } catch (reason) {
      if (id !== turn.current || expired(reason)) return
      setError(text === undefined ? '读取失败，请重新读取。'
        : '保存未确认，其他设备可能已修改。请重新读取并核对，本次编辑已保留。')
    } finally {
      if (id === turn.current) setPending(false)
    }
  }

  return <>
    <button type="button" className="server-memory-toggle" aria-expanded={open}
      onClick={() => {
        setOpen(!open)
        setConfirm(false)
        if (!open && connected) void sync()
      }}>
      <PenLine size={14} />写作偏好<ChevronDown size={13} />
    </button>
    {open && <section className="server-memory" aria-label="个人写作偏好">
      <small>偏好保存在当前工作区。只有填入任务说明并提交后才会发送给模型。清空不会更改已提交的任务。</small>
      {saved && <>
        <textarea aria-label="偏好内容" rows={3} value={value}
          placeholder="例如，先写结论，再分条列出关键数据"
          onChange={event => {
            setEdit(event.target.value)
            setConfirm(false)
            setStatus('')
          }} />
        <div className="server-memory-actions">
          <small>{size}/1000{dirty && ' · 未保存'}</small>
          <button type="button" disabled={pending || !connected || !saved.text}
            onClick={() => setConfirm(!confirm)}>{confirm ? '取消清空' : '清空偏好'}</button>
          {confirm && <button type="button" disabled={!connected || pending}
            onClick={() => void sync('')}>确认清空</button>}
          <button type="button" disabled={pending || !connected || !dirty || size > 1000 || !value.trim()}
            onClick={() => void sync(value)}>保存偏好</button>
          <button type="button" disabled={tooLong || size > 1000 || !value.trim()}
            onClick={() => insert(combined)}>填入任务说明</button>
        </div>
        {size > 1000 && <p role="alert">写作偏好最多 1000 字，请先缩短。</p>}
        {tooLong && <p role="alert">填入后将超过 4000 字，请先缩短任务说明或偏好。</p>}
      </>}
      {pending && <small role="status">正在同步…</small>}
      {!connected && <small>重新连接后可读取和保存偏好。</small>}
      {status && <small role="status">{dirty ? '已同步之前的内容，新编辑待保存。' : status}</small>}
      {error && <p role="alert">{error}</p>}
      {connected && !pending && <div className="server-memory-actions">
        {saved && dirty && <details>
          <summary>对照服务器版本</summary>
          <pre>{saved.text || '尚未保存偏好'}</pre>
          <button type="button" onClick={() => { setEdit(undefined); setConfirm(false) }}>
            采用服务器版本
          </button>
        </details>}
        <button type="button" onClick={() => void sync()}>重新读取</button>
      </div>}
    </section>}
  </>
}

interface Props {
  teamName?: string
  bridge: Bridge
  expired: PreferenceProps['expired']
  draft: Draft
  change: (draft: Draft) => void
  grants: Grant[]
  writer?: string
  connected: boolean
  busy: boolean
  submit: (params: Record<string, unknown>) => void
}

export default function Composer({
  draft, change, grants, writer, connected, busy, submit, bridge, expired, teamName,
}: Props) {
  const [error, setError] = useState('')
  const descriptionTooLong = [...draft.description].length > 4000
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
    if (!draft.title.trim() || descriptionTooLong || busy || reading || !connected || !writer) return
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
      <p>{teamName ? '提交给「' + teamName + '」，团队成员可查看任务内容和交付物。' : '任务由服务器执行。离开后可以在其他设备上继续审批。'}</p>
      <fieldset disabled={busy || reading}>
        <label>任务名称
          <input required maxLength={200} value={draft.title} placeholder="例如，整理本周项目进展"
            onChange={e => edit({ title: e.target.value })} />
        </label>
        <div className="server-instructions">
          <label htmlFor="server-instructions">任务说明</label>
          <textarea id="server-instructions" rows={6} value={draft.description}
            placeholder="写下目标、要点和希望交付的格式…"
            onChange={e => edit({ description: e.target.value })} />
          {!teamName && <WriterPreferences bridge={bridge} connected={connected} expired={expired}
            description={draft.description} insert={description => edit({ description })} />}
        </div>
        {descriptionTooLong && <p role="alert">任务说明最多 4000 字，请先缩短。</p>}
        <div className="server-options">
          <label><span><CalendarClock size={15} /> 执行时间</span>
            <input type="datetime-local" value={draft.schedule}
              onChange={e => edit({ schedule: e.target.value })} />
            <small>使用本机时区，留空立即执行</small>
          </label>
          {!teamName && <label><span><Laptop size={15} /> 设备文件</span>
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
          </label>}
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
              {teamName ? '允许向团队提交文件名和全文，用于本次任务' : '允许将文件名和全文上传到当前服务器，用于本次任务'}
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
            disabled={!connected || !writer || descriptionTooLong || !draft.title.trim() || (!!draft.file && !draft.consent)}>
            <Send size={15} />{busy ? '正在提交…' : draft.submittedKey ? '重试提交' : '提交任务'}
          </button>
        </footer>
      </fieldset>
    </form>
  )
}

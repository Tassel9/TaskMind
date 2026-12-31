import { useEffect, useId, useRef, useState, type FormEvent } from 'react'

import {
  clearRecentMail, createGrant, isMailProvider, recentMail,
  type Connection, type MailCandidate,
} from '../api/connections'
import { toast } from '../stores/toasts'
import { Button } from './ui'

const dayMs = 86_400_000
const pickerLifetimeMs = 180_000

function localMinute(time: number): string {
  const date = new Date(time)
  return new Date(time - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
}

function isRelativeFile(path: string): boolean {
  return path.split(/[\\/]/).every(part =>
    part.length > 0 && part.trim() === part && !part.endsWith('.') &&
    !/[<>:"|?*\x00-\x1f]/.test(part),
  )
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : '操作失败，请重试。'
}

function clearPicker(id: string): void {
  void clearRecentMail(id).catch(() => toast.error('无法确认近期邮件列表已清空。临时选择将在 3 分钟内失效。'))
}

export default function ConnectionGrantForm({ connection, onSaved, onCancel, onFailure }: {
  connection: Connection
  onSaved: () => void
  onCancel: () => void
  onFailure: () => void
}): React.JSX.Element {
  const [path, setPath] = useState('')
  const [until, setUntil] = useState(() => localMinute(Date.now() + dayMs))
  const [background, setBackground] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [items, setItems] = useState<MailCandidate[] | null>(null)
  const [selected, setSelected] = useState('')
  const picker = useRef<{ expires: number; timer?: number } | null>(null)
  const mail = isMailProvider(connection.provider)
  const qq = connection.provider === 'qqmail'
  const id = connection.id
  const pathId = useId()
  const pickFile = window.taskmind?.pickWorkspaceFile

  // 选信信息只留在当前表单，不写入查询缓存、聊天记录或全局状态。
  useEffect(() => () => {
    if (!picker.current) return
    window.clearTimeout(picker.current.timer)
    picker.current = null
    clearPicker(id)
  }, [id])

  const browse = async (): Promise<void> => {
    if (mail || !pickFile || !connection.workspace_root || loading || saving) return
    setLoading(true)
    setError('')
    try {
      const selectedPath = await pickFile(connection.workspace_root)
      if (selectedPath === null) return
      if (!isRelativeFile(selectedPath)) throw new Error()
      setPath(selectedPath)
    } catch {
      setPath('')
      setError('无法选择该文件。请在当前工作区内选择文件，或手动填写相对路径。')
    } finally {
      setLoading(false)
    }
  }

  const loadMail = async (): Promise<void> => {
    setLoading(true)
    setError('')
    setItems(null)
    setSelected('')
    window.clearTimeout(picker.current?.timer)
    const session = { expires: Date.now() + pickerLifetimeMs }
    picker.current = session
    try {
      const { candidates } = await recentMail(id)
      // 清理操作会使后端的旧请求失效。迟到的回包也不能覆盖新一轮选信。
      if (picker.current !== session) return
      setItems(candidates)
      picker.current.timer = window.setTimeout(() => {
        setItems(null)
        setSelected('')
        setError('选信已超时。请重新获取近期邮件。')
        picker.current = null
        clearPicker(id)
      }, session.expires - Date.now())
    } catch (err) {
      if (picker.current === session) {
        setError(errorMessage(err))
        onFailure()
      }
    } finally {
      if (picker.current === session) setLoading(false)
    }
  }

  const submit = async (event: FormEvent): Promise<void> => {
    event.preventDefault()
    if (saving || loading) return
    const expires = Date.parse(until)
    const now = Date.now()
    if (!Number.isFinite(expires) || expires <= now || expires > now + 30 * dayMs || localMinute(expires) !== until) {
      setError('请选择未来 30 天内的有效本机时间。')
      return
    }
    if (mail && (!selected || !picker.current || picker.current.expires <= now)) {
      setError('请选择一封仍在有效期内的邮件。')
      return
    }
    if (!mail && !isRelativeFile(path)) {
      setError('请填写工作区内的文件相对路径，例如 申请材料/登记表.pdf。')
      return
    }
    setSaving(true)
    setError('')
    try {
      await createGrant({
        connection_id: id,
        ...(mail ? { selection_id: selected } : { path }),
        expires_at: new Date(expires).toISOString(),
        background,
      })
      toast.success('授权已保存。')
      onSaved()
    } catch (err) {
      setError(errorMessage(err))
      onFailure()
    } finally {
      setSaving(false)
    }
  }

  return (
    <form className="connections__form" aria-label={mail ? '授权核对回复' : '授权核对文件'}
      noValidate onSubmit={event => void submit(event)}>
      {mail ? (
        <div>
          <strong>选择一封收到的邮件</strong>
          <p>查看{qq ? '收件箱' : '这个账号'}最近最多 10 封邮件的主题、发件人和时间。选信有效期 3 分钟，取消或保存后清空列表。</p>
          {qq && <p>授权后，TaskMind 会在「已发送」中核对你对所选来信的直接回复。结果仅覆盖可见的发件记录。</p>}
          {items?.length ? (
            <div className="connections__picker" role="radiogroup" aria-label="近期邮件">
              {items.map(item => (
                <label key={item.selection_id}>
                  <input type="radio" name="mail" checked={selected === item.selection_id}
                    disabled={saving} onChange={() => { setSelected(item.selection_id); setError('') }} />
                  <span>
                    <bdi>{item.title}</bdi>
                    <small><bdi>{item.sender}</bdi> · {new Date(item.received_at).toLocaleString('zh-CN')}</small>
                  </span>
                </label>
              ))}
            </div>
          ) : (
            <>
              {items && <p role="status">暂无可选的近期邮件。</p>}
              <Button type="button" disabled={loading || saving} onClick={() => void loadMail()}>
                {loading ? '正在获取邮件…' : '允许查看近期邮件'}
              </Button>
            </>
          )}
        </div>
      ) : null}
      <div className="connections__fields">
        {!mail && (
          <div className="connections__path">
            <label htmlFor={pathId}>文件相对路径</label>
            <div>
              <input id={pathId} type="text" placeholder="申请材料/登记表.pdf" autoComplete="off"
                spellCheck={false} value={path} disabled={saving || loading}
                onChange={event => { setPath(event.target.value); setError('') }} />
              {pickFile && connection.workspace_root && (
                <Button type="button" disabled={saving || loading} onClick={() => void browse()}>
                  {loading ? '选择中…' : '浏览文件'}
                </Button>
              )}
            </div>
          </div>
        )}
        <label>
          授权到期时间
          <input type="datetime-local" min={localMinute(Date.now())}
            max={localMinute(Date.now() + 30 * dayMs)} disabled={saving}
            value={until} onChange={event => { setUntil(event.target.value); setError('') }} />
        </label>
      </div>
      {!mail && <p>文件尚未创建时，可手动填写预计存放的相对路径。</p>}
      <p>按本机时间计算，最长 30 天。到期前可以随时撤销。</p>
      <label className="connections__background">
        <input type="checkbox" checked={background} disabled={saving}
          onChange={event => setBackground(event.target.checked)} />
        允许后续跟进在后台核对{qq ? '这封来信的回复' : mail ? '这个会话' : '这个文件'}
      </label>
      <p>保存授权不会自动创建跟进。允许后台核对后，可在列表中单独设置提醒。</p>
      {error && <p role="alert">{error}</p>}
      <div className="connections__actions">
        <Button type="submit" variant="primary" disabled={saving || loading || !(mail ? selected : path) || !until}>
          {saving ? '正在保存…' : '确认授权'}
        </Button>
        <Button type="button" disabled={saving} onClick={onCancel}>取消</Button>
      </div>
    </form>
  )
}

import { useEffect, useRef, useState } from 'react'

import type { ProfileEdit } from '../agent/profileEdit'
import { listProfile, profileValueError, updateProfile, type ProfileIndex, type ProfileField } from '../api/profile'
import './DeliveryDialog.css'

export default function SaveDetailsDialog({ changes, onCancel, onSaved, onChat }: {
  changes: ProfileEdit
  onCancel: () => void
  onSaved: (notice: string) => void
  onChat: () => void
}): React.JSX.Element {
  const ref = useRef<HTMLDialogElement>(null)
  const [index, setIndex] = useState<ProfileIndex>()
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const keys = Object.keys(changes) as ProfileField[]
  const deleting = keys.length > 0 && changes[keys[0]] === null
  const invalid = keys.map(k => changes[k] == null ? undefined : profileValueError(k, changes[k])).find(Boolean)

  useEffect(() => {
    let active = true
    const dialog = ref.current!
    dialog.showModal()
    if (Object.keys(changes).length) {
      void listProfile().then(
        value => { if (active) setIndex(value) },
        () => { if (active) setError('本机资料暂不可用。请在桌面主窗口重试。') },
      )
    }
    return () => { active = false; dialog.close() }
  }, [changes])

  async function save() {
    if (!index || saving || error || invalid) return
    setSaving(true)
    try {
      await updateProfile(changes, index.revision)
      onSaved((deleting ? '已从个人资料删除' : '已保存到本机个人资料') + ' · ' + keys.join('、'))
    } catch {
      setError('暂时无法确认更新结果，请在记忆页核对最新资料后重试。')
      setSaving(false)
    }
  }

  return (
    <dialog className="delivery-dialog" ref={ref} aria-label="确认个人资料"
      onCancel={event => saving ? event.preventDefault() : onCancel()}>
      <h3>{deleting ? '删除个人资料' : '确认个人资料'}</h3>
      {keys.length ? <>
        <p>确认后仅更新本机个人资料。本条消息不会发送给模型，也不会写进聊天记录。</p>
        <div className="delivery-fields">
          {keys.map(key => <label key={key} className="delivery-wide">
            {key}{index?.fields.includes(key) && !deleting ? ' · 覆盖原值' : ''}
            {deleting ? (index && !index.fields.includes(key) ? ' · 尚未保存' : '') :
              <input readOnly value={changes[key] ?? ''} />}
          </label>)}
        </div>
      </> : <p>这条消息没有自动发送。请分行填写，例如「记住我的邮箱是 user@example.com」。密码、验证码等凭据请勿填入。</p>}
      {(error || invalid) && <p role="alert">{error || invalid}</p>}
      <div className="delivery-actions">
        <button type="button" className="btn btn-sm" disabled={saving} onClick={onCancel}>返回编辑</button>
        {keys.length ? <button type="button" className="btn btn-primary btn-sm"
          disabled={!index || !!error || !!invalid || saving} onClick={() => void save()}>
          {deleting ? '确认删除' : '保存到本机'}
        </button> : <button type="button" className="btn btn-sm" onClick={onChat}>按普通消息发给模型</button>}
      </div>
    </dialog>
  )
}

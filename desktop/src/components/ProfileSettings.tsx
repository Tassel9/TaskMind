import { useEffect, useState } from 'react'

import {
  listProfile, PROFILE_FIELDS, profileValueError, readProfile, updateProfile,
  type ProfileField, type ProfileIndex, type ProfileValues,
} from '../api/profile'
import { ConfirmDialog } from './ConfirmDialog'
import { Button, Input } from './ui'
import './Profile.css'

export default function ProfileSettings(): React.JSX.Element {
  const [index, setIndex] = useState<ProfileIndex>()
  const [refresh, setRefresh] = useState(0)
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    let active = true
    void listProfile().then(
      result => { if (active) setIndex(result) },
      () => { if (active) setFailed(true) },
    )
    return () => { active = false }
  }, [refresh])

  function reload(): void {
    setIndex(undefined)
    setFailed(false)
    setRefresh(count => count + 1)
  }

  return (
    <section aria-label="个人资料" className="profile-settings">
      <div className="section-heading">
        <div>
          <h2>个人资料</h2>
          <p>试着说“用我的姓名和手机写一条报名短信”。点击回复下的“本机填入”即可预览，填入的内容不会发给模型。</p>
        </div>
      </div>
      {index ? <ProfileForm index={index} onUpdate={setIndex} onReload={reload} />
        : failed ? <div className="profile-actions">
          <span role="alert">无法加载个人资料，请在 Windows 桌面主窗口重试。</span>
          <Button onClick={reload}>重试</Button>
        </div> : <p role="status">正在读取已保存的字段…</p>}
    </section>
  )
}

function ProfileForm({ index, onUpdate, onReload }: {
  index: ProfileIndex
  onUpdate: (result: ProfileIndex) => void
  onReload: () => void
}): React.JSX.Element {
  // 明文只留在当前表单。收起、保存或离开页面时移除。
  const [original, setOriginal] = useState<ProfileValues>({})
  const [draft, setDraft] = useState<ProfileValues>({})
  const [deleting, setDeleting] = useState<ProfileField>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  const changed = PROFILE_FIELDS.filter(field => (draft[field] ?? '') !== (original[field] ?? ''))
  const invalid = changed.map(field => profileValueError(field, draft[field]!)).find(Boolean)
  const locked = busy || !!error

  function hide(field: ProfileField): void {
    setOriginal({ ...original, [field]: undefined })
    setDraft({ ...draft, [field]: undefined })
  }

  async function reveal(field: ProfileField): Promise<void> {
    setBusy(true)
    setNotice('')
    try {
      const { revision, values } = await readProfile([field])
      if (revision !== index.revision || !values[field]) {
        setError('资料已变动，请重新加载。')
        return
      }
      setOriginal({ ...original, [field]: values[field] })
      setDraft({ ...draft, [field]: values[field] })
    } catch {
      setError('读取失败，请检查桌面连接并重新加载。')
    } finally {
      setBusy(false)
    }
  }

  async function save(remove?: ProfileField): Promise<void> {
    if (locked || (!remove && (invalid || !changed.length))) return
    const changes = remove ? { [remove]: null } : Object.fromEntries(changed.map(key => [key, draft[key]]))
    setBusy(true)
    setNotice('')
    try {
      onUpdate(await updateProfile(changes, index.revision))
      if (remove) hide(remove)
      else {
        setOriginal({})
        setDraft({})
      }
      setNotice(remove ? '已删除' + remove : '已保存个人资料')
    } catch {
      setError('无法确认更改，资料可能已更新。请重新加载后核对。')
    } finally {
      setBusy(false)
      setDeleting(undefined)
    }
  }

  return (
    <>
      <div className="profile-fields">
        {PROFILE_FIELDS.map(field => {
          const saved = index.fields.includes(field)
          const hidden = saved && draft[field] === undefined
          const action = hidden ? '查看并修改' : changed.includes(field) ? '取消修改' : '收起'
          return (
            <div key={field} className="profile-field">
              <span>{field}</span>
              {hidden ? <span className="profile-saved">已保存</span> :
                <Input aria-label={field} placeholder="选填" autoComplete="off" spellCheck={false}
                  disabled={locked} value={draft[field] ?? ''}
                  onChange={event => { setDraft({ ...draft, [field]: event.target.value }); setNotice('') }} />}
              {saved && <>
                <Button aria-label={action + field} size="sm" disabled={busy || (hidden && locked)}
                  onClick={() => hidden ? void reveal(field) : hide(field)}>{action}</Button>
                <Button aria-label={'删除' + field} size="sm" variant="ghost" disabled={locked}
                  onClick={() => setDeleting(field)}>删除</Button>
              </>}
            </div>
          )
        })}
      </div>
      <div className="profile-actions">
        {error ? <>
          <span role="alert">{error}重新加载会丢弃未保存的修改。</span>
          <Button onClick={onReload}>重新加载</Button>
        </> : <>
          {invalid ? <span role="alert">{invalid}</span> : <span role="status">{notice}</span>}
          <Button variant="primary" disabled={busy || !changed.length || !!invalid} onClick={() => void save()}>保存资料</Button>
        </>}
      </div>
      <ConfirmDialog open={!!deleting} title={'删除已保存的' + deleting + '？'}
        message="此后本机填入将无法使用这项资料。" confirmLabel="确认删除" busy={busy}
        onCancel={() => setDeleting(undefined)} onConfirm={() => void save(deleting)} />
    </>
  )
}

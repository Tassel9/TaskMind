import { useEffect, useRef, useState } from 'react'

import { PROFILE_FIELDS, readProfile, type ProfileField } from '../api/profile'
import { Button } from './ui'
import './Profile.css'

// 仅接受主机在本轮用户消息上标出的字段。占位符不能扩大读取范围。
const placeholder = /(?<!\{)\{\{([^{}]+)\}\}(?!\})/g
const markerFormat = /^taskmind_profile_([0-9](?:_[0-9]){0,9})(?:_missing_([0-9](?:_[0-9]){0,9}))?$/

function markerFields(part: string): ProfileField[] | null {
  const indexes = part.split('_').map(Number)
  if (indexes.some((n, i) => i > 0 && n <= indexes[i - 1])) return null
  return indexes.map(index => PROFILE_FIELDS[index])
}

export default function ProfileFill({ marker, template }: {
  marker: string
  template: string
}): React.JSX.Element | null {
  const parts = marker.match(markerFormat)
  if (!parts) return null
  const fields = markerFields(parts[1])
  const unavailable = parts[2] ? markerFields(parts[2]) : []
  if (!fields || !unavailable || unavailable.some(field => fields.includes(field))) return null
  const tags = new Set(Array.from(template.matchAll(placeholder), match => match[1]))
  const remainder = template.replace(placeholder, '')
  const invalid = /\{\{|\}\}/.test(remainder) || [...tags].some(tag => !fields.includes(tag as ProfileField))
  const missing = fields.filter(field => !tags.has(field))
  return <>
    {!!unavailable.length && <p className="profile-hint">{unavailable.join('、')}尚未保存，可在记忆页的个人资料补充。</p>}
    {invalid ? <p className="profile-hint">草稿含有未授权或格式错误的占位符，无法在本机填入。</p>
      : missing.length ? <p className="profile-hint">草稿缺少{missing.join('、')}的占位符，请让助手重新起草。</p>
        : <FillButton fields={fields} template={template} />}
  </>
}

type Preview = { text?: string; error?: string }

function FillButton({ fields, template }: { fields: ProfileField[]; template: string }): React.JSX.Element {
  const [preview, setPreview] = useState<Preview>()
  const request = useRef(0)

  async function open(): Promise<void> {
    const id = ++request.current
    setPreview({})
    try {
      const { values } = await readProfile(fields)
      if (id !== request.current) return
      const missing = fields.filter(field => !values[field])
      if (missing.length) {
        setPreview({ error: '未保存' + missing.join('、') + '，请先在记忆页的“个人资料”里补充。' })
        return
      }
      // 回调只替换模板中的原始占位符，资料里的 $& 或花括号按字面保留。
      setPreview({ text: template.replace(placeholder, (_, field: ProfileField) => values[field]!) })
    } catch {
      if (id === request.current) setPreview({ error: '本机读取失败，请在 Windows 桌面主窗口重新打开预览。' })
    }
  }

  return (
    <div className="profile-fill">
      <Button size="sm" disabled={!!preview} onClick={() => void open()}>本机填入 · {fields.join('、')}</Button>
      {preview && <PreviewDialog preview={preview} close={() => { request.current++; setPreview(undefined) }} />}
    </div>
  )
}

function PreviewDialog({ preview, close }: { preview: Preview; close: () => void }): React.JSX.Element {
  const dialog = useRef<HTMLDialogElement>(null)
  const [notice, setNotice] = useState('')
  useEffect(() => {
    const element = dialog.current!
    element.showModal()
    return () => element.close()
  }, [])

  async function copy(text: string): Promise<void> {
    try {
      await navigator.clipboard.writeText(text)
      setNotice('已复制到系统剪贴板')
    } catch {
      setNotice('复制失败，请手动选择并复制草稿。')
    }
  }

  return (
    <dialog ref={dialog} className="dialog-overlay profile-preview" aria-label="本机填入预览" onCancel={close}>
      <div className="dialog">
        <h3>本机填入预览</h3>
        {preview.error ? <p role="alert">{preview.error}</p> : preview.text ? <>
          <p className="profile-hint">仅在本机预览，不会写回对话或发送给模型。</p>
          <pre className="profile-text" aria-label="已填入的草稿">{preview.text}</pre>
        </> : <p role="status">正在读取所选资料…</p>}
        <div className="profile-actions">
          <span role="status">{notice}</span>
          <Button size="sm" onClick={close}>关闭</Button>
          {preview.text && <Button size="sm" variant="primary" onClick={() => void copy(preview.text!)}>复制草稿</Button>}
        </div>
      </div>
    </dialog>
  )
}

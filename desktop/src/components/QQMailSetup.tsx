import { useLayoutEffect, useRef, useState, type FormEvent } from 'react'

import { bindQQMail } from '../api/connections'
import { Button } from './ui'

export default function QQMailSetup({ onClose, onSettled }: {
  onClose: () => void
  onSettled: (connected: boolean) => void
}): React.JSX.Element {
  const address = useRef<HTMLInputElement>(null)
  const secret = useRef<HTMLInputElement>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useLayoutEffect(() => {
    const account = address.current
    const code = secret.current
    return () => {
      if (account) account.value = ''
      if (code) code.value = ''
    }
  }, [])

  const submit = (event: FormEvent): void => {
    event.preventDefault()
    if (busy || !address.current || !secret.current) return
    const account = address.current.value.trim().toLowerCase()
    if (!/^(?:[0-9]{1,64}|[a-z0-9._-]{1,64}@qq\.com)$/.test(account)) {
      setError('请填写 QQ 号或完整的 @qq.com 邮箱地址。')
      address.current.focus()
      return
    }
    // 授权码只从输入框读一次，直接调用本机 RPC，不传入 React 状态或 Query 缓存。
    const code = secret.current.value.replace(/\s/g, '')
    secret.current.value = ''
    if (!/^[a-zA-Z0-9]{12,64}$/.test(code)) {
      setError('请填写 QQ 邮箱为第三方客户端生成的授权码。')
      secret.current.focus()
      return
    }
    address.current.value = ''
    setBusy(true)
    setError('')
    void bindQQMail(account, code).then(
      () => onSettled(true),
      () => {
        setBusy(false)
        setError('未能完成连接。请检查网络、邮箱地址、IMAP 服务和授权码，再重新填写。')
        onSettled(false)
      },
    )
  }

  return (
    <form className="connections__form" aria-label="配置 QQ 邮箱" autoComplete="off"
      onSubmit={submit} onKeyDown={event => { if (!busy && event.key === 'Escape') onClose() }}>
      <strong>获取客户端授权码</strong>
      <p>在 QQ 邮箱网页版打开「设置 → 账号与安全」，找到 POP3/IMAP/SMTP 服务，开启 IMAP 并生成授权码。请勿填写 QQ 登录密码。</p>
      <div className="connections__fields">
        <label>QQ 号或邮箱地址
          <input ref={address} type="text" autoComplete="off" spellCheck={false} autoFocus
            placeholder="QQ 号或 @qq.com 地址" maxLength={71} disabled={busy} />
        </label>
        <label>客户端授权码
          <input ref={secret} type="password" autoComplete="new-password" spellCheck={false}
            placeholder="粘贴授权码" maxLength={128} disabled={busy} />
        </label>
      </div>
      <p>验证通过后，授权码保存在本机 Windows 凭据管理器。授权码的权限由 QQ 邮箱决定，TaskMind 以只读方式访问，不发信。</p>
      <p>连接后需另行同意，才会列出收件箱最近最多 10 封来信。核对回复只查看「已发送」中可见的相关邮件头。</p>
      {error && <p role="alert">{error}</p>}
      <div className="connections__actions">
        <Button type="submit" variant="primary" disabled={busy}>{busy ? '正在验证…' : '验证并连接'}</Button>
        <Button type="button" disabled={busy} onClick={onClose}>取消</Button>
      </div>
    </form>
  )
}

import { ArrowRight, LockKeyhole, Server } from 'lucide-react'
import { useCallback, useRef, useState, type FormEvent } from 'react'

import mark from '../../design/taskmind-mark.svg'
import { emptyDraft, type Account, type Bridge, type Draft, type Team } from './types'
import Workspace from './Workspace'
import './server.css'

function scope(account: Account) {
  return JSON.stringify([account.origin, account.user_id, account.workspace_id])
}

export default function ServerApp({ bridge }: { bridge: Bridge }) {
  const [account, setAccount] = useState<Account>()
  const [draft, setDraft] = useState(emptyDraft)
  const [team, setTeam] = useState<Team>()
  const [notice, setNotice] = useState('')
  const switchSpace = useCallback((next?: Team, notice = '') => {
    setDraft(emptyDraft)
    setTeam(next)
    setNotice(notice)
  }, [])
  const [url, setUrl] = useState(bridge.url)
  const [username, setUsername] = useState('')
  const [pending, setPending] = useState(false)
  const [message, setMessage] = useState('')
  const password = useRef<HTMLInputElement>(null)
  const suspended = useRef<{ scope: string; draft: Draft }>()

  async function login(event: FormEvent) {
    event.preventDefault()
    if (pending || !password.current) return
    const secret = password.current.value
    password.current.value = ''
    setPending(true)
    setMessage('')
    try {
      const origin = new URL(url.trim()).origin
      const user = { ...await bridge.login(url.trim(), username.trim(), secret), origin }
      const saved = suspended.current
      setDraft(saved?.scope === scope(user) ? saved.draft : emptyDraft)
      suspended.current = undefined
      setAccount(user)
    } catch (error) {
      setMessage(String(error).includes('无法连接服务器')
        ? '无法连接服务器，请检查地址、网络和证书。'
        : '登录失败，请核对服务器地址、账号和密码后再试。')
    } finally {
      setPending(false)
    }
  }

  async function endSession(expired: boolean) {
    if (!account) return
    // A locked draft is restored only after the same identity reauthenticates.
    suspended.current = expired && !team ? { scope: scope(account), draft: { ...draft, consent: false } } : undefined
    switchSpace()
    setAccount(undefined)
    setMessage(expired ? '登录已失效，请重新登录。' : '')
    if (!expired) setUsername('')
    setPending(true)
    try {
      await bridge.logout()
    } catch {
      if (!expired) setMessage('已清空本窗口，服务器尚未确认会话注销。')
    } finally {
      setPending(false)
    }
  }

  if (account) return (
    <Workspace key={team?.workspace_id ?? 'private'}
      initialTeam={team} switchSpace={switchSpace} notice={notice}
      account={account} bridge={bridge} endSession={endSession}
      draft={draft} setDraft={setDraft}
    />
  )

  return (
    <main className="server-ui server-login">
      <form onSubmit={login}>
        <img width="48" height="48" src={mark} alt="TaskMind" />
        <h1>登录 TaskMind 服务器</h1>
        <p>使用服务器账号进入自己的工作区。</p>
        <label>服务器地址
          <span className="server-origin">
            <Server size={16} />
            <input
              required type="url" autoComplete="off" value={url} disabled={pending}
              placeholder="https://server.example" onChange={e => setUrl(e.target.value)}
            />
          </span>
        </label>
        <label>账号
          <input required autoComplete="username" value={username} disabled={pending}
            onChange={e => setUsername(e.target.value)} maxLength={64} />
        </label>
        <label>密码
          <input required type="password" autoComplete="current-password" ref={password}
            disabled={pending} maxLength={1024} />
        </label>
        {message && <p role="alert">{message}</p>}
        <button type="submit" className="server-primary" disabled={pending}>
          {pending ? '请稍候…' : '登录'} <ArrowRight size={16} />
        </button>
        <small><LockKeyhole size={13} /> 远程服务器需要 HTTPS 连接</small>
      </form>
    </main>
  )
}

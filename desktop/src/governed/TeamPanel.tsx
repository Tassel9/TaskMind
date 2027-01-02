import { useRef, useState, type FormEvent } from 'react'

import { Confirm, usePanel, type Controls } from './Operations'
import { dateLabel, roles, statusText, type Account, type Member, type Role, type Team, type TeamLog } from './types'

interface Props extends Controls {
  team?: Team
  teams: Team[]
  account: Account
  choose: (team: Team) => void
}

function TeamDirectory({ teams, enabled, choose, write }: Props) {
  const [org, setOrg] = useState('')
  const organizations = new Map(teams.map(t => [t.organization_id, t.organization]))
  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const data = new FormData(form)
    const organization = String(data.get('organization') ?? '').trim()
    const result = await write('team.create', {
      name: String(data.get('name')).trim(),
      ...(org ? { organization_id: org } : organization ? { organization } : {}),
      quota: Number(data.get('quota')),
    }) as { team: Team } | undefined
    if (result) {
      form.reset()
      setOrg('')
      choose(result.team)
    }
  }
  return <article className="server-admin">
    <h1>团队管理</h1>
    <p>选择团队后可使用共享任务和交付物。个人偏好与设备授权保留在私有工作区。</p>
    {teams.map(t => <section key={t.workspace_id}>
      <div className="server-row"><h2>{t.organization} · {t.name}</h2>
        <button disabled={!enabled} onClick={() => choose(t)}>进入团队</button></div>
      <small>{roles[t.role]} · 今日已提交 {t.used} / {t.quota} · {t.workspace_id}</small>
    </section>)}
    <section>
      <h2>创建团队</h2>
      <form onSubmit={create} className="server-form">
        <label>团队名称<input required name="name" maxLength={64} /></label>
        <label>每日提交上限<input type="number" required name="quota" defaultValue={1000} min={0} max={2147483647} /></label>
        {!!organizations.size && <label>所属组织<select value={org} onChange={e => setOrg(e.target.value)}>
          <option value="">新建组织</option>
          {[...organizations].map(([id, name]) => <option key={id} value={id}>{name} · {id.slice(0, 8)}</option>)}
        </select></label>}
        {!org && <label>新组织名称<input name="organization" placeholder="默认与团队同名" maxLength={64} /></label>}
        <button className="server-primary" disabled={!enabled}>创建并进入</button>
      </form>
      <small>已有组织由组织创建者添加团队。每日额度按 UTC 日期计算。</small>
    </section>
  </article>
}

type Managed = Props & { team: Team }

function RolePicker({ owner, value, change }: { owner: boolean; value: Role; change: (role: Role) => void }) {
  return <select aria-label="成员角色" value={value} onChange={e => change(e.target.value as Role)}>
    {(['viewer', 'runner', 'approver', 'admin'] as const).map(role =>
      (owner || role !== 'admin') && <option key={role} value={role}>{roles[role]}</option>)}
  </select>
}

function Members(props: Managed) {
  const { data, fallback } = usePanel<{ members: Member[] }>(props, 'team.members')
  const input = useRef<HTMLInputElement>(null)
  const [username, setUsername] = useState('')
  const [role, setRole] = useState<Role>('viewer')
  const owner = props.team.role === 'owner'
  const target = data?.members.find(m => m.username.toLowerCase() === username.trim().toLowerCase())
  function editable(m: Member) {
    return m.user_id !== props.account.user_id && !m.is_service && m.role !== 'owner' && (owner || m.role !== 'admin')
  }

  return <>
    <section>
      <h2>成员与权限</h2>
      <p>所有成员都能查看团队任务。执行者提交任务，审批人决定是否发布，管理员管理成员和服务身份。所有者拥有全部权限。</p>
      <form className="server-form" onSubmit={async e => {
        e.preventDefault()
        if (await props.write('team.set_member', { username: username.trim(), role })) {
          setUsername('')
          setRole('viewer')
        }
      }}>
        <label>成员账号<input ref={input} required maxLength={64} value={username} onChange={e => setUsername(e.target.value)} /></label>
        <label>角色<RolePicker owner={owner} value={role} change={setRole} /></label>
        <button disabled={!props.enabled || !data || !username.trim() ||
          (!!target && (!editable(target) || target.disabled || target.role === role))}>
          {target ? '更改角色' : '添加成员'}
        </button>
      </form>
    </section>
    {!data ? fallback : data.members.filter(m => !m.is_service).map(m => <section key={m.user_id}>
      <div className="server-row"><h2>{m.username}</h2><strong>{roles[m.role]}{m.disabled && ' · 已停用'}</strong></div>
      {editable(m) && <div className="server-row">
        {!m.disabled && <button disabled={!props.enabled} onClick={() => {
          setUsername(m.username)
          setRole(m.role)
          input.current?.focus()
        }}>编辑角色</button>}
        <Confirm enabled={props.enabled} label="移除成员"
          run={() => props.write('team.remove', { username: m.username })} />
        {owner && !m.disabled && <Confirm enabled={props.enabled} label="移交所有权"
          warning={'所有者将变为 ' + m.username + '，你的角色将变为管理员。'}
          run={() => props.write('team.transfer', { username: m.username })} />}
      </div>}
    </section>)}
  </>
}

interface Secret { username: string; token: string; expires_at: number; workspace_id: string }

function Services(props: Managed) {
  const [secret, setSecret] = useState<Secret>()
  const { data, fallback } = usePanel<{ members: Member[] }>(props, 'team.members')
  return <>
    <section>
      <h2>服务身份</h2>
      <p>为自动任务签发团队执行者凭据。请妥善保管令牌，离开本页后无法再次查看。</p>
      {secret ? <div className="server-secret">
        <strong>{secret.username} · {dateLabel(secret.expires_at)} 到期</strong>
        <label>一次性显示的令牌<input readOnly autoComplete="off" value={secret.token} onFocus={e => e.target.select()} /></label>
        <button onClick={() => setSecret(undefined)}>已保存，隐藏令牌</button>
      </div> : <form className="server-form" onSubmit={async e => {
        e.preventDefault()
        const form = new FormData(e.currentTarget)
        const reply = await props.write('team.service_create', {
          name: String(form.get('name')).trim(), ttl_seconds: Number(form.get('minutes')) * 60,
        }) as Secret | undefined
        if (reply?.workspace_id === props.team.workspace_id) setSecret(reply)
      }}>
        <label>服务名称<input name="name" required maxLength={48} /></label>
        <label>有效期（分钟）<input name="minutes" type="number" required defaultValue={1440} min={1} max={43200} /></label>
        <button disabled={!props.enabled}>创建服务身份</button>
      </form>}
    </section>
    {!data ? fallback : data.members.filter(m => m.is_service).map(m => <section key={m.user_id}>
      <div className="server-row"><h2>{m.username}</h2>
        <Confirm enabled={props.enabled} label="撤销服务身份" run={async () => {
          if (await props.write('team.service_revoke', { username: m.username })) {
            if (secret?.username === m.username) setSecret(undefined)
          }
        }} /></div>
      <small>{m.disabled ? '已失效' : m.expires_at && dateLabel(m.expires_at) + ' 到期'}</small>
    </section>)}
  </>
}

const actions: Record<string, string> = {
  'team.create': '创建团队', 'team.set_member': '设置成员角色', 'team.remove': '移除成员',
  'team.transfer': '移交所有权', 'team.transfer_job': '移交任务', 'team.quota': '更新额度',
  'team.service_create': '创建服务身份', 'team.service_revoke': '撤销服务身份',
}

function Audit(props: Managed) {
  const { data, fallback } = usePanel<TeamLog>(props, 'team.audit')
  if (!data) return fallback
  return <>
    <section>
      <h2>今日用量 · {data.used} / {data.quota}</h2>
      <p>按 UTC 日期统计，移交任务后仍计入原提交人的用量。</p>
      {props.team.role === 'owner' &&
        <form key={data.quota} className="server-form" onSubmit={event => {
          event.preventDefault()
          const quota = Number(new FormData(event.currentTarget).get('quota'))
          void props.write('team.quota', { quota })
        }}>
          <label>每日提交上限<input name="quota" type="number" required min={0} max={2147483647} defaultValue={data.quota} /></label>
          <button disabled={!props.enabled}>更新额度</button>
        </form>}
      {data.usage.map(entry => <div className="server-row" key={entry.user_id + entry.status}>
        <strong>{entry.username}</strong><small>{statusText[entry.status]} · {entry.jobs} 个任务 · {entry.tokens} Token</small>
      </div>)}
    </section>
    <section><h2>近期审计记录</h2></section>
    {data.events.map((event, i) => <section key={i}>
      <div className="server-row"><strong>{actions[event.action] ?? event.action}</strong>
        <small>{dateLabel(event.created_at)} · {event.action}</small></div>
      <small>{event.actor} → {event.target} {event.detail}</small>
    </section>)}
  </>
}

const views = { members: Members, services: Services, audit: Audit }
const titles = { members: '成员', services: '服务身份', audit: '额度与审计' }

export default function TeamPanel(props: Props) {
  const [tab, setTab] = useState<keyof typeof views>('members')
  const { team } = props
  if (!team) return <TeamDirectory {...props} />
  const View = views[tab]
  return <article className="server-admin">
    <h1>{team.organization} · {team.name}</h1>
    <p>{roles[team.role]} · 工作区 {team.workspace_id}</p>
    {team.role === 'owner' || team.role === 'admin' ? <>
      <div className="server-row">
        {(Object.keys(views) as (keyof typeof views)[]).map(key =>
          <button key={key} disabled={!props.enabled && tab !== key} aria-pressed={key === tab}
            onClick={() => setTab(key)}>{titles[key]}</button>)}
      </div>
      <View {...props} team={team} />
    </> : <p>团队成员、服务身份和用量记录由所有者与管理员管理。</p>}
  </article>
}

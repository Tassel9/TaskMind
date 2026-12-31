import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useCallback, useEffect, useState } from 'react'

import {
  canBindQQMail, disconnectConnection, isMailProvider, listConnections, observeResource, revokeGrant, startConnection,
  type Connection, type ConnectionProvider, type Grant, type ProviderId,
} from '../api/connections'
import { toast } from '../stores/toasts'
import { ConfirmDialog } from './ConfirmDialog'
import ConnectionGrantForm from './ConnectionGrantForm'
import { Icon } from './Icon'
import { GrantMandates } from './MandatePanel'
import { ErrorState, LoadingState } from './PageStates'
import QQMailSetup from './QQMailSetup'
import { Button } from './ui'
import './ConnectionsSettings.css'

const listKey = ['connections']
const startKey = ['connections', 'start']
const qqSetup = 'qq-setup'
// RPC 连接本机 Host。断网时仍要能核对工作区、撤销授权，禁止恢复联网后自动重放。
const localRpc = { networkMode: 'always', retry: false, gcTime: 0 } as const
const statusLabel = {
  connected: '已连接', reauth: '需要重新授权', cleanup_required: '凭据待清理', unavailable: '暂时不可用',
}
const resultLabel = {
  workspace: { satisfied: '文件已就绪', unsatisfied: '文件未就绪', unknown: '待核实' },
  mail: { satisfied: '查到回复', unsatisfied: '未查见回复', unknown: '待核实' },
}
const sourceText = {
  workspace: {
    description: '核对指定文件是否存在、大小和修改时间。只读取文件属性。',
    button: '连接工作区',
    title: '连接当前工作区？',
    message: '连接会绑定当前工作区。接下来请指定相对路径和授权期限，核对时只读取该文件的属性。',
  },
  gmail: {
    description: '通过邮件头核对原会话里的直接回复。无需读取正文，不能代发邮件。',
    button: '连接 Gmail',
    title: '连接 Gmail？',
    message: '请在系统浏览器中选择账号。Google 会授予整个邮箱的元数据读取权限。TaskMind 在你确认选信后临时列出最多 10 封近期邮件，后续只核对获授权的会话。',
  },
  qqmail: {
    description: '从收件箱选择近期来信，在「已发送」中核对你的直接回复。只读邮件头，不读取正文或附件，不发信。',
    button: '连接 QQ 邮箱',
    title: '连接 QQ 邮箱？',
    message: 'TaskMind 将使用 Windows 凭据管理器中保存的授权码，通过 IMAP 连接 QQ 邮箱。授权码的权限由 QQ 邮箱决定，TaskMind 以只读方式访问。你同意后才会列出收件箱最近最多 10 封来信，核对结果仅覆盖「已发送」中的可见记录。',
  },
}

function timestamp(value: string): string {
  return new Date(value).toLocaleString('zh-CN', { hour12: false })
}

function useRefresh(): () => Promise<void> {
  const client = useQueryClient()
  return useCallback(() => client.invalidateQueries({ queryKey: listKey }), [client])
}

export default function ConnectionsSettings(): React.JSX.Element {
  const [editing, setEditing] = useState<string | null>(null)
  const [confirm, setConfirm] = useState<ProviderId | null>(null)
  const refresh = useRefresh()
  const overview = useQuery({
    ...localRpc, queryKey: listKey, queryFn: listConnections,
  })
  const connecting = useIsMutating({ mutationKey: startKey }) > 0
  const start = useMutation({
    ...localRpc,
    mutationKey: startKey,
    mutationFn: startConnection,
    onSuccess: () => toast.success('连接已建立，可以选择要核对的对象了。'),
    onSettled: refresh,
  })

  if (overview.isPending) return <LoadingState label="正在读取连接…" />
  if (overview.isError) return (
    <ErrorState message="无法读取连接" hint={overview.error.message} onRetry={() => void overview.refetch()} />
  )

  return (
    <div className="connections">
      <header className="connections__row">
        <div>
          <h2>个人连接</h2>
          <p>先连接来源，再指定文件或邮件。这里的核对由本机执行，结果不会发给模型。</p>
        </div>
        <Button disabled={overview.isFetching} onClick={() => void overview.refetch()}>
          {overview.isFetching ? '正在刷新…' : '刷新列表'}
        </Button>
      </header>
      {connecting && <p role="status">{start.variables === 'gmail'
        ? '正在连接 Gmail，请在系统浏览器中完成授权。' : '正在建立连接…'}</p>}
      {start.isError && <p role="alert">{start.error.message}</p>}
      {overview.data.providers.map(provider => {
        const accounts = overview.data.connections.filter(c => c.provider === provider.id)
        const source = sourceText[provider.id]
        const setup = provider.id === 'qqmail' && provider.needs_setup && accounts.length === 0
        const unavailable = setup && !canBindQQMail()
          ? '请在本机 TaskMind 客户端连接 QQ 邮箱。' : provider.unavailable_reason
        const configuring = setup && !unavailable && editing === qqSetup
        return (
          <section key={provider.id} className="connections__provider" aria-label={provider.name}>
            <header className="connections__row">
              <div className="connections__source">
                <Icon name={isMailProvider(provider.id) ? 'mail' : 'file'} size={20} />
                <div>
                  <h3>{provider.name}</h3>
                  <p>{source.description}</p>
                </div>
              </div>
              {!configuring && (provider.id === 'gmail' || accounts.length === 0) && (
                <Button disabled={connecting || !!unavailable}
                  onClick={() => {
                    if (setup) setEditing(qqSetup)
                    else { setEditing(null); setConfirm(provider.id) }
                  }}>
                  <Icon name="plus" size={14} />
                  {accounts.length ? '添加 Gmail 账号' : source.button}
                </Button>
              )}
            </header>
            {configuring && <QQMailSetup onClose={() => setEditing(null)} onSettled={connected => {
              if (connected) {
                setEditing(current => current === qqSetup ? null : current)
                toast.success('QQ 邮箱已连接，可以选择要核对的来信了。')
              }
              void refresh()
            }} />}
            {unavailable && (
              <div className="connections__notice">
                <Icon name="alert" size={16} />
                <p>{unavailable}</p>
              </div>
            )}
            {accounts.map(connection => (
              <Account key={connection.id} connection={connection} provider={provider}
                editing={editing === connection.id} onEdit={id => setEditing(current =>
                  id ?? (current === connection.id ? null : current))} />
            ))}
          </section>
        )
      })}
      <ConfirmDialog open={!!confirm} tone="primary"
        title={confirm ? sourceText[confirm].title : ''}
        message={confirm && sourceText[confirm].message}
        confirmLabel={confirm === 'gmail' ? '前往 Google 授权' : '确认连接'}
        onCancel={() => setConfirm(null)}
        onConfirm={() => {
          if (confirm && !connecting) start.mutate(confirm)
          setConfirm(null)
        }} />
    </div>
  )
}

function Account({ connection, provider, editing, onEdit }: {
  connection: Connection
  provider: ConnectionProvider
  editing: boolean
  onEdit: (id: string | null) => void
}): React.JSX.Element {
  const [remove, setRemove] = useState(false)
  const refresh = useRefresh()
  const disconnect = useMutation({
    ...localRpc,
    mutationFn: disconnectConnection,
    onSuccess: () => toast.info('已断开本机连接。'),
    onSettled: refresh,
  })
  const mail = isMailProvider(connection.provider)
  const cleanup = connection.status === 'cleanup_required'
  const usable = connection.status === 'connected' && !provider.unavailable_reason && !disconnect.isPending
  const stopLabel = cleanup ? '重试清理' : '断开连接'
  return (
    <article className="connections__account" aria-label={connection.account}>
      <div className="connections__row">
        <div>
          <strong><bdi>{connection.account}</bdi></strong>
          <span className="connections__status">{statusLabel[connection.status]}</span>
          <p>{connection.last_checked_at ? '上次成功核对 ' + timestamp(connection.last_checked_at) : '尚无成功核对记录'}
            {' · '}{connection.grants.length} 项授权</p>
        </div>
        <div className="connections__actions">
          {usable && !editing && (
            <Button variant="primary" onClick={() => onEdit(connection.id)}>
              {mail ? '选择邮件' : '指定文件'}
            </Button>
          )}
          <Button variant="ghost" disabled={disconnect.isPending} onClick={() => { onEdit(null); setRemove(true) }}>
            {disconnect.isPending ? '处理中…' : stopLabel}
          </Button>
        </div>
      </div>
      {connection.status === 'reauth' && <p>{!mail && '工作区已更换。'}请先断开，{connection.provider === 'qqmail' && '重新配置授权码后'}再连接并选择对象。旧授权不会继承。</p>}
      {connection.status === 'unavailable' && <p>{mail ? '邮箱暂时无法访问，请稍后刷新列表。' : '工作区暂时无法访问。目录恢复后请刷新列表。'}</p>}
      {cleanup && <p>本机凭据清理未完成。请重试清理后再连接。</p>}
      {disconnect.isError && <p role="alert">{disconnect.error.message}</p>}
      {usable && editing && (
        <ConnectionGrantForm connection={connection} onCancel={() => onEdit(null)} onFailure={() => void refresh()}
          onSaved={() => { onEdit(null); void refresh() }} />
      )}
      {connection.grants.map(grant => (
        <GrantRow key={grant.id} grant={grant} provider={connection.provider} usable={usable} />
      ))}
      <ConfirmDialog open={remove} title={stopLabel + '？'}
        message={<>
          <bdi>{connection.account}</bdi> 的 {connection.grants.length} 项授权将失效。
          {connection.provider === 'gmail' && '如需撤销 Google 侧的应用权限，请另行前往 Google 账号管理。'}
          {connection.provider === 'qqmail' && 'TaskMind 会删除本机保存的连接凭据。如需让授权码失效，请在 QQ 邮箱设置中撤销。'}
        </>}
        confirmLabel={cleanup ? '确认清理' : '确认断开'} onCancel={() => setRemove(false)}
        onConfirm={() => { setRemove(false); disconnect.mutate(connection.id) }} />
    </article>
  )
}

function GrantRow({ grant, provider, usable }: {
  grant: Grant
  provider: ProviderId
  usable: boolean
}): React.JSX.Element {
  const refresh = useRefresh()
  const [confirm, setConfirm] = useState(false)
  const [now, setNow] = useState(Date.now)
  const expiry = Date.parse(grant.expires_at)
  const expired = !(expiry > now)
  useEffect(() => {
    if (expired) return
    // 授权最长 30 天，可能超出浏览器单次定时器上限。
    const timer = window.setTimeout(() => {
      setNow(Date.now())
      if (Date.now() >= expiry) void refresh()
    }, Math.min(expiry - Date.now(), 2_000_000_000))
    return () => window.clearTimeout(timer)
  }, [expired, expiry, now, refresh])
  const check = useMutation({ ...localRpc, mutationFn: observeResource, onSettled: refresh })
  const revoke = useMutation({ ...localRpc, mutationFn: revokeGrant, onSettled: refresh })
  const latest = grant.latest
  const mail = isMailProvider(provider)
  return (
    <section className="connections__grant" aria-label={grant.label}>
      <div className="connections__row">
        <div>
          <strong><bdi>{grant.label}</bdi></strong>
          <p>{expired ? '已过期' : grant.background ? '允许后台核对' : '仅手动核对'}
            {' · '}{timestamp(grant.expires_at)} 到期</p>
        </div>
        <div className="connections__actions">
          <Button disabled={!usable || expired || check.isPending || revoke.isPending}
            onClick={() => check.mutate(grant.id)}>{check.isPending ? '核对中…' : '立即核对'}</Button>
          <Button variant="ghost" disabled={revoke.isPending} onClick={() => setConfirm(true)}>撤销授权</Button>
        </div>
      </div>
      <div aria-live="polite">
        {latest && !expired && !revoke.isPending && (
          <div className="connections__result">
            <Icon name={latest.status === 'satisfied' ? 'check' : latest.status === 'unknown' ? 'alert' : 'activity'} />
            <div>
              <strong>{resultLabel[mail ? 'mail' : 'workspace'][latest.status]}</strong> · {latest.reason}
              <p>核对于 {timestamp(latest.observed_at)}
                {latest.size_bytes != null && ' · ' + latest.size_bytes.toLocaleString('zh-CN') + ' 字节'}
                {latest.source_at && (mail ? ' · 发出于 ' : ' · 修改于 ') + timestamp(latest.source_at)}
              </p>
            </div>
          </div>
        )}
        {check.isError && !revoke.isPending && <p role="alert">本次核对失败。{check.error.message}</p>}
        {revoke.isError && <p role="alert">{revoke.error.message}</p>}
      </div>
      {grant.background && !expired && <GrantMandates grant={grant} provider={provider}
        usable={usable && !revoke.isPending} />}
      <ConfirmDialog open={confirm} title="撤销这项授权？" confirmLabel="确认撤销"
        message={<><bdi>{grant.label}</bdi> 将停止核对，其他授权仍然有效。</>}
        onCancel={() => setConfirm(false)}
        onConfirm={() => { setConfirm(false); revoke.mutate(grant.id) }} />
    </section>
  )
}

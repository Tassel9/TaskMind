import { useEffect, useState } from 'react'

import { dateLabel, type Bridge, type Cluster, type Grant, type Write } from './types'

export interface Controls {
  bridge: Bridge
  expired: (reason: unknown) => boolean
  enabled: boolean
  snapshot: number
  write: Write
}

export function Confirm({ label, enabled, run, warning }: {
  label: string; enabled: boolean; run: () => void; warning?: string
}) {
  const [armed, setArmed] = useState(false)
  return armed ? <>
    {warning && <small role="alert">{warning}</small>}
    <button disabled={!enabled} onClick={() => { setArmed(false); run() }}>确认{label}</button>
    <button onClick={() => setArmed(false)}>取消</button>
  </> : <button disabled={!enabled} onClick={() => setArmed(true)}>{label}</button>
}

// Management requests run only while the relevant view is visible.
export function usePanel<T>({ bridge, snapshot, expired }: Controls, method: string, grantId?: string) {
  const [data, setData] = useState<T>()
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    let active = true
    bridge.rpc(method, grantId ? { grant_id: grantId } : {}).then(value => {
      if (!active) return
      setData(value as T)
      setFailed(false)
    }, error => {
      if (!active || expired(error)) return
      setData(undefined)
      setFailed(true)
    })
    return () => { active = false }
  }, [bridge, snapshot, expired, method, grantId])
  const fallback = failed ? <p role="alert">暂时无法读取，请刷新并核对访问权限。</p> : <p>正在读取…</p>
  return { data, fallback }
}

const states: Record<string, string> = {
  available: '可用', waiting: '等待设备', delivered: '已送达',
  denied: '设备已拒绝', revoked: '授权已撤销', expired: '已过期',
}

function Receipt({ grant: g }: { grant: Grant }) {
  return <div className="server-receipt">
    {g.job_id && <small>任务 {g.job_id}</small>}
    {g.artifact_id && <small>交付物 {g.artifact_id}</small>}
    {g.state === 'waiting' && g.deadline && <small>设备响应截止 {dateLabel(g.deadline)}</small>}
    {g.denial && <small>{g.denial === 'declined' ? '设备端已拒绝' : g.denial === 'changed' ? '文件版本已变化' : '设备端文件不可用'}</small>}
    {g.receipt && <>
      <small>收到回执 {dateLabel(g.receipt.received_at)} · {g.receipt.request_id}</small>
      <small>SHA-256 {g.receipt.sha256}</small>
    </>}
  </div>
}

function GrantHistory(props: Controls & { id: string }) {
  const { data, fallback } = usePanel<{ requests: Grant[] }>(props, 'device.history', props.id)
  if (!data) return fallback
  return data.requests.length ? <ol>{data.requests.map((g, i) =>
    <li key={g.receipt?.request_id ?? i}>{states[g.state] ?? g.state}<Receipt grant={g} /></li>)}</ol>
    : <p>暂无请求。</p>
}

export function DevicePanel(props: Controls & { grants: Grant[] }) {
  const [expanded, setExpanded] = useState<string>()
  return <article className="server-admin">
    <h1>设备授权</h1>
    <p>在目标设备上用 TaskMind 设备命令行选择文件并授权。读取授权可用于新建任务，保存授权可用于已交付的文件。</p>
    {!props.grants.length && <p>暂无设备授权。</p>}
    {props.grants.map(g => <section key={g.grant_id}>
      <div className="server-row"><h2>{g.device_name} · {g.label}</h2>
        <strong>{states[g.state] ?? g.state}</strong></div>
      <small>{g.operation === 'save' ? '保存新文件' : '读取文件'} · {g.mode === 'until'
        ? '有效期内可重复读取同一版本' : '单次授权'} · {dateLabel(g.expires_at)} 到期</small>
      <div className="server-receipt"><small>授权编号 {g.grant_id}</small>
        {g.version && <small>版本 {g.version}</small>}</div>
      <Receipt grant={g} />
      <div className="server-row">
        <button aria-expanded={expanded === g.grant_id}
          onClick={() => setExpanded(expanded === g.grant_id ? undefined : g.grant_id)}>
          {expanded === g.grant_id ? '收起记录' : '请求记录'}
        </button>
        {['available', 'waiting'].includes(g.state) &&
          <Confirm enabled={props.enabled} label="撤销授权"
            run={() => props.write('device.revoke', { grant_id: g.grant_id })} />}
      </div>
      {expanded === g.grant_id && <GrantHistory {...props} id={g.grant_id} />}
    </section>)}
  </article>
}

const workerStates = { online: '在线', offline: '离线', draining: '暂停接单', disabled: '已停用' }

export function WorkerPanel(props: Controls) {
  const { data, fallback } = usePanel<Cluster>(props, 'cluster.status')
  if (!data) return fallback
  return <article className="server-admin">
    <h1>执行节点</h1>
    <p>{data.external ? '独立 Worker 执行任务' : '服务器进程内执行任务'} · {data.storage === 'sqlite' ? 'SQLite' : 'PostgreSQL'}</p>
    <div className="server-stats">
      <div><small>排队</small><strong>{data.queued}</strong></div>
      <div><small>执行中</small><strong>{data.running}</strong></div>
      <div><small>待核实</small><strong>{data.review}</strong></div>
      <div><small>已交付</small><strong>{data.completed}</strong></div>
    </div>
    <p>暂停接单后，节点可继续完成已领取的任务。</p>
    {!data.workers.length && <p>暂无已注册节点。</p>}
    {data.workers.map(w => <section key={w.id}>
      <div className="server-row"><h2>{w.id}</h2><strong>{workerStates[w.state]}</strong></div>
      <small>占用 {w.running} / {w.capacity} · {w.version || '未报告版本'} · {w.last_seen
        ? '最近心跳 ' + dateLabel(w.last_seen) : '尚未连接'}</small>
      {w.state !== 'disabled' && <div className="server-row">
        {w.state === 'draining'
          ? <button disabled={!props.enabled} onClick={() => props.write('cluster.resume', { worker_id: w.id })}>恢复接单</button>
          : <Confirm enabled={props.enabled} label="暂停接单"
              run={() => props.write('cluster.drain', { worker_id: w.id })} />}
        <Confirm enabled={props.enabled} label="停用节点"
          warning={'停用后 ' + w.id + ' 的凭据和任务租约将失效。重新注册需使用新的节点编号。'}
          run={() => props.write('cluster.disable', { worker_id: w.id })} />
      </div>}
    </section>)}
  </article>
}

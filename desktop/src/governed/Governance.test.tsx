// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import ServerApp from './ServerApp'
import type { Bridge, Grant, Job, Role, Team } from './types'

afterEach(cleanup)

const alpha = 'a'.repeat(32)
const beta = 'b'.repeat(32)
const artifact = 'c'.repeat(32)
const job: Job = {
  id: '1'.repeat(32), title: '团队任务', description: '任务说明', status: 'pending',
  run_at: 1700000000, created_at: 1700000000, version: 'v1', draft: '团队草稿', user_id: 'other',
  filename: null, grant_id: null, artifact_id: null, error: null, expires_at: 1893456000,
}
function team(workspace_id: string, role: Role): Team {
  return { workspace_id, role, name: '研发组', organization_id: 'org', organization: '产品', quota: 40, used: 3 }
}
const button = (name: string) => screen.getByRole('button', { name }) as HTMLButtonElement
const click = (name: string) => fireEvent.click(button(name))
const fill = (name: string | RegExp, value: string) =>
  fireEvent.change(screen.getByLabelText(name), { target: { value } })
const switchTo = (id: string) => fill('切换工作区', id)

async function mount(teams: Team[] = [], admin = false) {
  const state = {
    teams,
    grants: [] as Grant[],
    job: undefined as Job | undefined,
    intercept: undefined as ((...args: Parameters<Bridge['rpc']>) => unknown) | undefined,
  }
  const rpc = vi.fn<Bridge['rpc']>(async (method, params, scope) => {
    const answer = state.intercept?.(method, params, scope)
    if (answer !== undefined) return answer
    switch (method) {
      case 'team.list': return { teams: state.teams }
      case 'job.events': return { events: [], cursor: params.after, more: false }
      case 'job.list': return { jobs: state.job ? [state.job] : [] }
      case 'job.get': return { job: { ...state.job } }
      case 'agent.list': return { agents: [{ id: 'writer', version: 'v1' }] }
      case 'device.list': return { grants: state.grants }
      case 'team.members': return { members: [] }
      default: throw Error('unexpected call ' + method)
    }
  })
  const bridge: Bridge = {
    rpc, url: 'https://test.example',
    login: async () => ({ username: 'demo', user_id: 'user', workspace_id: 'private-id', is_admin: admin }),
    logout: vi.fn(async () => {}),
    download: vi.fn(async () => true),
  }
  render(<ServerApp bridge={bridge} />)
  fill('账号', 'demo')
  fill('密码', 'test-only')
  click('登录')
  await screen.findByText('已连接')
  return { state, rpc, bridge }
}

it('补读多页后再取快照，断线不推进游标，自动恢复不重复提交', async () => {
  const { state, rpc } = await mount()
  rpc.mockClear()
  let offline = true
  state.intercept = (method, params) => {
    if (method === 'job.events') {
      if (params.after === 0) return { events: [{ seq: 3 }], cursor: 3, more: true }
      return { events: [{ seq: 7 }], cursor: 7, more: false }
    }
    if (offline && method === 'job.list') throw Error('网络不可用')
  }
  fill('任务名称', '本机草稿')
  click('刷新任务')
  await screen.findByText(/连接中断/)
  offline = false
  state.job = job
  fireEvent(window, new Event('online'))
  await screen.findByText(job.title)
  click('刷新任务')
  await waitFor(() => expect(button('刷新任务').disabled).toBe(false))
  expect(rpc.mock.calls.filter(([m]) => m === 'job.events').map(([, p]) => p.after))
    .toEqual([0, 3, 0, 3, 7])
  expect(rpc.mock.calls.filter(([m]) => m === 'job.submit')).toEqual([])
  expect(screen.getByDisplayValue('本机草稿')).toBeTruthy()
})

it('同名团队切换须确认丢弃草稿，旧请求不覆盖新空间，撤权自动回到个人空间', async () => {
  const { state, rpc, bridge } = await mount([team(alpha, 'owner'), team(beta, 'viewer')], true)
  fill('任务名称', '个人内容')
  switchTo(alpha)
  expect(screen.getByDisplayValue('个人内容')).toBeTruthy()
  click('取消')
  switchTo(alpha)
  rpc.mockClear()
  let finish!: (v: unknown) => void
  state.intercept = (method, _, scope) => {
    if (method === 'job.list' && scope === alpha) return new Promise(resolve => { finish = resolve })
    if (method === 'job.list' && scope === beta) return { jobs: [job] }
  }
  click('丢弃草稿并切换')
  await waitFor(() => expect(finish).toBeTypeOf('function'))
  switchTo(beta)
  await screen.findByText(job.title)
  await act(async () => finish({ jobs: [{ ...job, title: '过期数据' }] }))
  expect(screen.queryByText('过期数据')).toBeNull()
  expect(screen.queryByDisplayValue('个人内容')).toBeNull()
  for (const name of ['新建任务', '设备授权', '执行节点', '写作偏好']) expect(screen.queryByText(name)).toBeNull()
  expect(rpc.mock.calls.some(([m]) => m.startsWith('device.') || m.startsWith('writer.'))).toBe(false)
  expect(rpc).toHaveBeenCalledWith('job.events', { after: 0, limit: 200 }, beta)
  state.intercept = (method, _, scope) => {
    if (method === 'job.events' && scope === beta) throw Error('团队访问已失效。')
  }
  click('刷新任务')
  await screen.findByText(/已返回私有工作区/)
  await screen.findByText('写作偏好')
  expect(screen.queryByText(job.title)).toBeNull()
  expect(bridge.logout).not.toHaveBeenCalled()
})

it('审批员可审其他成员的任务，跨团队记录不展示，下载沿用团队编号', async () => {
  const { state, rpc, bridge } = await mount([team(alpha, 'approver')])
  state.job = job
  let recordScope = beta
  state.intercept = method => {
    if (method === 'job.audit') return {
      job_id: job.id, user_id: job.user_id, workspace_id: recordScope, version: job.version,
      input_digest: '合成摘要', events: [], tokens: null,
    }
    if (method === 'job.decide') {
      state.job = { ...job, status: 'completed', artifact_id: artifact }
      return { job: state.job }
    }
  }
  switchTo(alpha)
  fireEvent.click(await screen.findByText(job.title))
  await screen.findByText(job.draft!)
  click('执行记录')
  await screen.findByText(/执行记录暂时不可用/)
  expect(screen.queryByText('合成摘要')).toBeNull()
  recordScope = alpha
  click('刷新任务')
  await screen.findByText('合成摘要')
  click('批准并发布')
  fireEvent.click(await screen.findByRole('button', { name: '下载交付物' }))
  await screen.findByText('交付物已保存。')
  expect(rpc).toHaveBeenCalledWith('job.decide', expect.objectContaining({ job_id: job.id }), alpha)
  expect(bridge.download).toHaveBeenCalledWith(artifact, alpha)
})

it('团队授权按角色更新，登录过期后团队草稿不会还原到私有空间', async () => {
  const { state, rpc } = await mount([team(alpha, 'runner')])
  switchTo(alpha)
  await screen.findByText(/团队成员可查看/)
  expect(screen.queryByText('写作偏好')).toBeNull()
  expect(screen.queryByText('设备文件')).toBeNull()
  fill('任务名称', '待提交团队内容')
  state.teams = [team(alpha, 'admin')]
  click('刷新任务')
  await screen.findByText(/当前角色为管理员/)
  expect(screen.queryByText('提交任务')).toBeNull()
  state.intercept = method => { if (method === 'job.events') throw Error('登录已失效') }
  click('刷新任务')
  await screen.findByRole('button', { name: '登录' })
  state.intercept = undefined
  fill('密码', 'test-only')
  click('登录')
  await screen.findByText('写作偏好')
  expect(screen.queryByDisplayValue('待提交团队内容')).toBeNull()
  expect(rpc.mock.calls.some(([m]) => m === 'job.submit')).toBe(false)
})

it('管理员维护成员与服务身份，关闭令牌后切换面板不再显示', async () => {
  const { state, rpc } = await mount([team(alpha, 'admin')])
  state.intercept = method => {
    if (method === 'team.set_member') return { ok: true }
    if (method === 'team.service_create') return {
      username: 'task', token: 'synthetic-value', workspace_id: alpha, expires_at: 1900000000,
    }
    if (method === 'team.audit') return {
      events: [{ actor: 'demo', action: 'team.set_member', target: 'person', detail: 'viewer', created_at: 1700000000 }],
      usage: [{ user_id: 'x', username: 'person', status: 'queued', jobs: 2, tokens: 80 }], quota: 8, used: 2,
    }
  }
  switchTo(alpha)
  await screen.findByText(/当前角色为管理员/)
  click('团队管理')
  fill('成员账号', 'person')
  expect(screen.queryByRole('option', { name: '管理员' })).toBeNull()
  await waitFor(() => expect(button('添加成员').disabled).toBe(false))
  click('添加成员')
  await screen.findByText('操作已完成。')
  expect(rpc).toHaveBeenCalledWith('team.set_member', { username: 'person', role: 'viewer' }, alpha)
  click('服务身份')
  fill('服务名称', 'bot')
  fill(/有效期/, '30')
  click('创建服务身份')
  await screen.findByDisplayValue('synthetic-value')
  expect(rpc).toHaveBeenCalledWith('team.service_create', { name: 'bot', ttl_seconds: 1800 }, alpha)
  click('已保存，隐藏令牌')
  click('额度与审计')
  await screen.findByText('设置成员角色')
  expect(screen.getByText(/80 Token/)).toBeTruthy()
  expect(screen.queryByText('更新额度')).toBeNull()
  click('服务身份')
  expect(screen.queryByDisplayValue('synthetic-value')).toBeNull()
  expect(JSON.stringify(rpc.mock.calls)).not.toContain('synthetic-value')
})

it('限期设备可核验旧回执，单次保存需确认，设备路径不参与传输', async () => {
  const { state, rpc } = await mount()
  const source: Grant = {
    device_name: '笔记本', label: '报告', operation: 'read', grant_id: 'read-id', mode: 'until',
    state: 'available', expires_at: 1900000000,
  }
  const dest: Grant = { ...source, label: '归档', operation: 'save', grant_id: 'save-id', mode: 'once' }
  state.grants = [source, dest]
  state.job = { ...job, status: 'completed', artifact_id: artifact }
  state.intercept = method => {
    if (method === 'device.history') return { requests: [{
      ...source, state: 'delivered', receipt: { request_id: 'older', sha256: 'abc', received_at: 1800000000 },
    }] }
    if (method === 'device.save') return { grant: { ...dest, state: 'waiting' } }
    if (method === 'device.revoke') return { grant: { ...source, state: 'revoked' } }
  }
  click('刷新任务')
  await screen.findByText(job.title)
  expect(screen.getByRole('option', { name: /报告/ })).toBeTruthy()
  expect(screen.queryByRole('option', { name: /归档/ })).toBeNull()
  click('设备授权')
  fireEvent.click(screen.getAllByText('请求记录')[0])
  await screen.findByText(/SHA-256 abc/)
  fireEvent.click(screen.getAllByText('撤销授权')[0])
  click('确认撤销授权')
  await screen.findByText('操作已完成。')
  expect(rpc).toHaveBeenCalledWith('device.revoke', { grant_id: 'read-id' })
  fireEvent.click(screen.getByText(job.title))
  await screen.findByText(job.draft!)
  expect(screen.queryByRole('option', { name: /报告/ })).toBeNull()
  fill(/授权保存位置/, 'save-id')
  click('发送到设备')
  expect(rpc.mock.calls.some(([method]) => method === 'device.save')).toBe(false)
  click('确认发送到设备')
  await screen.findByText(/已请求设备保存/)
  expect(rpc).toHaveBeenCalledWith('device.save', { grant_id: 'save-id', artifact_id: artifact })
})

it('管理员暂停、恢复和停用节点，停用前明确凭据失效', async () => {
  const { state, rpc } = await mount([], true)
  const worker = { id: 'test-node', version: 'v2', running: 1, capacity: 2, last_seen: 1700000000, state: 'online' }
  state.intercept = method => {
    if (method === 'cluster.status') return {
      workers: [{ ...worker }], storage: 'postgresql', external: true,
      queued: 3, running: 1, review: 1, completed: 40,
    }
    if (method.startsWith('cluster.')) {
      worker.state = method === 'cluster.drain' ? 'draining' : method === 'cluster.disable' ? 'disabled' : 'online'
      return { ok: true }
    }
  }
  click('执行节点')
  await screen.findByText('test-node')
  expect(screen.getByText(/PostgreSQL/)).toBeTruthy()
  click('暂停接单')
  click('确认暂停接单')
  fireEvent.click(await screen.findByRole('button', { name: '恢复接单' }))
  await screen.findByText('在线')
  click('停用节点')
  expect(screen.getByText(/凭据和任务租约将失效/)).toBeTruthy()
  expect(worker.state).toBe('online')
  click('确认停用节点')
  await screen.findByText('已停用')
  for (const method of ['cluster.drain', 'cluster.resume', 'cluster.disable']) {
    expect(rpc).toHaveBeenCalledWith(method, { worker_id: 'test-node' })
  }
})

it('旧服务器缺少补读接口时仍可刷新个人任务，团队管理入口隐藏', async () => {
  const { state } = await mount([], true)
  state.job = job
  state.intercept = method => {
    if (method === 'job.events' || method === 'team.list') throw Error('服务器不支持此功能。')
  }
  click('刷新任务')
  await screen.findByText(job.title)
  expect(screen.getByText('已连接')).toBeTruthy()
  expect(screen.queryByRole('button', { name: '团队管理' })).toBeNull()
  expect(screen.queryByRole('button', { name: '执行节点' })).toBeNull()
})

it('仅可向有效执行者移交团队排队任务，独立节点运行中可以请求取消', async () => {
  const { state, rpc } = await mount([team(alpha, 'owner')])
  state.job = { ...job, status: 'queued', draft: null }
  state.intercept = method => {
    if (method === 'team.members') return { members: [
      { user_id: 'actor', username: 'batch', role: 'runner', disabled: false, is_service: true },
      { user_id: 'blocked', username: 'former', role: 'runner', disabled: true, is_service: false },
      { user_id: 'review', username: 'reviewer', role: 'approver', disabled: false, is_service: false },
    ] }
    if (method === 'team.transfer_job') {
      state.job = { ...job, status: 'running', worker_managed: true, user_id: 'actor', draft: null }
      return { ok: true }
    }
    if (method === 'job.cancel') {
      state.job = { ...job, status: 'cancelled', draft: null }
      return { job: state.job }
    }
  }
  switchTo(alpha)
  fireEvent.click(await screen.findByText(job.title))
  await screen.findByRole('option', { name: 'batch' })
  expect(screen.queryByRole('option', { name: 'former' })).toBeNull()
  expect(screen.queryByRole('option', { name: 'reviewer' })).toBeNull()
  fill(/任务执行身份/, 'batch')
  click('移交任务')
  click('确认移交任务')
  await screen.findByText(/产生费用/)
  expect(rpc).toHaveBeenCalledWith('team.transfer_job', { job_id: job.id, username: 'batch' }, alpha)
  click('取消任务')
  await waitFor(() => expect(screen.queryByText('取消任务')).toBeNull())
  expect(rpc).toHaveBeenCalledWith('job.cancel', { job_id: job.id }, alpha)
})

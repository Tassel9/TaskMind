// @vitest-environment happy-dom
/** Run the whole server view against the renderer bridge, with no server or credentials. */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import ServerApp from './ServerApp'
import type { Bridge, Grant, Job } from './types'

afterEach(cleanup)

const sample: Job = {
  id: 'a'.repeat(32), title: '整理周报', description: '收集本周项目进展', status: 'pending',
  run_at: 1700000000, created_at: 1700000000, version: 'v1', draft: '完整周报草稿',
  filename: null, grant_id: null, artifact_id: null, error: null, expires_at: 1893456000,
}

function setup(job?: Job) {
  const state = {
    job, offline: false, expired: false, writer: true, grants: [] as Grant[],
  }
  const rpc = vi.fn<Bridge['rpc']>(async (method, params) => {
    if (state.expired) throw new Error('登录已失效，请重新登录。')
    if (state.offline) throw new Error('无法连接服务器，操作结果未知。')
    switch (method) {
      case 'job.list': return { jobs: state.job ? [{ ...state.job, draft: null }] : [] }
      case 'job.get': return { job: state.job }
      case 'job.audit': return {
        job_id: sample.id, user_id: 'account-a', workspace_id: 'account-a-private', version: 'v1',
        input_digest: '8'.repeat(64), draft_digest: '9'.repeat(64), artifact_id: state.job?.artifact_id,
        tokens: 240, decided_by: 'account-a',
        events: [{ seq: 1, status: 'publishing', actor: 'account-a', created_at: sample.created_at }],
      }
      case 'agent.list': return { agents: state.writer ? [{ id: 'writer', version: 'v1' }] : [] }
      case 'device.list': return { grants: state.grants }
      case 'job.submit': state.job = { ...sample, status: 'queued', draft: null }; break
      case 'job.decide': state.job = params.decision === 'approve'
        ? { ...sample, status: 'completed', artifact_id: 'c'.repeat(32) }
        : { ...sample, status: 'denied' }; break
      case 'job.cancel': state.job = { ...sample, status: 'cancelled', draft: null }; break
      default: throw new Error('unexpected RPC')
    }
    return { job: state.job }
  })
  const bridge = {
    url: 'https://example.test',
    login: vi.fn<Bridge['login']>(async (_, username) => ({
      username, user_id: username, workspace_id: username + '-private', is_admin: false,
    })),
    logout: vi.fn<Bridge['logout']>(async () => {}),
    download: vi.fn<Bridge['download']>(async () => true),
    rpc,
  }
  render(<ServerApp bridge={bridge} />)
  return { state, bridge, writes: () => rpc.mock.calls.filter(([m]) =>
    ['job.submit', 'job.decide', 'job.cancel'].includes(m)) }
}

function button(name: string) {
  return screen.getByRole('button', { name }) as HTMLButtonElement
}

function field(label: string) {
  return screen.getByLabelText(label) as HTMLInputElement
}

function fill(label: string, value: string) {
  fireEvent.change(field(label), { target: { value } })
}

async function login(name = 'account-a') {
  fill('账号', name)
  fill('密码', 'synthetic login')
  fireEvent.click(button('登录'))
  await screen.findByText('已连接')
}

it('登录失败不暴露原始错误，不启动本地连接；退出后旧草稿与任务消失', async () => {
  const { bridge, state } = setup(sample)
  bridge.login.mockRejectedValueOnce(new Error('private value'))
  fill('账号', 'account-a')
  fill('密码', 'synthetic login')
  fireEvent.click(button('登录'))
  expect((await screen.findByRole('alert')).textContent).not.toContain('private value')
  expect(field('密码').value).toBe('')
  expect(bridge.rpc).not.toHaveBeenCalled()
  await login()
  expect(bridge.login).toHaveBeenCalledWith(bridge.url, 'account-a', 'synthetic login')
  fill('任务名称', '私人草稿')
  fireEvent.click(button('退出登录'))
  await screen.findByRole('button', { name: '登录' })
  expect(bridge.logout).toHaveBeenCalledOnce()
  expect(screen.queryByText(sample.title)).toBeNull()
  state.job = undefined
  await login('account-b')
  expect(field('任务名称').value).toBe('')
})

it('选择任务才加载完整草稿，批准后可下载交付物', async () => {
  const { bridge, writes } = setup(sample)
  await login()
  expect(screen.queryByText(sample.draft!)).toBeNull()
  fireEvent.click(screen.getByText(sample.title))
  await screen.findByText(sample.draft!)
  expect(bridge.rpc).toHaveBeenCalledWith('job.get', { job_id: sample.id })
  fireEvent.click(button('批准并发布'))
  fireEvent.click(await screen.findByRole('button', { name: '下载交付物' }))
  await screen.findByText('交付物已保存。')
  expect(writes()).toEqual([['job.decide', {
    job_id: sample.id, decision: 'approve', request_key: expect.any(String),
  }]])
  expect(bridge.download).toHaveBeenCalledWith('c'.repeat(32))
  expect(bridge.rpc).not.toHaveBeenCalledWith('job.audit', expect.anything())
  fireEvent.click(button('执行记录'))
  await screen.findByText('已批准，发布中')
  expect(bridge.rpc).toHaveBeenCalledWith('job.audit', { job_id: sample.id })
  expect(screen.getByText('8'.repeat(64))).toBeTruthy()
  expect(screen.getByText('9'.repeat(64))).toBeTruthy()
  expect(screen.getByText('c'.repeat(32))).toBeTruthy()
  fireEvent.click(button('执行记录'))
  expect(screen.queryByText('已批准，发布中')).toBeNull()
})

it('执行记录与当前账号不符时拒绝展示', async () => {
  setup(sample)
  await login('account-b')
  fireEvent.click(screen.getByText(sample.title))
  fireEvent.click(await screen.findByRole('button', { name: '执行记录' }))
  await screen.findByText(/执行记录暂时不可用/)
  expect(screen.queryByText('8'.repeat(64))).toBeNull()
})

it('拒绝审批后不显示下载入口', async () => {
  const { writes } = setup(sample)
  await login()
  fireEvent.click(screen.getByText(sample.title))
  fireEvent.click(await screen.findByRole('button', { name: '拒绝' }))
  await waitFor(() => expect(screen.queryByRole('button', { name: '拒绝' })).toBeNull())
  expect(writes()[0][1].decision).toBe('deny')
  expect(screen.queryByRole('button', { name: '下载交付物' })).toBeNull()
})

it('附件须明确授权，定时提交包含 UTF-8 原文与时间，排队时可取消', async () => {
  const { writes } = setup()
  await login()
  fill('任务名称', sample.title)
  fill('任务说明', sample.description)
  fireEvent.change(screen.getByLabelText(/执行时间/), { target: { value: '2099-04-11T10:30' } })
  const file = new File(['合成周报'], '周报.md')
  fireEvent.change(field('选择文本文件'), { target: { files: [file] } })
  await screen.findByText('周报.md')
  expect(writes()).toEqual([])
  expect(button('提交任务').disabled).toBe(true)
  fireEvent.click(screen.getByRole('checkbox'))
  fireEvent.click(button('提交任务'))
  fireEvent.click(await screen.findByRole('button', { name: '取消任务' }))
  await waitFor(() => expect(writes().length).toBe(2))
  expect(writes()[0]).toEqual(['job.submit', {
    title: sample.title, description: sample.description, filename: '周报.md',
    content: '合成周报', request_key: expect.any(String),
    run_at: new Date('2099-04-11T10:30').getTime() / 1000,
  }])
  expect(writes()[1]).toEqual(['job.cancel', { job_id: sample.id }])
})

it('拒绝超限或非 UTF-8 附件，不传输内容', async () => {
  const { writes } = setup()
  await login()
  for (const data of [new Uint8Array(8193), new Uint8Array([0xff, 0xee])]) {
    fireEvent.change(field('选择文本文件'), { target: { files: [new File([data], 'sample.txt')] } })
    await screen.findByRole('alert')
    expect(screen.queryByRole('checkbox')).toBeNull()
  }
  expect(writes()).toEqual([])
})

it('设备只列可用授权，选中后只传授权编号', async () => {
  const { state, writes } = setup()
  const grant = {
    grant_id: 'grant-1', device_name: '工作电脑', label: '报告', state: 'available', expires_at: 4078915200,
  }
  state.grants = [grant, { ...grant, grant_id: 'grant-2', label: '不可用', state: 'expired' }]
  await login()
  expect(screen.queryByText(/不可用/)).toBeNull()
  fill('任务名称', sample.title)
  fireEvent.change(screen.getByRole('combobox'), { target: { value: grant.grant_id } })
  expect(button('添加文本附件').disabled).toBe(true)
  fireEvent.click(button('提交任务'))
  await screen.findByRole('button', { name: '取消任务' })
  expect(writes()[0][1]).toEqual({
    title: sample.title, description: '', grant_id: grant.grant_id, request_key: expect.any(String),
  })
})

it('断线保留草稿，恢复只补读，手动重试沿用同一提交编号', async () => {
  const { state, writes } = setup()
  await login()
  fill('任务名称', sample.title)
  state.offline = true
  fireEvent.click(button('提交任务'))
  await screen.findByText(/连接中断/)
  expect(field('任务名称').value).toBe(sample.title)
  expect(button('重试提交').disabled).toBe(true)
  state.offline = false
  fireEvent.click(button('重新连接'))
  await screen.findByText('已连接')
  expect(writes()).toHaveLength(1)
  fireEvent.click(button('重试提交'))
  await screen.findByRole('button', { name: '取消任务' })
  expect(writes()).toHaveLength(2)
  expect(writes()[1]).toEqual(writes()[0])
})

it('会话过期后只在同一服务器的同一账号恢复草稿', async () => {
  const { state } = setup()
  await login()
  fill('任务名称', sample.title)
  for (const origin of ['https://example.test', 'https://another.example.test']) {
    state.expired = true
    fireEvent.click(button('刷新任务'))
    await screen.findByRole('button', { name: '登录' })
    expect(screen.queryByDisplayValue(sample.title)).toBeNull()
    fill('服务器地址', origin)
    state.expired = false
    await login()
    expect(field('任务名称').value).toBe(origin === 'https://example.test' ? sample.title : '')
  }
})

it('批准回包丢失时刷新只补读，手动重试使用同一编号', async () => {
  const { state, writes } = setup(sample)
  await login()
  fireEvent.click(screen.getByText(sample.title))
  await screen.findByText(sample.draft!)
  state.offline = true
  fireEvent.click(button('批准并发布'))
  await screen.findByText(/连接中断/)
  expect(button('批准并发布').disabled).toBe(true)
  state.offline = false
  fireEvent.click(button('重新连接'))
  await screen.findByText('已连接')
  expect(writes()).toHaveLength(1)
  fireEvent.click(button('批准并发布'))
  await screen.findByRole('button', { name: '下载交付物' })
  expect(writes()).toHaveLength(2)
  expect(writes()[0]).toEqual(writes()[1])
})

it('未配置 Agent 时可查看历史，但不提交新任务', async () => {
  const { state } = setup(sample)
  state.writer = false
  await login()
  fill('任务名称', '保留内容')
  expect(button('提交任务').disabled).toBe(true)
  fireEvent.click(screen.getByText(sample.title))
  await screen.findByText(sample.draft!)
})

it('退出后丢弃迟到的写操作回包，不能覆盖另一账号的内容', async () => {
  const { bridge } = setup()
  await login()
  let complete!: (value: unknown) => void
  bridge.rpc.mockImplementationOnce(() => new Promise(resolve => { complete = resolve }))
  fill('任务名称', sample.title)
  fireEvent.click(button('提交任务'))
  fireEvent.click(button('退出登录'))
  await screen.findByRole('button', { name: '登录' })
  await login('account-b')
  fill('任务名称', '另一个账号')
  await act(async () => complete({ job: sample }))
  expect(field('任务名称').value).toBe('另一个账号')
  expect(screen.queryByText(sample.title)).toBeNull()
})

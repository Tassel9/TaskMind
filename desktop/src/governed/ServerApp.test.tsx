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
    preference: { revision: 0, text: '' },
    job, offline: false, expired: false, writer: true, grants: [] as Grant[],
  }
  const rpc = vi.fn<Bridge['rpc']>(async (method, params) => {
    if (state.expired) throw new Error('登录已失效，请重新登录。')
    if (state.offline) throw new Error('无法连接服务器，操作结果未知。')
    switch (method) {
      case 'team.list': return { teams: [] }
      case 'job.events': return { events: [], cursor: 0, more: false }
      case 'writer.memory.get': return state.preference
      case 'writer.memory.set':
        if (params.revision !== state.preference.revision) throw new Error('服务器拒绝了操作')
        state.preference = { revision: state.preference.revision + 1, text: String(params.text) }
        return state.preference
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

it('写作偏好按需读取，保存和清空都不改变任务内容', async () => {
  const { state, bridge, writes } = setup()
  await login()
  fill('任务名称', sample.title)
  fill('任务说明', sample.description)
  expect(bridge.rpc).not.toHaveBeenCalledWith('writer.memory.get', {})
  fireEvent.click(button('写作偏好'))
  await screen.findByLabelText('偏好内容')
  expect(bridge.rpc).toHaveBeenCalledWith('writer.memory.get', {})
  expect(field('偏好内容').value).toBe('')
  fill('偏好内容', '字'.repeat(1001))
  expect(button('保存偏好').disabled).toBe(true)
  expect(button('填入任务说明').disabled).toBe(true)
  fill('偏好内容', '先写结论')
  fireEvent.click(button('保存偏好'))
  await screen.findByText('已保存到当前工作区。')
  expect(bridge.rpc).toHaveBeenCalledWith('writer.memory.set', { revision: 0, text: '先写结论' })
  expect(field('任务说明').value).toBe(sample.description)
  fireEvent.click(button('清空偏好'))
  expect(state.preference.text).toBe('先写结论')
  fireEvent.click(button('确认清空'))
  await screen.findByText('已清空服务器上的偏好。')
  expect(bridge.rpc).toHaveBeenCalledWith('writer.memory.set', { revision: 1, text: '' })
  expect(field('偏好内容').value).toBe('')
  expect(writes()).toHaveLength(0)
  fill('偏好内容', '仅在编辑器')
  fireEvent.click(button('提交任务'))
  await screen.findByRole('button', { name: '取消任务' })
  expect(writes()[0][1].description).toBe(sample.description)
  expect(JSON.stringify(writes())).not.toContain('仅在编辑器')
})

it('跨端冲突保留编辑，重新读取后可对照和采用最新版本', async () => {
  const { state, bridge } = setup()
  state.preference = { revision: 1, text: '短句' }
  await login()
  fireEvent.click(button('写作偏好'))
  await screen.findByDisplayValue('短句')
  fill('偏好内容', '当前窗口改稿')
  state.preference = { revision: 2, text: '另一端改稿' }
  fireEvent.click(button('保存偏好'))
  await screen.findByText(/保存未确认/)
  expect(field('偏好内容').value).toBe('当前窗口改稿')
  expect(state.preference.text).toBe('另一端改稿')
  fireEvent.click(button('重新读取'))
  await screen.findByText('另一端改稿')
  expect(field('偏好内容').value).toBe('当前窗口改稿')
  fireEvent.click(screen.getByText('对照服务器版本'))
  fireEvent.click(button('采用服务器版本'))
  expect(field('偏好内容').value).toBe('另一端改稿')
  fill('偏好内容', '合并后的文本')
  fireEvent.click(button('保存偏好'))
  await screen.findByText('已保存到当前工作区。')
  expect(bridge.rpc).toHaveBeenLastCalledWith('writer.memory.set', { revision: 2, text: '合并后的文本' })
})

it('填入任务说明不截断原文，显式填入后使用新请求号', async () => {
  const { state, writes } = setup()
  state.preference = { revision: 1, text: '分组列出' }
  await login()
  fill('任务名称', sample.title)
  fill('任务说明', '前'.repeat(4000))
  fireEvent.click(button('写作偏好'))
  await screen.findByDisplayValue('分组列出')
  expect(button('填入任务说明').disabled).toBe(true)
  expect(field('任务说明').value).toHaveLength(4000)
  fill('任务说明', '前'.repeat(3994))
  state.offline = true
  fireEvent.click(button('提交任务'))
  await screen.findByText(/连接中断/)
  state.offline = false
  fireEvent.click(button('重新连接'))
  await screen.findByText('已连接')
  expect(button('重试提交').disabled).toBe(false)
  fireEvent.click(button('填入任务说明'))
  expect(field('任务说明').value).toBe('前'.repeat(3994) + '\n\n分组列出')
  fireEvent.click(button('提交任务'))
  await screen.findByRole('button', { name: '取消任务' })
  expect(writes()[1][1].description).toHaveLength(4000)
  expect(writes()[0][1].request_key).not.toBe(writes()[1][1].request_key)
})

it('保存偏好时继续编辑，迟到的回包不覆盖新内容或任务说明', async () => {
  const { bridge } = setup()
  await login()
  fireEvent.click(button('写作偏好'))
  await screen.findByLabelText('偏好内容')
  fill('偏好内容', '版本一')
  let finish!: (value: unknown) => void
  bridge.rpc.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  fireEvent.click(button('保存偏好'))
  fill('偏好内容', '版本二')
  fill('任务说明', '刚刚输入')
  await act(async () => finish({ revision: 1, text: '版本一' }))
  expect(field('偏好内容').value).toBe('版本二')
  expect(field('任务说明').value).toBe('刚刚输入')
  fireEvent.click(button('填入任务说明'))
  expect(field('任务说明').value).toBe('刚刚输入\n\n版本二')
})

it('退出后旧账号偏好回包不会进入新工作区，过期会话回到登录页', async () => {
  const { bridge, state } = setup()
  await login()
  let finish!: (value: unknown) => void
  bridge.rpc.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  fireEvent.click(button('写作偏好'))
  fireEvent.click(button('退出登录'))
  await screen.findByRole('button', { name: '登录' })
  await login('account-b')
  fireEvent.click(button('写作偏好'))
  await screen.findByLabelText('偏好内容')
  await act(async () => finish({ revision: 1, text: '上一账号私有数据' }))
  expect(field('偏好内容').value).toBe('')
  expect(field('任务说明').value).toBe('')
  state.expired = true
  fireEvent.click(button('重新读取'))
  await screen.findByRole('button', { name: '登录' })
  expect(screen.queryByLabelText('偏好内容')).toBeNull()
})

it('撤销全部偏好编辑后，重新读取显示其他设备的新版本', async () => {
  const { state } = setup()
  state.preference = { revision: 1, text: '原文' }
  await login()
  fireEvent.click(button('写作偏好'))
  await screen.findByDisplayValue('原文')
  fill('偏好内容', '修改')
  fill('偏好内容', '原文')
  expect(button('保存偏好').disabled).toBe(true)
  state.preference = { revision: 2, text: '另一个设备保存的版本' }
  fireEvent.click(button('重新读取'))
  await screen.findByDisplayValue('另一个设备保存的版本')
  expect(button('保存偏好').disabled).toBe(true)
})

it('偏好和说明均以 Unicode 字符计数，千个表情可保存并完整填入', async () => {
  const { state } = setup()
  await login()
  fill('任务名称', sample.title)
  fireEvent.click(button('写作偏好'))
  const editor = await screen.findByLabelText('偏好内容')
  expect(editor.hasAttribute('maxlength')).toBe(false)
  const symbols = '🌐'.repeat(1000)
  fill('偏好内容', symbols)
  fireEvent.click(button('保存偏好'))
  await screen.findByText('已保存到当前工作区。')
  expect(state.preference.text).toBe(symbols)
  fill('任务说明', '字'.repeat(2998))
  fireEvent.click(button('填入任务说明'))
  expect([...field('任务说明').value]).toHaveLength(4000)
  expect(field('任务说明').value.endsWith(symbols)).toBe(true)
  expect(button('提交任务').disabled).toBe(false)
  fill('任务说明', field('任务说明').value + '。')
  expect(button('提交任务').disabled).toBe(true)
})

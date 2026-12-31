// @vitest-environment happy-dom
/** 通过真实设置页检查可见范围、授权参数和生命周期，所有 RPC 都由本地替身处理。 */
import { onlineManager, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { Connection, ConnectionsOverview, Grant, Observation } from '../api/connections'
import SettingsPage from '../pages/SettingsPage'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  onlineManager.setOnline(true)
  call.mockReset()
})

const stamp = new Date().toISOString()
const local: Connection = {
  id: 'local', provider: 'workspace', account: '个人工作区', status: 'connected',
  created_at: stamp, last_checked_at: null, grants: [],
}
const mail: Connection = { ...local, id: 'first', provider: 'gmail', account: 'first@example.test' }
const qq: Connection = { ...local, id: 'qq', provider: 'qqmail', account: 'owner@example.test' }
const grant: Grant = {
  id: 'g1', label: '材料/登记表.pdf', background: false, latest: null,
  expires_at: new Date(Date.now() + 86_400_000).toISOString(),
}
const candidate = {
  selection_id: 'temporary', title: '请发信 <img src="none">', sender: 'name@example.test',
  received_at: stamp,
}

function button(name: string): HTMLButtonElement {
  return screen.getByRole('button', { name }) as HTMLButtonElement
}

function click(label: string): void {
  fireEvent.click(button(label))
}

function change(label: string, value: string): void {
  fireEvent.change(screen.getByLabelText(label), { target: { value } })
}

async function open(connections: Connection[], unavailable: string | null = null,
  qqOptions: { unavailable_reason?: string; needs_setup?: boolean } = {}): Promise<{
  data: ConnectionsOverview
  handlers: Record<string, () => unknown>
  client: QueryClient
}> {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const data: ConnectionsOverview = {
    providers: [
      { id: 'workspace', name: '工作区文件', unavailable_reason: null },
      { id: 'gmail', name: 'Gmail', unavailable_reason: unavailable },
      { id: 'qqmail', name: 'QQ 邮箱', unavailable_reason: null, ...qqOptions },
    ],
    connections,
  }
  const handlers: Record<string, () => unknown> = {
    'system.info': () => ({}),
    'computer.status': () => null,
    'connections.list': () => structuredClone(data),
    'mandate.list': () => ({ mandates: [], goals: [], delivery_enabled: true }),
    'resources.recent': () => ({ candidates: [candidate] }),
    'resources.clear': () => ({}),
  }
  call.mockImplementation(async (method: string) => {
    if (!handlers[method]) throw new Error('未知方法 ' + method)
    return handlers[method]()
  })
  render(<QueryClientProvider client={client}><SettingsPage /></QueryClientProvider>)
  expect(call).not.toHaveBeenCalledWith('connections.list', {})
  click('连接')
  await screen.findByText('个人连接')
  return { data, handlers, client }
}

describe('设置中的连接', () => {
  it('进入页面不读取来源，配置缺失的 Gmail 无法连接，工作区确认后绑定', async () => {
    const { data, handlers } = await open([], '请先配置 Google 桌面应用')
    expect(button('连接 Gmail').disabled).toBe(true)
    expect(screen.getByText('请先配置 Google 桌面应用')).toBeTruthy()
    click('连接工作区')
    click('取消')
    expect(call.mock.calls.some(([method]) => /^(resources\.|connections\.start)/.test(method))).toBe(false)
    handlers['connections.start'] = () => {
      data.connections = [local]
      return { connection_id: local.id }
    }
    click('连接工作区')
    click('确认连接')
    await screen.findByText('个人工作区')
    expect(call).toHaveBeenCalledWith('connections.start', { provider: 'workspace', confirmed: true })
    expect(screen.queryByText('连接工作区')).toBeNull()
  })

  it('浏览文件使用对应工作区，取消保留手动输入，选中后仍需明确授权', async () => {
    const pick = vi.fn().mockResolvedValueOnce(null).mockResolvedValueOnce(grant.label)
    vi.stubGlobal('taskmind', { versions: {}, pickWorkspaceFile: pick })
    const root = 'D:\\个人工作区'
    const { handlers } = await open([{ ...local, workspace_root: root }])
    handlers['grants.create'] = () => ({ grant_id: grant.id })
    click('指定文件')
    const field = screen.getByLabelText('文件相对路径') as HTMLInputElement
    change('文件相对路径', '稍后生成.pdf')
    await act(async () => { click('浏览文件') })
    expect(field.value).toBe('稍后生成.pdf')
    await act(async () => { click('浏览文件') })
    expect(pick.mock.calls).toEqual([[root], [root]])
    expect(field.value).toBe(grant.label)
    expect(call).not.toHaveBeenCalledWith('grants.create', expect.anything())
    click('确认授权')
    await waitFor(() => expect(call).toHaveBeenCalledWith('grants.create', {
      connection_id: local.id, path: grant.label, background: false,
      expires_at: expect.stringMatching(/Z$/), confirmed: true,
    }))
  })

  it('越界或选择失败时隐藏系统错误详情，允许手动指定尚不存在的文件', async () => {
    const pick = vi.fn().mockRejectedValueOnce(new Error('D:\\private\\other.txt'))
      .mockResolvedValueOnce('../other.txt')
    vi.stubGlobal('taskmind', { versions: {}, pickWorkspaceFile: pick })
    const { handlers } = await open([{ ...local, workspace_root: 'D:\\个人工作区' }])
    handlers['grants.create'] = () => ({ grant_id: grant.id })
    click('指定文件')
    for (let attempt = 0; attempt < 2; attempt++) {
      await act(async () => { click('浏览文件') })
      const error = screen.getByRole('alert').textContent
      expect(error).toContain('当前工作区')
      expect(error).not.toContain('other.txt')
      expect(button('确认授权').disabled).toBe(true)
    }
    expect(call).not.toHaveBeenCalledWith('grants.create', expect.anything())
    change('文件相对路径', '明日/汇总.xlsx')
    expect(screen.queryByRole('alert')).toBeNull()
    click('确认授权')
    await waitFor(() => expect(call).toHaveBeenCalledWith('grants.create', expect.objectContaining({
      path: '明日/汇总.xlsx',
    })))
  })

  it('路径与期限有效后按时区授权，只在用户手动点击时核对，并区分空文件与未核实', async () => {
    vi.stubGlobal('taskmind', { versions: {}, pickWorkspaceFile: vi.fn() })
    const { data, handlers } = await open([local])
    handlers['grants.create'] = () => {
      data.connections = [{ ...local, grants: [grant] }]
      return { grant_id: grant.id }
    }
    click('指定文件')
    expect(screen.queryByText('浏览文件')).toBeNull()
    for (const path of ['../a', 'D:\\a', '/a', 'a\\..\\b', '\\\\server\\file', 'a:content']) {
      change('文件相对路径', path)
      click('确认授权')
      expect(screen.getByRole('alert').textContent).toContain('相对路径')
    }
    change('文件相对路径', grant.label)
    const until = screen.getByLabelText('授权到期时间') as HTMLInputElement
    const valid = until.value
    for (const invalid of ['2000-01-01T10:10', '2999-01-01T10:10']) {
      change('授权到期时间', invalid)
      click('确认授权')
      expect(screen.getByRole('alert').textContent).toContain('30 天')
    }
    expect(call).not.toHaveBeenCalledWith('grants.create', expect.anything())
    change('授权到期时间', valid)
    click('确认授权')
    await screen.findByText(grant.label)
    expect(call).toHaveBeenCalledWith('grants.create', {
      path: grant.label, connection_id: 'local', expires_at: new Date(valid).toISOString(),
      confirmed: true, background: false,
    })
    expect(call).not.toHaveBeenCalledWith('resources.observe', expect.anything())
    const latest: Observation = {
      status: 'unsatisfied', reason: '指定文件为空。', observed_at: stamp, source_at: stamp, size_bytes: 0,
    }
    handlers['resources.observe'] = () => {
      data.connections = [{ ...local, grants: [{ ...grant, latest }] }]
      return latest
    }
    click('立即核对')
    await screen.findByText('文件未就绪')
    expect(screen.getByText(/0 字节/)).toBeTruthy()
    expect(call).toHaveBeenCalledWith('resources.observe', { grant_id: 'g1' })
    latest.status = 'unknown'
    latest.reason = '路径变化'
    await waitFor(() => expect(button('立即核对').disabled).toBe(false))
    click('立即核对')
    await screen.findByText('待核实')
    expect(screen.queryByText('文件未就绪')).toBeNull()
  })

  it('Google 通过浏览器授权，独立同意后才列信，邮件内容只作文本，提交临时标识', async () => {
    const { data, handlers, client } = await open([])
    handlers['connections.start'] = () => {
      data.connections = [mail]
      return { connection_id: mail.id }
    }
    click('连接 Gmail')
    expect(screen.getByRole('dialog').textContent).toContain('整个邮箱')
    click('前往 Google 授权')
    await screen.findByText(mail.account)
    expect(call).toHaveBeenCalledWith('connections.start', { provider: 'gmail', confirmed: true }, { timeoutMs: 200_000 })
    click('选择邮件')
    expect(button('确认授权').disabled).toBe(true)
    expect(call).not.toHaveBeenCalledWith('resources.recent', expect.anything())
    click('允许查看近期邮件')
    await screen.findByText(candidate.title)
    expect(call).toHaveBeenCalledWith('resources.recent', { connection_id: mail.id, confirmed: true })
    expect(document.querySelector('img')).toBeNull()
    expect(JSON.stringify(client.getQueryData(['connections']))).not.toContain(candidate.sender)
    expect(button('确认授权').disabled).toBe(true)
    fireEvent.click(screen.getByRole('radio'))
    fireEvent.click(screen.getByRole('checkbox'))
    handlers['grants.create'] = () => {
      data.connections = [{ ...mail, grants: [{ ...grant, background: true, label: '所选邮件 · 123456' }] }]
      return { grant_id: grant.id }
    }
    click('确认授权')
    await screen.findByText('所选邮件 · 123456')
    expect(call).toHaveBeenCalledWith('grants.create', {
      connection_id: mail.id, selection_id: candidate.selection_id, background: true,
      expires_at: expect.stringMatching(/Z$/), confirmed: true,
    })
    expect(call).toHaveBeenCalledWith('resources.clear', { connection_id: mail.id })
    expect(screen.queryByText(candidate.title)).toBeNull()
    expect(screen.getByText(/允许后台核对/)).toBeTruthy()
  })

  it('系统不支持 QQ 邮箱时禁用入口，不接收授权码', async () => {
    const hint = 'QQ 邮箱连接需要 Windows 凭据管理器'
    await open([], null, { unavailable_reason: hint })
    expect(button('连接 QQ 邮箱').disabled).toBe(true)
    expect(screen.getByText(hint)).toBeTruthy()
    expect(screen.getByRole('region', { name: 'QQ 邮箱' }).querySelector('input')).toBeNull()
    expect(call.mock.calls.some(([method]) => /^(resources\.|connections\.start)/.test(method))).toBe(false)
  })

  it.each(['123456789', 'owner@qq.com'])('未配置时直接在客户端验证 %s，授权码不进入查询和变更缓存', async account => {
    const { data, handlers, client } = await open([], null, { needs_setup: true })
    const code = 'fixture01234abcd'
    let finish!: () => void
    handlers['connections.bindQQ'] = () => new Promise(resolve => {
      finish = () => {
        data.connections = [qq]
        resolve({ connection_id: qq.id })
      }
    })
    click('连接 QQ 邮箱')
    expect(screen.getByRole('form', { name: '配置 QQ 邮箱' }).textContent).toContain('开启 IMAP 并生成授权码')
    expect(screen.getByText(/验证通过后，授权码保存在本机/)).toBeTruthy()
    const input = screen.getByLabelText('客户端授权码') as HTMLInputElement
    const address = screen.getByLabelText('QQ 号或邮箱地址') as HTMLInputElement
    expect(input.type).toBe('password')
    expect(input.autocomplete).toBe('new-password')
    change('QQ 号或邮箱地址', account)
    change('客户端授权码', 'fixture0 1234abcd')
    expect(call.mock.calls.some(([method]) => method === 'connections.bindQQ')).toBe(false)
    click('验证并连接')
    expect(call).toHaveBeenCalledWith('connections.bindQQ', { account, code, confirmed: true })
    expect(input.value).toBe('')
    expect(address.value).toBe('')
    expect(button('正在验证…').disabled).toBe(true)
    expect(client.getMutationCache().getAll()).toHaveLength(0)
    expect(JSON.stringify(client.getQueriesData({}))).not.toContain(code)
    expect(document.body.innerHTML).not.toContain(code)
    await act(async () => finish())
    await screen.findByText(qq.account)
    expect(screen.queryByLabelText('客户端授权码')).toBeNull()
    expect(screen.getByText('选择邮件')).toBeTruthy()
    expect(call.mock.calls.some(([method]) => /^(resources\.|connections\.start)/.test(method))).toBe(false)
  })

  it('输入无效时留在本机，取消和离开设置时清除 QQ 邮箱表单', async () => {
    await open([], null, { needs_setup: true })
    click('连接 QQ 邮箱')
    const address = screen.getByLabelText('QQ 号或邮箱地址') as HTMLInputElement
    const secret = screen.getByLabelText('客户端授权码') as HTMLInputElement
    change('QQ 号或邮箱地址', 'someone@example.test')
    change('客户端授权码', 'fixtures12345678')
    click('验证并连接')
    expect(screen.getByRole('alert').textContent).toContain('@qq.com')
    change('QQ 号或邮箱地址', '123456789')
    change('客户端授权码', 'short')
    click('验证并连接')
    expect(screen.getByRole('alert').textContent).toContain('第三方客户端')
    expect(secret.value).toBe('')
    change('客户端授权码', 'fixtures12345678')
    click('取消')
    expect(address.value).toBe('')
    expect(secret.value).toBe('')
    click('连接 QQ 邮箱')
    const reopened = screen.getByLabelText('客户端授权码') as HTMLInputElement
    expect(reopened.value).toBe('')
    change('客户端授权码', 'fixtures12345678')
    click('通用')
    expect(reopened.value).toBe('')
    expect(call.mock.calls.some(([method]) => method === 'connections.bindQQ')).toBe(false)
  })

  it('QQ 验证失败不回显服务端原文、授权码，也不自动重试', async () => {
    const { handlers } = await open([], null, { needs_setup: true })
    const secret = 'fixture01234abcd'
    handlers['connections.bindQQ'] = () => { throw new Error(secret) }
    click('连接 QQ 邮箱')
    change('QQ 号或邮箱地址', '123456789')
    change('客户端授权码', secret)
    click('验证并连接')
    await screen.findByText(/未能完成连接/)
    expect(document.body.textContent).not.toContain(secret)
    expect((screen.getByLabelText('客户端授权码') as HTMLInputElement).value).toBe('')
    expect(call.mock.calls.filter(([method]) => method === 'connections.bindQQ')).toHaveLength(1)
  })

  it('QQ 邮箱通过本机凭据连接，确认后才列信，仅提交临时选择，断开说明授权码撤销方式', async () => {
    const { data, handlers } = await open([])
    handlers['connections.start'] = () => {
      data.connections = [qq]
      return { connection_id: qq.id }
    }
    click('连接 QQ 邮箱')
    const dialog = screen.getByRole('dialog', { name: '连接 QQ 邮箱？' })
    expect(dialog.textContent).toContain('Windows 凭据管理器')
    expect(dialog.textContent).toContain('授权码的权限由 QQ 邮箱决定')
    expect(dialog.textContent).not.toContain('Google')
    click('确认连接')
    await screen.findByText(qq.account)
    expect(call).toHaveBeenCalledWith('connections.start', { provider: 'qqmail', confirmed: true })
    expect(screen.queryByText('连接 QQ 邮箱')).toBeNull()
    expect(screen.queryByText('添加 Gmail 账号')).toBeNull()
    click('选择邮件')
    expect(screen.getByText(/查看收件箱最近最多 10 封/)).toBeTruthy()
    expect(screen.getByText(/结果仅覆盖可见的发件记录/)).toBeTruthy()
    expect(screen.queryByLabelText('文件相对路径')).toBeNull()
    expect(call).not.toHaveBeenCalledWith('resources.recent', expect.anything())
    click('允许查看近期邮件')
    await screen.findByText(candidate.title)
    expect(call).toHaveBeenCalledWith('resources.recent', { connection_id: qq.id, confirmed: true })
    fireEvent.click(screen.getByRole('radio'))
    handlers['grants.create'] = () => {
      data.connections = [{ ...qq, grants: [{ ...grant, label: '所选邮件 · abc123' }] }]
      return { grant_id: grant.id }
    }
    click('确认授权')
    await screen.findByText('所选邮件 · abc123')
    expect(call).toHaveBeenCalledWith('grants.create', {
      connection_id: qq.id, selection_id: candidate.selection_id, background: false,
      expires_at: expect.stringMatching(/Z$/), confirmed: true,
    })
    expect(call).toHaveBeenCalledWith('resources.clear', { connection_id: qq.id })
    expect(screen.queryByText(candidate.title)).toBeNull()
    expect(screen.queryByText('设置条件提醒')).toBeNull()
    click('断开连接')
    expect(screen.getByRole('dialog').textContent).toContain('请在 QQ 邮箱设置中撤销')
    expect(screen.getByRole('dialog').textContent).not.toContain('Google')
    expect(JSON.stringify(call.mock.calls)).not.toContain(qq.account)
    expect(JSON.stringify(call.mock.calls)).not.toContain(candidate.title)
  })

  it('QQ 邮箱手动核对显示回复时间，已许可的后台跟进提供邮件提醒和持续委托', async () => {
    const resource = { ...grant, background: true, label: '所选邮件 · abc123' }
    const { data, handlers } = await open([{ ...qq, grants: [resource] }])
    const latest: Observation = {
      status: 'satisfied', reason: '在已发送中查到直接回复。', observed_at: stamp, source_at: stamp, size_bytes: null,
    }
    handlers['resources.observe'] = () => {
      data.connections = [{ ...qq, grants: [{ ...resource, latest }] }]
      return latest
    }
    click('立即核对')
    await screen.findByText('查到回复')
    expect(call).toHaveBeenCalledWith('resources.observe', { grant_id: grant.id })
    expect(screen.getByText(/发出于/)).toBeTruthy()
    await waitFor(() => expect(button('设置条件提醒').disabled).toBe(false))
    click('设置条件提醒')
    expect(screen.getByText('到时还没查到对应回复，提醒我一次')).toBeTruthy()
    expect(screen.queryByText('我负责交付，按评审时间倒推')).toBeNull()
    expect(call.mock.calls.some(([method]) => method.startsWith('mandate.create'))).toBe(false)
    handlers['mandate.create'] = () => ({})
    click('确认跟进')
    await screen.findByText('设置持续委托')
    expect(call).toHaveBeenCalledWith('mandate.create', {
      confirmed: true, grant_id: grant.id,
      schedule: { due_at: expect.any(String), timezone: expect.any(String), until: expect.any(String) },
    })
    click('设置持续委托')
    expect(screen.getByText('持续跟进，直到查到对应回复')).toBeTruthy()
    change('委托名称', '回复邀请')
    expect(call.mock.calls.some(([method]) => method === 'mandate.createGoal')).toBe(false)
    handlers['mandate.createGoal'] = () => ({})
    click('确认持续跟进')
    await waitFor(() => expect(call).toHaveBeenCalledWith('mandate.createGoal', {
      confirmed: true, grant_id: grant.id, label: '回复邀请',
      timezone: expect.any(String), windows: [expect.any(Object), expect.any(Object)],
    }))
  })

  it('切换账号、取消和离开设置时清空候选，迟到的结果不能覆盖另一账号', async () => {
    const second = { ...mail, id: 'second', account: 'second@example.test' }
    const { handlers } = await open([mail, second])
    const choose = (account: string): void => {
      const row = within(screen.getByRole('article', { name: account }))
      fireEvent.click(row.getByRole('button', { name: '选择邮件' }))
      click('允许查看近期邮件')
    }
    let finish!: (data: unknown) => void
    handlers['resources.recent'] = () => new Promise(resolve => { finish = resolve })
    choose(mail.account)
    handlers['resources.recent'] = () => ({ candidates: [candidate] })
    choose(second.account)
    await screen.findByText(candidate.title)
    expect(call).toHaveBeenCalledWith('resources.clear', { connection_id: 'first' })
    await act(async () => finish({ candidates: [{ ...candidate, title: '旧账号邮件' }] }))
    expect(screen.queryByText('旧账号邮件')).toBeNull()
    click('取消')
    expect(screen.queryByText(candidate.title)).toBeNull()
    choose(mail.account)
    await screen.findByText(candidate.title)
    click('通用')
    expect(call.mock.calls.filter(([method]) => method === 'resources.clear').map(([, p]) => p.connection_id))
      .toEqual(['first', 'second', 'first'])
    expect(call).not.toHaveBeenCalledWith('grants.create', expect.anything())
  })

  it('三分钟到期清空已勾选的邮件，重新选择前授权按钮不可用', async () => {
    await open([mail])
    click('选择邮件')
    vi.useFakeTimers()
    await act(async () => { click('允许查看近期邮件') })
    fireEvent.click(screen.getByRole('radio'))
    expect(button('确认授权').disabled).toBe(false)
    await act(async () => { vi.advanceTimersByTime(180_000) })
    expect(screen.queryByText(candidate.title)).toBeNull()
    expect(screen.getByRole('alert').textContent).toContain('选信已超时')
    expect(button('确认授权').disabled).toBe(true)
    expect(call).toHaveBeenCalledWith('resources.clear', { connection_id: mail.id })
    expect(call).not.toHaveBeenCalledWith('grants.create', expect.anything())
  })

  it('选信遇到授权失效后重新获取连接状态，不自动重试选信', async () => {
    const { data, handlers } = await open([mail])
    handlers['resources.recent'] = () => {
      data.connections = [{ ...mail, status: 'reauth' }]
      throw new Error('账号已断开。')
    }
    click('选择邮件')
    click('允许查看近期邮件')
    await screen.findByText('需要重新授权')
    expect(screen.queryByText('允许查看近期邮件')).toBeNull()
    expect(call.mock.calls.filter(([method]) => method === 'resources.recent')).toHaveLength(1)
    expect(call).toHaveBeenCalledWith('resources.clear', { connection_id: mail.id })
  })

  it('允许撤销在途核对，回包到达后已撤销的授权不再出现，断开需重新确认', async () => {
    const { data, handlers } = await open([{ ...local, grants: [grant] }])
    let finish!: (data: unknown) => void
    handlers['resources.observe'] = () => new Promise(resolve => { finish = resolve })
    handlers['grants.revoke'] = () => {
      data.connections = [local]
      return { ok: true }
    }
    click('立即核对')
    await screen.findByText('核对中…')
    click('撤销授权')
    click('确认撤销')
    await waitFor(() => expect(screen.queryByText(grant.label)).toBeNull())
    expect(call).toHaveBeenCalledWith('grants.revoke', { grant_id: 'g1' })
    await act(async () => finish({ status: 'satisfied', reason: '过时核对结果' }))
    expect(screen.queryByText('过时核对结果')).toBeNull()
    click('断开连接')
    click('取消')
    expect(call).not.toHaveBeenCalledWith('connections.disconnect', expect.anything())
    handlers['connections.disconnect'] = () => {
      data.connections = []
      return { ok: true }
    }
    click('断开连接')
    click('确认断开')
    await screen.findByText('连接工作区')
    expect(call).toHaveBeenCalledWith('connections.disconnect', { connection_id: local.id, confirmed: true })
  })

  it('系统离线时也能读取本机连接和撤销授权，联网恢复后不重放', async () => {
    onlineManager.setOnline(false)
    const { data, handlers } = await open([{ ...local, grants: [grant] }])
    handlers['grants.revoke'] = () => {
      data.connections = [local]
      return { ok: true }
    }
    click('撤销授权')
    click('确认撤销')
    await waitFor(() => expect(screen.queryByText(grant.label)).toBeNull())
    await act(async () => onlineManager.setOnline(true))
    expect(call.mock.calls.filter(([method]) => method === 'grants.revoke')).toHaveLength(1)
  })

  it('失效、清理失败和已过期状态阻止读取，清理失败仍提供重试', async () => {
    const { handlers } = await open([
      { ...mail, status: 'reauth' },
      { ...mail, id: 'second', account: 'second@example.test', status: 'cleanup_required' },
      { ...local, grants: [{ ...grant, expires_at: '2020-01-01T10:00:00Z' }] },
    ])
    expect(screen.getByText('需要重新授权')).toBeTruthy()
    expect(screen.queryByText('选择邮件')).toBeNull()
    expect(button('立即核对').disabled).toBe(true)
    handlers['connections.disconnect'] = () => { throw new Error('暂时无法清理凭据') }
    click('重试清理')
    click('确认清理')
    await screen.findByText('暂时无法清理凭据')
    expect(button('重试清理').disabled).toBe(false)
    expect(call).not.toHaveBeenCalledWith('resources.observe', expect.anything())
  })
})

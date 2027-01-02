import { mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, expect, it, vi } from 'vitest'
import { GovernedClient, safeError, serverOrigin } from '../electron/governedClient'

const root = 'http://127.0.0.1:8765'
const user = { user_id: 'person', username: 'alice', workspace_id: 'space', is_admin: false }
const login = () => Response.json({ user: { ...user, ignored: 'private' }, access_token: 'sample' })
const loggedOut = () => new Response(null, { status: 204 })
const downloadId = '0'.repeat(32)

afterEach(() => { vi.unstubAllGlobals() })

it('只接受可信 TLS 站点或回环地址，拒绝重定向目标和有凭据的地址', () => {
  expect(serverOrigin(root)).toBe(root)
  expect(serverOrigin('https://server.example/')).toBe('https://server.example')
  expect(serverOrigin('http://[::1]:8765')).toBe('http://[::1]:8765')
  for (const value of [
    'http://server.example', 'http://localhost.example', 'https://host/path',
    'https://name:private@host', 'https://host?key=private', 'file:///tmp/x',
  ]) expect(() => serverOrigin(value)).toThrow(/HTTPS/)
})

it('主进程只返回身份字段，并行查询以各自的请求编号匹配结果', async () => {
  const calls = vi.fn(async (url: string, init: RequestInit) => {
    expect(init.redirect).toBe('error')
    expect(init.credentials).toBe('omit')
    if (url === root + '/auth/login') {
      expect(init.headers).not.toHaveProperty('Authorization')
      return login()
    }
    expect(init.headers).toHaveProperty('Authorization', 'Bearer sample')
    if (url === root + '/auth/logout') return loggedOut()
    expect(url).toBe(root + '/rpc')
    const call = JSON.parse(init.body as string)
    return Response.json({ jsonrpc: '2.0', id: call.id, result: call.method })
  })
  vi.stubGlobal('fetch', calls)
  const client = new GovernedClient()
  expect(await client.login(root, 'alice', 'example')).toEqual(user)
  const methods = ['job.list', 'device.list', 'agent.list']
  expect(await Promise.all(methods.map(method => client.rpc(method, {})))).toEqual(methods)
  await client.logout()
  await expect(client.rpc('job.list', {})).rejects.toThrow('登录已失效')
  expect(calls).toHaveBeenCalledTimes(5)
})

it('失效响应清除本机令牌，拒绝和网络异常保留会话且不回传异常内容', async () => {
  const calls = vi.fn().mockResolvedValueOnce(login())
    .mockResolvedValueOnce(Response.json({ jsonrpc: '2.0', id: 1, error: { message: 'private' } }))
    .mockRejectedValueOnce(new Error('private request headers'))
    .mockResolvedValueOnce(new Response('private', { status: 401 }))
  vi.stubGlobal('fetch', calls)
  const client = new GovernedClient()
  await client.login(root, 'alice', 'example')
  expect(await client.rpc('job.list', {}).catch(safeError)).toMatch('服务器拒绝了操作')
  const unknown = await client.rpc('job.list', {}).catch(safeError)
  expect(unknown).toMatch('操作结果未知')
  expect(unknown).not.toMatch('private')
  await expect(client.rpc('job.list', {})).rejects.toThrow('登录已失效')
  await expect(client.rpc('job.list', {})).rejects.toThrow('登录已失效')
  expect(calls).toHaveBeenCalledTimes(4)
})

it('注销后迟到的登录响应不恢复原会话，并主动撤销该令牌', async () => {
  let finish!: (response: Response) => void
  const calls = vi.fn().mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce(loggedOut())
  vi.stubGlobal('fetch', calls)
  const client = new GovernedClient()
  const pending = client.login(root, 'alice', 'example')
  await client.logout()
  finish(login())
  await expect(pending).rejects.toThrow('登录已失效')
  await expect(client.rpc('agent.list', {})).rejects.toThrow('登录已失效')
  expect(calls.mock.calls[1][0]).toBe(root + '/auth/logout')
})

it('下载只写用户选择的新文件，拒绝覆盖和会话切换后写入', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'taskmind-download-'))
  const output = join(directory, 'report.txt')
  try {
    const calls = vi.fn().mockResolvedValueOnce(login())
      .mockImplementation(async (url: string) =>
        url.endsWith('/logout') ? loggedOut() : new Response('draft'))
    vi.stubGlobal('fetch', calls)
    const client = new GovernedClient()
    await client.login(root, 'alice', 'example')
    await expect(client.download('../abc', async () => output)).rejects.toThrow()
    expect(await client.download(downloadId, async () => undefined)).toBe(false)
    expect(await readdir(directory)).toEqual([])
    expect(await client.download(downloadId, async () => output)).toBe(true)
    expect(await readFile(output, 'utf8')).toBe('draft')
    await writeFile(output, 'original')
    await expect(client.download(downloadId, async () => output)).rejects.toThrow('新文件名')
    expect(await readFile(output, 'utf8')).toBe('original')
    await expect(client.download(downloadId, async () => {
      await client.logout()
      return join(directory, 'other.txt')
    })).rejects.toThrow('登录已失效')
    expect(await readdir(directory)).toEqual(['report.txt'])
  } finally {
    await rm(directory, { recursive: true })
  }
})

it('团队 RPC 和下载逐次选择工作区，撤权后个人请求仍可用', async () => {
  const id = '1'.repeat(32)
  const other = '2'.repeat(32)
  const seen: (string | undefined)[] = []
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    const scope = (init.headers as Record<string, string>)['X-TaskMind-Workspace']
    seen.push(scope)
    if (url.endsWith('login')) return login()
    if (url.endsWith('logout')) return loggedOut()
    if (url.endsWith('content')) return new Response('Synthetic')
    if (scope === other) return new Response(null, { status: 403 })
    const call = JSON.parse(init.body as string)
    return Response.json({ jsonrpc: '2.0', id: call.id, result: scope || 'private' })
  })
  vi.stubGlobal('fetch', fetch)
  const client = new GovernedClient()
  await client.login(root, 'alice', 'example')
  expect(await Promise.all([
    client.rpc('job.list', {}, id), client.rpc('job.list', {}),
    client.download(downloadId, async () => undefined, id),
  ])).toEqual([id, 'private', false])
  await expect(client.rpc('job.list', {}, other)).rejects.toThrow('团队访问已失效')
  await expect(client.rpc('job.list', {}, id + '\r\n')).rejects.toThrow('服务器拒绝了操作')
  await expect(client.rpc('job.list', {}, '')).rejects.toThrow('服务器拒绝了操作')
  expect(await client.rpc('team.list', {})).toBe('private')
  await client.logout()
  expect(seen).toEqual([undefined, id, undefined, id, other, undefined, undefined])
})

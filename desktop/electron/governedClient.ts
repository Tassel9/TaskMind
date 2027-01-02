/** Credentials live only in Electron's main process. No cookies or redirects. */
import { open, unlink } from 'node:fs/promises'
import { isLocalAbsolute } from './workspaceDirectory'

const MAX_BYTES = 8 * 1024 * 1024
const EXPIRED = '登录已失效，请重新登录。'
const UNKNOWN = '无法连接服务器，操作结果未知。请确认当前状态后再试。'
const DENIED = '服务器拒绝了操作，请检查权限和资源状态。'
export class ClientError extends Error {}

export function serverOrigin(value: unknown): string {
  if (typeof value === 'string') {
    try {
      const url = new URL(value)
      const local = ['127.0.0.1', '[::1]', 'localhost'].includes(url.hostname)
      if (!url.username && !url.password && url.pathname === '/' && !url.search && !url.hash &&
          (url.protocol === 'https:' || (url.protocol === 'http:' && local))) return url.origin
    } catch { /* Never include user input in an IPC error. */ }
  }
  throw new ClientError('请输入服务器根地址，远程服务器必须使用 HTTPS。')
}

interface Session {
  origin: string
  token: string
}

async function request(
  origin: string, path: string, token?: string, body?: unknown, timeout = 15_000,
  workspace?: string,
): Promise<Buffer> {
  if (workspace !== undefined && (typeof workspace !== 'string' || !/^[0-9a-f]{32}$/.test(workspace))) {
    throw new ClientError(DENIED)
  }
  const response = await fetch(origin + path, {
    method: body === undefined ? 'GET' : 'POST',
    headers: {
      ...(workspace && { 'X-TaskMind-Workspace': workspace }),
      ...(token && { Authorization: 'Bearer ' + token }),
      ...(body !== undefined && { 'Content-Type': 'application/json' }),
    },
    body: JSON.stringify(body), redirect: 'error', credentials: 'omit',
    signal: AbortSignal.timeout(timeout),
  })
  if (!response.ok) {
    await response.body?.cancel()
    if (response.status === 401) throw new ClientError(token ? EXPIRED : '用户名或密码错误。')
    if (workspace && response.status === 403) throw new ClientError('团队访问已失效。')
    if (response.status === 429) throw new ClientError('请求过于频繁，请稍后重试。')
    throw new ClientError(response.status >= 500 ? UNKNOWN : DENIED)
  }
  const reader = response.body?.getReader()
  const parts: Buffer[] = []
  let total = 0
  while (reader) {
    const { done, value } = await reader.read()
    if (done) break
    total += value.byteLength
    if (total > MAX_BYTES) {
      await reader.cancel()
      throw new ClientError('服务器返回的数据超过 8 MiB。')
    }
    parts.push(Buffer.from(value))
  }
  return Buffer.concat(parts)
}

async function revoke(session: Session): Promise<void> {
  await request(session.origin, '/auth/logout', session.token, {}, 3000)
}

export class GovernedClient {
  private session?: Session
  private revision = 0
  private requestId = 0

  async login(value: string, username: string, password: string) {
    const origin = serverOrigin(value)
    const revision = ++this.revision
    const prior = this.session
    this.session = undefined
    if (prior) void revoke(prior).catch(() => {})
    const response = await request(origin, '/auth/login', undefined, { username, password })
    const { access_token: token, user } = JSON.parse(response.toString())
    if (typeof token !== 'string' || !/^[\w.-]+$/.test(token) ||
        typeof user?.user_id !== 'string' || typeof user?.username !== 'string' ||
        typeof user?.workspace_id !== 'string' || typeof user?.is_admin !== 'boolean') {
      throw new ClientError('登录响应无效。')
    }
    if (revision !== this.revision) {
      void revoke({ origin, token }).catch(() => {})
      throw new ClientError(EXPIRED)
    }
    this.session = { origin, token }
    return {
      user_id: user.user_id, username: user.username,
      workspace_id: user.workspace_id, is_admin: user.is_admin,
    }
  }

  async logout(): Promise<void> {
    ++this.revision
    const prior = this.session
    this.session = undefined
    if (prior) await revoke(prior)
  }

  private async authenticated(path: string, body?: object, workspace?: string) {
    const session = this.session
    if (!session) throw new ClientError(EXPIRED)
    try {
      const result = await request(session.origin, path, session.token, body, 150_000, workspace)
      if (session !== this.session) throw new ClientError(EXPIRED)
      return result
    } catch (error) {
      if (error instanceof ClientError && error.message === EXPIRED && session === this.session) {
        this.session = undefined
      }
      throw error
    }
  }

  async rpc(method: string, params: Record<string, unknown>, workspace?: string): Promise<unknown> {
    const id = ++this.requestId
    const raw = await this.authenticated('/rpc', { jsonrpc: '2.0', id, method, params }, workspace)
    const reply = JSON.parse(raw.toString())
    if (reply?.jsonrpc !== '2.0' || reply.id !== id) throw new ClientError(UNKNOWN)
    if (reply.error?.code === -32601) throw new ClientError('服务器不支持此功能。')
    if (reply.error) throw new ClientError(DENIED)
    if (!Object.hasOwn(reply, 'result')) throw new ClientError(UNKNOWN)
    return reply.result
  }

  async download(id: string, choose: () => Promise<string | undefined>, workspace?: string): Promise<boolean> {
    if (typeof id !== 'string' || !/^[0-9a-f]{32}$/.test(id)) throw new ClientError(DENIED)
    const session = this.session
    const payload = await this.authenticated('/artifacts/' + id + '/content', undefined, workspace)
    const file = await choose()
    if (!file) return false
    if (session !== this.session) throw new ClientError(EXPIRED)
    if (!isLocalAbsolute(file)) throw new ClientError('请选择本机文件。')
    try {
      const handle = await open(file, 'wx', 0o600)
      try {
        await handle.writeFile(payload)
      } catch {
        await handle.close()
        await unlink(file)
        throw new ClientError('写入失败。')
      }
      await handle.close()
      return true
    } catch {
      throw new ClientError('保存失败，请选择可写目录中的新文件名。')
    }
  }
}

export function safeError(error: unknown): string {
  return error instanceof ClientError ? error.message : UNKNOWN
}

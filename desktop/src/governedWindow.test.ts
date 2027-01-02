import type { BrowserWindowConstructorOptions } from 'electron'
import { beforeAll, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  host: vi.fn(), on: vi.fn(),
  handlers: new Map<string, (...args: unknown[]) => Promise<unknown>>(),
}))

class TestWindow {
  static windows: TestWindow[] = []
  webContents = {
    mainFrame: { url: '' }, getURL: () => this.webContents.mainFrame.url,
    on: vi.fn(), setWindowOpenHandler: vi.fn(),
    session: {
      setPermissionRequestHandler: vi.fn(),
      webRequest: { onBeforeRequest: vi.fn(), onHeadersReceived: vi.fn() },
    },
  }
  on = vi.fn()
  once = vi.fn()
  isDestroyed() { return false }
  async loadURL(url: string) { this.webContents.mainFrame.url = url }
  constructor(public options: BrowserWindowConstructorOptions) {
    TestWindow.windows.push(this)
  }
}

vi.mock('../electron/managedHost', () => ({ ManagedHost: mocks.host }))
vi.mock('electron', () => ({
  BrowserWindow: TestWindow,
  app: {
    whenReady: () => Promise.resolve(), getPath: () => 'temp', setPath: vi.fn(),
    requestSingleInstanceLock: () => true, isPackaged: true,
    setAppUserModelId: vi.fn(), on: vi.fn(),
  },
  ipcMain: {
    handle: (key: string, handler: () => Promise<unknown>) => mocks.handlers.set(key, handler),
    on: mocks.on,
  },
  Menu: { setApplicationMenu: vi.fn() },
  dialog: {}, shell: {}, screen: {}, Notification: class {},
}))

beforeAll(async () => {
  vi.stubEnv('TASKMIND_SERVER_URL', 'https://server.example/')
  try {
    await import('../electron/main')
  } finally {
    vi.unstubAllEnvs()
  }
})

it('独立模式仅加载编译好的应用，禁用本机 Host、浮窗和本地 IPC', () => {
  expect(mocks.host).not.toHaveBeenCalled()
  expect(TestWindow.windows).toHaveLength(1)
  const [win] = TestWindow.windows
  expect(win.webContents.getURL()).toMatch(/^file:.*\/dist\/index\.html$/)
  expect(win.options.webPreferences).toMatchObject({
    sandbox: true, nodeIntegration: false, contextIsolation: true,
    additionalArguments: ['--taskmind-server-url=https://server.example'],
  })
  expect(win.options.webPreferences?.preload).toMatch(/governedPreload\.js$/)
  expect([...mocks.handlers.keys()]).toEqual(['taskmind:governed'])
  expect(mocks.on).not.toHaveBeenCalled()
})

it('只允许主窗口顶层的受信任页面使用会话，登录结果排除令牌', async () => {
  const [win] = TestWindow.windows
  const sender = win.webContents
  const senderFrame = sender.mainFrame
  const call = mocks.handlers.get('taskmind:governed')!
  const login = (event: unknown) => call(event, 'login', 'https://server.example', 'user', 'example')
  const user = { user_id: '1', username: 'user', is_admin: false, workspace_id: '2' }
  const network = vi.fn().mockResolvedValueOnce(
    Response.json({ user, access_token: 'private' }),
  )
  vi.stubGlobal('fetch', network)
  const url = senderFrame.url
  try {
    expect(await login({ sender, senderFrame: { url } })).toMatchObject({ ok: false })
    expect(await login({ sender: {}, senderFrame })).toMatchObject({ ok: false })
    senderFrame.url = 'https://elsewhere.example/'
    expect(await login({ sender, senderFrame })).toMatchObject({ ok: false })
    expect(network).not.toHaveBeenCalled()
    senderFrame.url = url
    expect(await login({ sender, senderFrame })).toEqual({ ok: true, value: user })
    network.mockRejectedValueOnce(new Error('private'))
    const reply = await call({ sender, senderFrame }, 'rpc', 'job.audit', {})
    expect(reply).toMatchObject({ ok: false, message: expect.stringContaining('操作结果未知') })
    expect(JSON.stringify(reply)).not.toContain('private')
  } finally {
    senderFrame.url = url
    vi.unstubAllGlobals()
  }
})

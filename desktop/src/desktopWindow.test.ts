import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { beforeAll, expect, it, vi } from 'vitest'
import type { BrowserWindowConstructorOptions, Input, OnBeforeSendHeadersListenerDetails } from 'electron'
import { editingAction } from '../electron/windowChrome'
import { isLocalAbsolute, workspaceDirectory } from '../electron/workspaceDirectory'

const mocks = vi.hoisted(() => ({
  openPath: vi.fn().mockResolvedValue(''),
  pick: vi.fn(),
  setMenu: vi.fn(),
  handlers: new Map<string, (...args: unknown[]) => Promise<unknown>>(),
  request: vi.fn(),
}))

// 测试不启动 Electron、不访问真正的桌面会话凭据。
vi.mock('node:fs', async importOriginal => {
  const fs = await importOriginal<typeof import('node:fs')>()
  return {
    ...fs,
    readFileSync: (file: string, options: never) =>
      String(file).endsWith('.token') ? 'a'.repeat(64) : fs.readFileSync(file, options),
  }
})

class TestWindow {
  static windows: TestWindow[] = []
  url = ''
  webContents = {
    id: TestWindow.windows.length + 1,
    mainFrame: {},
    isDestroyed: () => false,
    getURL: () => this.url,
    on: vi.fn(),
    setWindowOpenHandler: vi.fn(),
    session: { webRequest: { onBeforeSendHeaders: mocks.request } },
  }
  on = vi.fn()
  setAppDetails = vi.fn()
  isDestroyed() { return false }
  loadURL(url: string) { this.url = url }
  constructor(public options: BrowserWindowConstructorOptions) { TestWindow.windows.push(this) }
}

vi.mock('electron', () => ({
  BrowserWindow: TestWindow,
  app: {
    whenReady: () => Promise.resolve(), getPath: () => 'local-test', isPackaged: false,
    setAppUserModelId: vi.fn(), on: vi.fn(),
  },
  Notification: class {},
  ipcMain: { handle: (key: string, handler: () => Promise<unknown>) => mocks.handlers.set(key, handler), on: vi.fn() },
  Menu: { setApplicationMenu: mocks.setMenu },
  dialog: { showOpenDialog: mocks.pick },
  shell: { openPath: mocks.openPath },
}))

beforeAll(async () => {
  vi.stubEnv('TASKMIND_SERVER_URL', undefined)
  vi.stubEnv('TASKMIND_LIVE_PORT', undefined)
  try {
    await import('../electron/main')
  } finally {
    vi.unstubAllEnvs()
  }
})

it.skipIf(process.platform === 'darwin')('移除默认菜单和原生标题，保留系统窗口控件及独立审批浮窗', () => {
  const [main, approval] = TestWindow.windows
  expect(mocks.setMenu).toHaveBeenCalledWith(null)
  expect(main.options.titleBarStyle).toBe('hidden')
  expect(main.options.titleBarOverlay).toMatchObject({ height: 42 })
  expect(main.options.icon).toMatch(/taskmind\.(ico|png)$/)
  expect(approval.options).toMatchObject({ frame: false, show: false, skipTaskbar: true, focusable: false })
})

it('图标文件包含小尺寸和高 DPI 的独立 PNG 帧', () => {
  const icon = readFileSync(resolve('design/taskmind.ico'))
  const sizes = Array.from({ length: icon.readUInt16LE(4) }, (_, index) => {
    const entry = 6 + index * 16
    const offset = icon.readUInt32LE(entry + 12)
    const width = icon.readUInt32BE(offset + 16)
    expect(icon.subarray(offset + 1, offset + 4).toString()).toBe('PNG')
    expect(width).toBe(icon[entry] || 256)
    expect(icon.readUInt32BE(offset + 20)).toBe(width)
    return width
  })
  expect(sizes).toEqual(expect.arrayContaining([16, 24, 32, 48, 64, 128, 256]))
})

it('编辑快捷键保留，应用快捷键和输入法编辑交给渲染进程', () => {
  const key = (key: string, extra: Partial<Input> = {}) =>
    editingAction({ type: 'keyDown', control: true, meta: false, alt: false, shift: false, isComposing: false, key, ...extra })
  expect(['a', 'C', 'x', 'v', 'z', 'y'].map(k => key(k))).toEqual(['selectAll', 'copy', 'cut', 'paste', 'undo', 'redo'])
  expect(key('Z', { shift: true })).toBe('redo')
  expect(key('v', { isComposing: true })).toBeUndefined()
  expect(key('v', { alt: true })).toBeUndefined()
  expect(key('k')).toBeUndefined()
  expect(key('Enter')).toBeUndefined()
})

it('只向两扇窗口各自的本地 RPC 添加对应凭据，子帧和其他页面无法获取', () => {
  const [main, approval] = TestWindow.windows
  expect(mocks.request).toHaveBeenCalledTimes(1)
  const check = (win: TestWindow, overrides: Partial<OnBeforeSendHeadersListenerDetails> = {}) => {
    const done = vi.fn()
    mocks.request.mock.calls[0][1]({
      webContentsId: win.webContents.id, frame: win.webContents.mainFrame,
      resourceType: 'webSocket', url: 'ws://127.0.0.1:8421/rpc',
      requestHeaders: { 'X-TaskMind-Approval': 'old', 'x-taskmind-desktop': 'old' }, ...overrides,
    }, done)
    return done.mock.calls[0][0].requestHeaders
  }
  expect(check(main)).toEqual({ 'X-TaskMind-Desktop': 'a'.repeat(64) })
  expect(check(approval)).toEqual({ 'X-TaskMind-Approval': 'a'.repeat(64) })
  expect(check(main, { url: 'ws://localhost/rpc?debug=1' })).toEqual({})
  expect(check(main, { url: 'ws://example.com/rpc' })).toEqual({})
  expect(check(approval, { webContentsId: 3124 })).toEqual({})
  expect(check(approval, { frame: main.webContents.mainFrame as Electron.WebFrameMain })).toEqual({})
  const original = approval.url
  try {
    approval.url = original + '?other'
    expect(check(approval)).toEqual({})
    approval.url = main.url
    expect(check(approval)).toEqual({})
  } finally {
    approval.url = original
  }
})

it('原生文件夹选择和打开仅供主窗口顶层页面使用，拒绝路径伪装和普通文件', async () => {
  const [main, approval] = TestWindow.windows
  const event = (win: TestWindow) => ({ sender: win.webContents, senderFrame: win.webContents.mainFrame })
  const pick = mocks.handlers.get('taskmind:pick-workspace-directory')!
  const open = mocks.handlers.get('taskmind:open-workspace-directory')!
  await expect(pick(event(approval))).rejects.toThrow()
  expect(mocks.pick).not.toHaveBeenCalled()
  mocks.pick.mockResolvedValueOnce({ canceled: true, filePaths: [] })
  expect(await pick(event(main))).toBeNull()
  const directory = await workspaceDirectory(process.cwd())
  expect(directory).toBeTruthy()
  mocks.pick.mockResolvedValueOnce({ canceled: false, filePaths: [directory] })
  expect(await pick(event(main))).toBe(directory)
  expect(mocks.pick).toHaveBeenCalledWith(main, expect.objectContaining({ properties: ['openDirectory', 'dontAddToRecent'] }))
  expect(await open(event(approval), directory)).toBe(false)
  expect(await open({ ...event(main), senderFrame: {} }, directory)).toBe(false)
  for (const value of [null, 'file:///C:/', './', 'https://example.com', resolve('index.html')]) {
    expect(await open(event(main), value)).toBe(false)
  }
  expect(mocks.openPath).not.toHaveBeenCalled()
  expect(await open(event(main), directory)).toBe(true)
  expect(mocks.openPath).toHaveBeenCalledWith(directory)
})

it('只接受 Windows 盘符绝对路径，拒绝 UNC、设备名、备用数据流及相对盘符', () => {
  expect(isLocalAbsolute('D:/工作 目录', true)).toBe(true)
  for (const path of ['//server/share', '//?/C:/temp', 'C:test', '/temp', 'D:/test:stream', 'C:/dir\0']) {
    expect(isLocalAbsolute(path, true)).toBe(false)
  }
})

it('源码入口已启动本地 Host 时忽略环境中的服务器地址', async () => {
  vi.resetModules()
  vi.stubEnv('TASKMIND_LIVE_PORT', '8421')
  vi.stubEnv('TASKMIND_SERVER_URL', 'https://server.example')
  const before = TestWindow.windows.length
  try {
    await import('../electron/main')
    const windows = TestWindow.windows.slice(before)
    expect(windows).toHaveLength(2)
    expect(windows[0].options.webPreferences?.additionalArguments).toEqual(['--taskmind-host-port=8421'])
    expect(mocks.handlers.has('taskmind:governed')).toBe(false)
  } finally {
    vi.unstubAllEnvs()
  }
})

import { app, BrowserWindow, dialog, ipcMain, Menu } from 'electron'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { ClientError, GovernedClient, safeError, serverOrigin } from './governedClient'
import { attachEditingShortcuts } from './windowChrome'

export function startServerWindow(icon: string): void {
  const client = new GovernedClient()
  const document = pathToFileURL(path.join(__dirname, '..', '..', 'dist', 'index.html')).href
  let win: BrowserWindow | null = null
  let closing = false
  let url = ''
  try {
    url = serverOrigin(process.env.TASKMIND_SERVER_URL || 'http://127.0.0.1:8765')
  } catch { /* Invalid or credential-bearing URLs must not reach the renderer. */ }

  app.setPath('userData', path.join(app.getPath('appData'), 'TaskMind Server Client'))
  if (!app.requestSingleInstanceLock()) {
    app.quit()
    return
  }
  app.on('second-instance', () => {
    if (win && !win.isDestroyed()) {
      if (win.isMinimized()) win.restore()
      win.show()
      win.focus()
    }
  })
  app.on('before-quit', event => {
    if (closing) return
    event.preventDefault()
    closing = true
    void client.logout().catch(() => {}).finally(() => app.quit())
  })

  ipcMain.handle('taskmind:governed', async (event, action, ...args) => {
    const owner = win
    const trusted = () => owner && owner === win && !closing && !owner.isDestroyed() &&
      event.sender === owner.webContents && event.senderFrame === owner.webContents.mainFrame &&
      owner.webContents.getURL() === document && event.senderFrame.url === document
    try {
      if (!owner || !trusted()) throw new ClientError('请在服务器主窗口操作。')
      let value: unknown
      switch (action) {
        case 'login':
          value = await client.login(args[0], args[1], args[2])
          break
        case 'logout':
          value = await client.logout()
          break
        case 'rpc':
          value = await client.rpc(args[0], args[1], args[2])
          break
        case 'download':
          value = await client.download(args[0], async () => {
            if (!trusted()) return
            const result = await dialog.showSaveDialog(owner, {
              title: '保存服务器产物', defaultPath: 'TaskMind-' + args[0] + '.txt',
              properties: ['dontAddToRecent', 'showOverwriteConfirmation'],
            })
            if (!result.canceled && trusted()) return result.filePath
          }, args[1])
          break
        default:
          throw new ClientError('不支持的操作。')
      }
      if (!trusted()) throw new ClientError('窗口已切换。')
      return { ok: true, value }
    } catch (error) {
      return { ok: false, message: safeError(error) }
    }
  })

  void app.whenReady().then(() => {
    if (process.platform === 'win32') app.setAppUserModelId('TaskMind.ServerClient')
    Menu.setApplicationMenu(null)
    const window = new BrowserWindow({
      width: 1440, height: 860, minWidth: 1100, minHeight: 640,
      title: 'TaskMind Server', icon, show: false,
      webPreferences: {
        additionalArguments: ['--taskmind-server-url=' + url],
        preload: path.join(__dirname, 'governedPreload.js'),
        sandbox: true, contextIsolation: true, nodeIntegration: false,
        partition: 'taskmind-server',
      },
    })
    win = window
    attachEditingShortcuts(window)
    const contents = window.webContents
    contents.on('will-navigate', event => event.preventDefault())
    contents.setWindowOpenHandler(() => ({ action: 'deny' }))
    contents.session.setPermissionRequestHandler((_source, _permission, callback) => callback(false))
    contents.session.webRequest.onHeadersReceived(
      { urls: ['file://*/*'] },
      (details, callback) => callback({ responseHeaders: {
        ...details.responseHeaders,
        'Content-Security-Policy': [
          "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self' data:; base-uri 'none'; form-action 'none'",
        ],
      } }),
    )
    contents.session.webRequest.onBeforeRequest(
      { urls: ['http://*/*', 'https://*/*', 'ws://*/*', 'wss://*/*'] },
      (_details, callback) => callback({ cancel: true }),
    )
    contents.on('did-start-navigation', (_event, _target, sameDocument, mainFrame) => {
      if (mainFrame && !sameDocument) void client.logout().catch(() => {})
    })
    window.once('ready-to-show', () => window.show())
    window.on('closed', () => {
      win = null
      app.quit()
    })
    void window.loadURL(document).catch(() => {
      dialog.showErrorBox('TaskMind', '服务器界面未能加载，请先完成桌面构建。')
      app.quit()
    })
  })
}

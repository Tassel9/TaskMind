import {
  app,
  BrowserWindow,
  dialog,
  ipcMain,
  Menu,
  Notification,
  screen,
  shell,
} from 'electron'
import path from 'node:path'
import { approvalDocument, attachDesktopSession, isMainDocument } from './desktopSession'
import { showReminder } from './reminder'
import { attachEditingShortcuts } from './windowChrome'
import { workspaceDirectory } from './workspaceDirectory'
import { ManagedHost } from './managedHost'
import { startServerWindow } from './governedWindow'

const DEV_SERVER_URL = process.env.VITE_DEV_SERVER_URL ?? 'http://127.0.0.1:5173'
const livePort = !app.isPackaged ? Number(process.env.TASKMIND_LIVE_PORT) || 0 : 0
const APP_ID = livePort ? 'TaskMind.Source' : 'TaskMind.Desktop'
const APP_ICON = path.join(__dirname, '..', '..', 'design', process.platform === 'win32' ? 'taskmind.ico' : 'taskmind.png')
const integratedTitleBar = process.platform === 'win32' || process.platform === 'linux'
const NOTIFICATION_KINDS = new Set(['approval', 'run', 'artifact'])
const MAX_NOTIFICATION_TITLE = 100
const MAX_NOTIFICATION_BODY = 240
const APPROVAL_WIDTH = 400
const APPROVAL_MIN_HEIGHT = 220
const APPROVAL_MAX_HEIGHT = 560
const APPROVAL_TOP_MARGIN = 28
const APPROVAL_RIGHT_MARGIN = 20

let mainWindow: BrowserWindow | null = null
let approvalWindow: BrowserWindow | null = null
let hostPort = livePort
let managedHost: ManagedHost | null = null
let closing = false
let splash: BrowserWindow | null = null

function hostArguments(): string[] {
  return hostPort ? ['--taskmind-host-port=' + hostPort] : []
}

interface NotificationPayload {
  title: string
  body: string
  kind: string
}

function showMainWindow(): void {
  if (closing) return
  if (splash && !splash.isDestroyed()) {
    splash.show()
    splash.focus()
    return
  }
  if (mainWindow === null || mainWindow.isDestroyed()) {
    createWindow()
    return
  }
  if (mainWindow.isMinimized()) mainWindow.restore()
  mainWindow.show()
  mainWindow.focus()
}

/** 独立浮动审批小窗：无边框、置顶、不抢焦点（showInactive），空闲时隐藏。 */
function createApprovalWindow(): void {
  if (approvalWindow !== null && !approvalWindow.isDestroyed()) return
  const win = new BrowserWindow({
    width: APPROVAL_WIDTH,
    height: APPROVAL_MIN_HEIGHT,
    show: false,
    frame: false,
    // 审批卡片可以接收鼠标点击，但不能成为 前台窗口。
    // 否则点击 Allow 会激活 Electron，app.activate 随即把主窗口置前，
    // 并与 Computer Runtime 恢复目标 App 的动作产生焦点竞态。
    focusable: false,
    acceptFirstMouse: true,
    resizable: false,
    movable: true,
    alwaysOnTop: true,
    skipTaskbar: true,
    fullscreenable: false,
    minimizable: false,
    maximizable: false,
    title: 'TaskMind Approval',
    icon: APP_ICON,
    webPreferences: {
      additionalArguments: hostArguments(),
      preload: path.join(__dirname, 'preload.js'),
      // 安全边界：Renderer 不获得任意 Node 权限。
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      // 窗口隐藏期间保持 RPC / WebSocket 活跃，能实时收到审批事件。
      backgroundThrottling: false,
    },
  })
  approvalWindow = win

  const document = approvalDocument(DEV_SERVER_URL)
  win.webContents.on('will-navigate', (event, url) => {
    if (url !== document) event.preventDefault()
  })
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
  void win.loadURL(document)
  win.webContents.on('did-finish-load', () => {
    console.log('[approval] floating window loaded')
  })

  win.on('closed', () => {
    if (approvalWindow === win) approvalWindow = null
  })
}

/** 把浮窗放到「当前鼠标所在显示器」的右上角（避开系统通知区）。 */
function positionApprovalWindow(): void {
  if (approvalWindow === null || approvalWindow.isDestroyed()) return
  const cursor = screen.getCursorScreenPoint()
  const display = screen.getDisplayNearestPoint(cursor)
  const workArea = display.workArea
  const [width] = approvalWindow.getSize()
  approvalWindow.setPosition(
    workArea.x + workArea.width - width - APPROVAL_RIGHT_MARGIN,
    workArea.y + APPROVAL_TOP_MARGIN,
  )
}

/** 显示/隐藏浮动审批小窗（由浮窗 Renderer 触发）。 */
function setApprovalVisible(visible: boolean): void {
  if (!visible) {
    if (approvalWindow !== null && !approvalWindow.isDestroyed()) {
      approvalWindow.hide()
      console.log('[approval] hide')
    }
    return
  }
  createApprovalWindow()
  if (approvalWindow === null || approvalWindow.isDestroyed()) return
  positionApprovalWindow()
  // showInactive + focusable:false：只显示审批层，目标 App 始终保持前台。
  approvalWindow.showInactive()
  console.log('[approval] show')
}

function createWindow(): void {
  const win = new BrowserWindow({
    width: 1520,
    height: 860,
    minWidth: 1100,
    minHeight: 640,
    title: livePort ? 'TaskMind 开发版' : 'TaskMind',
    show: !app.isPackaged,
    icon: APP_ICON,
    ...(integratedTitleBar ? {
      titleBarStyle: 'hidden' as const,
      titleBarOverlay: { color: '#ffffff', symbolColor: '#292929', height: 42 },
    } : {}),
    webPreferences: {
      additionalArguments: hostArguments(),
      preload: path.join(__dirname, 'preload.js'),
      // 安全边界：Renderer 不获得任意 Node 权限。
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      // 窗口隐藏后仍保持 RPC / WebSocket 活跃，用于审批与完成通知。
      backgroundThrottling: false,
    },
  })
  mainWindow = win
  if (process.platform === 'win32') win.setAppDetails({ appId: APP_ID, appIconPath: APP_ICON })
  if (integratedTitleBar) attachEditingShortcuts(win)
  attachDesktopSession(win, DEV_SERVER_URL, () => approvalWindow, hostPort)

  if (!app.isPackaged) {
    void win.loadURL(DEV_SERVER_URL)
  } else {
    win.once('ready-to-show', () => {
      splash?.destroy()
      splash = null
      win.show()
    })
    // 从 dist-electron/electron 回到桌面根目录再进入 Vite 产物。
    void win.loadFile(path.join(__dirname, '..', '..', 'dist', 'index.html'))
  }

  // 外部链接交给系统浏览器，不在 Electron 内打开。
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (isHttpUrl(url)) void shell.openExternal(url)
    return { action: 'deny' }
  })

  win.on('closed', () => {
    if (mainWindow === win) mainWindow = null
    if ((app.isPackaged || livePort) && !closing) app.quit()
  })
}

function isHttpUrl(value: string): boolean {
  try {
    const protocol = new URL(value).protocol
    return protocol === 'http:' || protocol === 'https:'
  } catch {
    return false
  }
}

// Server windows receive a dedicated preload and no local desktop handlers.
// live.cjs has already started its Host. A global server URL must not replace its UI.
const serverMode = !livePort && (process.argv.includes('--server') || Boolean(process.env.TASKMIND_SERVER_URL))
const desktopIpc = serverMode ? undefined : ipcMain

desktopIpc?.handle('taskmind:open-external', async (_event, url: unknown) => {
  if (typeof url !== 'string' || !isHttpUrl(url)) return false
  await shell.openExternal(url)
  return true
})

function workspaceOwner(event: Electron.IpcMainInvokeEvent): BrowserWindow | null {
  const win = mainWindow
  if (!win || win.isDestroyed() || event.sender !== win.webContents ||
      event.senderFrame !== win.webContents.mainFrame ||
      !isMainDocument(win.webContents.getURL(), DEV_SERVER_URL)) return null
  return win
}

desktopIpc?.handle('taskmind:pick-workspace-directory', async event => {
  const win = workspaceOwner(event)
  if (!win) throw new Error('请在 TaskMind 主窗口选择工作区。')
  const { canceled, filePaths } = await dialog.showOpenDialog(win, {
    title: '选择工作区文件夹',
    properties: ['openDirectory', 'dontAddToRecent'],
  })
  if (canceled || !filePaths.length || workspaceOwner(event) !== win) return null
  const directory = await workspaceDirectory(filePaths[0])
  if (!directory) throw new Error('请选择有效的本机文件夹。')
  return directory
})

desktopIpc?.handle('taskmind:open-workspace-directory', async (event, value: unknown) => {
  const win = workspaceOwner(event)
  if (!win) return false
  const directory = await workspaceDirectory(value)
  if (!directory || workspaceOwner(event) !== win) return false
  return (await shell.openPath(directory)) === ''
})

desktopIpc?.handle('taskmind:pick-workspace-file', async (event, root: unknown) => {
  const win = workspaceOwner(event)
  if (!win || typeof root !== 'string' || !path.isAbsolute(root) || /^[\\/]{2}/.test(root)) {
    throw new Error('无效的本地工作区。')
  }
  const { canceled, filePaths } = await dialog.showOpenDialog(win, {
    title: '选择工作区内要核对的文件',
    defaultPath: root,
    properties: ['openFile', 'dontAddToRecent'],
  })
  if (canceled || !filePaths.length) return null
  const relative = path.relative(root, filePaths[0])
  if (!relative || relative === '..' || relative.startsWith('..' + path.sep) ||
      path.isAbsolute(relative)) {
    throw new Error('请选择工作区内的文件。')
  }
  return relative.split(path.sep).join('/')
})

// 只在系统报告展示后确认。超时或平台不支持时保留投递未知。
desktopIpc?.handle('taskmind:show-reminder', (event, link: unknown) => {
  if (event.sender !== mainWindow?.webContents || event.senderFrame !== event.sender.mainFrame) return false
  return showReminder(link, target => {
    showMainWindow()
    const contents = mainWindow?.webContents
    if (!contents || contents.isDestroyed()) return
    const send = () => {
      if (!contents.isDestroyed() && contents === mainWindow?.webContents) {
        contents.send('taskmind:reminder-click', target)
      }
    }
    if (contents.isLoadingMainFrame() || !contents.getURL()) contents.once('did-finish-load', send)
    else send()
  })
})

desktopIpc?.on('taskmind:notify', (_event, payload: unknown) => {
  if (!payload || typeof payload !== 'object' || !Notification.isSupported()) return
  const value = payload as Partial<NotificationPayload>
  if (
    typeof value.title !== 'string' ||
    typeof value.body !== 'string' ||
    typeof value.kind !== 'string' ||
    !NOTIFICATION_KINDS.has(value.kind)
  ) return

  const notification = new Notification({
    icon: APP_ICON,
    title: value.title.slice(0, MAX_NOTIFICATION_TITLE),
    body: value.body.slice(0, MAX_NOTIFICATION_BODY),
  })
  notification.on('click', showMainWindow)
  notification.show()
})

desktopIpc?.on('taskmind:approval-set-visible', (_event, visible: unknown) => {
  if (visible !== true && visible !== false) return
  setApprovalVisible(visible)
})

desktopIpc?.on('taskmind:approval-set-size', (_event, height: unknown) => {
  if (approvalWindow === null || approvalWindow.isDestroyed()) return
  if (typeof height !== 'number' || !Number.isFinite(height)) return
  const clamped = Math.min(
    APPROVAL_MAX_HEIGHT,
    Math.max(APPROVAL_MIN_HEIGHT, Math.round(height)),
  )
  const [width] = approvalWindow.getSize()
  approvalWindow.setContentSize(width, clamped)
})

async function openDesktop(): Promise<void> {
  if (process.platform === 'win32') app.setAppUserModelId(APP_ID)
  if (integratedTitleBar) Menu.setApplicationMenu(null)
  if (app.isPackaged) {
    splash = new BrowserWindow({
      width: 380, height: 198, frame: false, resizable: false, center: true,
      title: 'TaskMind', icon: APP_ICON, backgroundColor: '#fafbff',
      webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false },
    })
    splash.on('closed', () => {
      if (!mainWindow && !closing) app.quit()
    })
    void splash.loadFile(path.join(__dirname, '..', '..', 'design', 'startup.html'))
    managedHost = new ManagedHost(() => {
      dialog.showErrorBox('TaskMind', '本机服务已退出。请重新打开 TaskMind。')
      app.quit()
    })
    try {
      hostPort = await managedHost.start(process.resourcesPath)
    } catch {
      if (!closing) {
        dialog.showErrorBox('TaskMind 无法启动', '本机服务未能启动。请检查是否还有客户端正在退出，稍后再试。')
        app.quit()
      }
      return
    }
    if (closing) return
  }
  createWindow()
  // 浮窗常驻（隐藏），保持 WS 订阅，审批到来时立即弹出。
  createApprovalWindow()
  app.on('activate', () => {
    // 点击审批浮窗可能激活 Electron；此时绝不能把主窗口带到前台。
    if (approvalWindow !== null && approvalWindow.isVisible()) return
    showMainWindow()
  })
}

if (serverMode) {
  startServerWindow(APP_ICON)
} else if (app.isPackaged && !app.requestSingleInstanceLock()) {
  app.quit()
} else {
  if (app.isPackaged || livePort) {
    app.on('second-instance', () => {
      if (app.isReady() && (mainWindow || splash)) showMainWindow()
    })
    app.on('before-quit', event => {
      if (!managedHost) return
      event.preventDefault()
      if (closing) return
      closing = true
      mainWindow?.hide()
      approvalWindow?.hide()
      void managedHost.close().finally(() => {
        managedHost = null
        app.quit()
      })
    })
  }
  void app.whenReady().then(openDesktop)
}

app.on('window-all-closed', () => {
  if (!serverMode) app.quit()
})

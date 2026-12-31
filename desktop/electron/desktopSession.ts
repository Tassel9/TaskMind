import { app, type BrowserWindow } from 'electron'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

export function isMainDocument(value: string, devUrl: string): boolean {
  try {
    const document = app.isPackaged
      ? pathToFileURL(path.join(__dirname, '..', '..', 'dist', 'index.html'))
      : new URL(devUrl)
    const url = new URL(value)
    return !url.username && !url.password && url.protocol === document.protocol &&
      url.host === document.host && url.pathname === document.pathname
  } catch {
    return false
  }
}

export function approvalDocument(devUrl: string): string {
  return app.isPackaged
    ? pathToFileURL(path.join(__dirname, '..', '..', 'dist', 'approval.html')).href
    : new URL('approval.html', devUrl).href
}

/** Electron 两扇窗共用一个 session，同一事件只能注册一个 webRequest 监听。 */
export function attachDesktopSession(
  win: BrowserWindow, devUrl: string, getApproval: () => BrowserWindow | null,
  hostPort = 0,
): void {
  const contents = win.webContents
  contents.on('will-navigate', (event, url) => {
    if (!isMainDocument(url, devUrl)) event.preventDefault()
  })
  const directory = path.join(
    process.env.LOCALAPPDATA || path.join(app.getPath('home'), '.local', 'share'),
    'TaskMind', 'sessions',
  )
  contents.session.webRequest.onBeforeSendHeaders(
    { urls: ['ws://127.0.0.1/*', 'ws://localhost/*'] },
    (details, callback) => {
      const headers = details.requestHeaders
      const url = new URL(details.url)
      for (const name of Object.keys(headers)) {
        if (/^x-taskmind-(desktop|approval)$/i.test(name)) delete headers[name]
      }
      const approval = getApproval()
      const popup = approval && !approval.isDestroyed() ? approval.webContents : null
      const from = (source: Electron.WebContents) => !source.isDestroyed() &&
        details.webContentsId === source.id &&
        (!details.frame || details.frame === source.mainFrame)
      const header = from(contents) && isMainDocument(contents.getURL(), devUrl)
        ? 'X-TaskMind-Desktop'
        : popup && from(popup) && popup.getURL() === approvalDocument(devUrl) ? 'X-TaskMind-Approval' : null
      if (header && details.resourceType === 'webSocket' && url.protocol === 'ws:' &&
          (!hostPort || url.port === String(hostPort)) &&
          (url.hostname === '127.0.0.1' || url.hostname === 'localhost') &&
          url.pathname === '/rpc' && !url.search && !url.username && !url.password) {
        try {
          const token = readFileSync(path.join(directory, (url.port || '80') + '.token'), 'ascii')
          if (/^[a-f0-9]{64}$/.test(token)) headers[header] = token
        } catch {
          // Standalone browser and older hosts keep ordinary RPC access.
        }
      }
      callback({ requestHeaders: headers })
    },
  )
}

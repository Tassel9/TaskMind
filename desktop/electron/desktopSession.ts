import { app, type BrowserWindow } from 'electron'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

/** Only the main window may attach the per-launch proof to a local Host. */
export function attachDesktopSession(win: BrowserWindow, devUrl: string): void {
  const contents = win.webContents
  const document = app.isPackaged
    ? pathToFileURL(path.join(__dirname, '..', '..', 'dist', 'index.html'))
    : new URL(devUrl)
  const isMainDocument = (value: string): boolean => {
    try {
      const url = new URL(value)
      return url.protocol === document.protocol && url.host === document.host &&
        url.pathname === document.pathname
    } catch {
      return false
    }
  }
  contents.on('will-navigate', (event, url) => {
    if (!isMainDocument(url)) event.preventDefault()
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
      if (!contents.isDestroyed() && details.resourceType === 'webSocket' &&
          details.webContentsId === contents.id && isMainDocument(contents.getURL()) &&
          url.pathname === '/rpc' && !url.search && !url.username && !url.password) {
        try {
          const token = readFileSync(path.join(directory, (url.port || '80') + '.token'), 'ascii')
          if (/^[a-f0-9]{64}$/.test(token)) headers['X-TaskMind-Desktop'] = token
        } catch {
          // Standalone browser and older hosts keep ordinary RPC access.
        }
      }
      callback({ requestHeaders: headers })
    },
  )
}

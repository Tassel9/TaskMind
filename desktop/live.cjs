// This entry point runs from the checkout only. The installer uses electron/main.ts.
const { app, BrowserWindow, dialog } = require('electron')
const { execFile } = require('node:child_process')
const { existsSync } = require('node:fs')
const path = require('node:path')
const { promisify } = require('node:util')

const backend = path.resolve(__dirname, '..', 'backend')
const title = 'TaskMind 开发版'
const compiled = path.join(__dirname, 'dist-electron', 'electron')
app.setName(title)
app.setPath('userData', path.join(app.getPath('appData'), 'TaskMind Source'))
let splash
let vite
let host
let port = 0
let closing = false
let stopped = false

async function compileElectron() {
  await promisify(execFile)(process.execPath, [
    require.resolve('typescript/bin/tsc'), '-p', 'tsconfig.electron.json', '--noEmitOnError',
  ], { cwd: __dirname, windowsHide: true, env: { ...process.env, ELECTRON_RUN_AS_NODE: '1' } })
}

function fail(message, error) {
  if (closing) return
  console.error(error?.stdout || error?.message || message)
  dialog.showErrorBox(title, message)
  app.quit()
}

function onHostExit(code) {
  if (closing) return
  if (code === 75) {
    // Reuse the loopback port. Both renderers reconnect with a fresh desktop session.
    void startHost().catch(error => fail('本地服务重载失败，请重新打开开发版。', error))
  } else if (code === 76) {
    app.relaunch()
    app.quit()
  } else {
    fail('本地服务已退出。请检查后端代码后重新打开开发版。')
  }
}

async function startHost() {
  const { ManagedHost } = require(path.join(compiled, 'managedHost.js'))
  while (!closing) {
    host = new ManagedHost(onHostExit)
    try {
      port = await host.startSource(backend, port)
      return
    } catch (error) {
      if (closing) return
      console.error(error.message)
      // Release only this launcher's failed child before retrying on the same port.
      await host.close()
      if (closing) return
      const { response } = await dialog.showMessageBox({
        type: 'warning', title, message: '开发版未能启动本地服务',
        detail: '如果你手动运行过 python -m app.server（默认端口 8000），它可能正在使用同一份源码数据库。'
          + '请确认任务已结束，在原终端按 Ctrl+C 关闭该服务，然后点击“重试”。请保留 .owner.lock 文件。\n\n'
          + '如果没有其他服务，请检查 backend/.venv 和 requirements.txt 中的依赖。',
        buttons: ['重试', '退出开发版'], defaultId: 0, cancelId: 1,
      })
      if (response !== 0) return app.quit()
    }
  }
}

async function launch() {
  const python = path.join(backend, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python')
  if (!existsSync(python)) return fail('请先在 backend/.venv 中安装 requirements.txt 所列依赖。')
  splash = new BrowserWindow({
    title, width: 380, height: 198, frame: false, resizable: false, center: true,
    icon: path.join(__dirname, 'design', 'taskmind.ico'),
    webPreferences: { sandbox: true, contextIsolation: true, nodeIntegration: false },
  })
  splash.on('closed', () => { if (splash && !closing) app.quit() })
  await splash.loadFile(path.join(__dirname, 'design', 'startup.html'))
  process.env.VITE_TASKMIND_LIVE = '1'
  process.env.VITE_DEV_SERVER_URL = 'http://127.0.0.1:5173'
  const { createServer } = await import('vite')
  vite = await createServer({ root: __dirname, server: {
    host: '127.0.0.1', port: 5173, strictPort: true, cors: false,
  } })
  // Never load an already-running web server into a privileged desktop window.
  await vite.listen()
  await compileElectron()
  if (closing) return
  await startHost()
  if (closing || !port) return
  process.env.TASKMIND_LIVE_PORT = String(port)
  app.once('browser-window-created', (_, win) => {
    win.on('page-title-updated', event => event.preventDefault())
    win.once('ready-to-show', () => {
      win.setTitle(title)
      const starting = splash
      splash = null
      starting?.destroy()
    })
  })
  require(path.join(compiled, 'main.js'))
}

if (!app.requestSingleInstanceLock()) {
  app.quit()
} else {
  app.on('second-instance', () => splash?.focus())
  app.on('before-quit', event => {
    if (stopped) return
    event.preventDefault()
    if (closing) return
    closing = true
    for (const win of BrowserWindow.getAllWindows()) win.hide()
    void Promise.allSettled([vite?.close(), host?.close()]).then(() => {
      stopped = true
      app.quit()
    })
  })
  void app.whenReady().then(launch).catch(error => fail(
    '启动失败。请检查 5173 端口是否被占用，或在 desktop 下运行 npm run live 查看错误。', error,
  ))
}

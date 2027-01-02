import { spawn, type ChildProcess } from 'node:child_process'
import path from 'node:path'
import { createInterface } from 'node:readline'
import { setTimeout as delay } from 'node:timers/promises'

export class ManagedHost {
  private child: ChildProcess | null = null
  private closing = false
  private ready = false

  constructor(private readonly onExit: (code: number | null) => void) {}

  start(resources: string): Promise<number> {
    return this.launch(path.join(resources, 'backend'), path.join(resources, 'runtime', 'python.exe'),
      ['-I'], 0, { TASKMIND_DESKTOP_MANAGED: '1', TIKTOKEN_CACHE_DIR: path.join(resources, 'encodings') })
  }

  startSource(backend: string, port: number): Promise<number> {
    const python = path.join(backend, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python')
    // Ignore timestamps from a previous interpreter's bytecode cache during rapid saves.
    return this.launch(backend, python, ['-X', 'pycache_prefix=.taskmind/live-cache'], port,
      { TASKMIND_DESKTOP_MANAGED: 'source' })
  }

  private async launch(backend: string, python: string, flags: string[], requestedPort: number,
    environment: NodeJS.ProcessEnv): Promise<number> {
    const child = spawn(python,
      [...flags, '-B', '-X', 'utf8', '-u', '-m', 'app.server', '--host', '127.0.0.1', '--port', String(requestedPort)], {
        cwd: backend,
        windowsHide: true,
        stdio: ['pipe', 'pipe', 'ignore'],
        env: {
          ...process.env,
          ...environment,
          TASKMIND_WIN_HELPER_PYTHON: python,
        },
      })
    this.child = child
    child.stdin.on('error', () => {}) // The Host can exit before its parent.
    const lines = createInterface({ input: child.stdout })
    let port = 0
    lines.on('line', line => {
      const match = /^TASKMIND_PORT=(\d{1,5})$/.exec(line)
      if (match && !port) port = Number(match[1])
    })
    const ended = (code: number | null) => {
      if (this.child !== child) return
      this.child = null
      if (!this.closing && this.ready) this.onExit(code)
    }
    child.once('exit', ended)
    child.once('error', () => ended(null))

    const until = Date.now() + 60000
    while (this.child && !this.closing && Date.now() < until) {
      if (port > 0 && port <= 65535) {
        try {
          const res = await fetch('http://127.0.0.1:' + port + '/health', {
            signal: AbortSignal.timeout(1200), redirect: 'error',
          })
          const body = await res.json() as { status?: string }
          if (this.child === child && !this.closing && res.ok && body.status === 'ok') {
            this.ready = true
            return port
          }
        } catch { /* Wait until the startup transaction finishes. */ }
      }
      await delay(160)
    }
    throw new Error('TaskMind 本机服务未能启动')
  }

  async close(): Promise<void> {
    this.closing = true
    const child = this.child
    if (!child) return
    await new Promise<void>(resolve => {
      const timeout = setTimeout(() => {
        // Only the child created here is owned by this instance.
        if (this.child === child) child.kill()
        resolve()
      }, 15000)
      child.once('exit', () => { clearTimeout(timeout); resolve() })
      child.stdin?.end()
    })
  }
}

import { spawn, type ChildProcess } from 'node:child_process'
import path from 'node:path'
import { createInterface } from 'node:readline'
import { setTimeout as delay } from 'node:timers/promises'

export class ManagedHost {
  private child: ChildProcess | null = null
  private closing = false
  private ready = false

  constructor(private readonly onFailure: () => void) {}

  async start(resources: string): Promise<number> {
    const runtime = path.join(resources, 'runtime')
    const child = spawn(path.join(runtime, 'python.exe'),
      ['-I', '-B', '-X', 'utf8', '-u', '-m', 'app.server', '--host', '127.0.0.1', '--port', '0'], {
        cwd: path.join(resources, 'backend'),
        windowsHide: true,
        stdio: ['pipe', 'pipe', 'ignore'],
        env: {
          ...process.env,
          TASKMIND_DESKTOP_MANAGED: '1',
          TASKMIND_WIN_HELPER_PYTHON: path.join(runtime, 'python.exe'),
          TIKTOKEN_CACHE_DIR: path.join(resources, 'encodings'),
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
    const ended = () => {
      if (this.child !== child) return
      this.child = null
      if (!this.closing && this.ready) this.onFailure()
    }
    child.once('exit', ended)
    child.once('error', ended)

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

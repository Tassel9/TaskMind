import { EventEmitter } from 'node:events'
import path from 'node:path'
import { PassThrough } from 'node:stream'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { ManagedHost } from '../electron/managedHost'

const spawn = vi.hoisted(() => vi.fn())
vi.mock('node:child_process', () => ({ spawn }))

function fixture() {
  const child = Object.assign(new EventEmitter(), {
    stdin: new PassThrough(), stdout: new PassThrough(), kill: vi.fn(),
  })
  spawn.mockReturnValue(child)
  return child
}

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ status: 'ok' })))
})

afterEach(() => {
  spawn.mockReset()
  vi.unstubAllGlobals()
})

it('源码模式启动虚拟环境，重载沿用端口并把退出状态通知启动器', async () => {
  const child = fixture()
  const exit = vi.fn()
  const launch = new ManagedHost(exit).startSource('backend', 18942)
  const [exe, args, options] = spawn.mock.calls[0]
  expect(exe).toBe(path.join('backend', '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python'))
  expect(options.cwd).toBe('backend')
  expect(options.env.TASKMIND_DESKTOP_MANAGED).toBe('source')
  expect(args.slice(-4)).toEqual(['--host', '127.0.0.1', '--port', '18942'])
  child.stdout.write('TASKMIND_PORT=18942\n')
  expect(await launch).toBe(18942)
  child.emit('exit', 75)
  expect(exit).toHaveBeenCalledWith(75)
})

it('安装版保持内置运行时和独立数据路径，关窗后正常退出不触发重启', async () => {
  const child = fixture()
  const exit = vi.fn()
  const host = new ManagedHost(exit)
  const launch = host.start('resources')
  const [exe, args, options] = spawn.mock.calls[0]
  expect(exe).toBe(path.join('resources', 'runtime', 'python.exe'))
  expect(args[0]).toBe('-I')
  expect(args.at(-1)).toBe('0')
  expect(options.env.TASKMIND_DESKTOP_MANAGED).toBe('1')
  expect(options.env.TIKTOKEN_CACHE_DIR).toBe(path.join('resources', 'encodings'))
  child.stdout.write('TASKMIND_PORT=19011\n')
  expect(await launch).toBe(19011)
  child.stdin.on('finish', () => child.emit('exit', 0))
  await host.close()
  expect(exit).not.toHaveBeenCalled()
  expect(child.kill).not.toHaveBeenCalled()
})

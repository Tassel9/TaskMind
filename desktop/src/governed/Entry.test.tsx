// @vitest-environment happy-dom
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

const loaded = vi.hoisted(() => ({ local: vi.fn(), rpc: vi.fn() }))
vi.mock('../App', () => {
  loaded.local()
  return { default: () => <main>本机工作区</main> }
})
vi.mock('../rpc', () => {
  loaded.rpc()
  return { rpcClient: {} }
})

afterEach(() => {
  cleanup()
  vi.doUnmock('react-dom/client')
  vi.unstubAllGlobals()
  vi.resetModules()
  vi.clearAllMocks()
})

it('服务器入口在加载本机 App 和 RPC 之前分流', async () => {
  vi.stubGlobal('taskmind', { governed: { url: 'https://example.test' } })
  vi.doMock('react-dom/client', () => ({ default: { createRoot: () => ({ render }) } }))
  await import('../main')
  await screen.findByRole('button', { name: '登录' })
  expect(loaded.local).not.toHaveBeenCalled()
  expect(loaded.rpc).not.toHaveBeenCalled()
})

it('普通桌面继续使用原有入口', async () => {
  vi.stubGlobal('taskmind', { platform: 'win32' })
  vi.doMock('react-dom/client', () => ({ default: { createRoot: () => ({ render }) } }))
  await import('../main')
  await screen.findByText('本机工作区')
  expect(loaded.local).toHaveBeenCalledOnce()
})

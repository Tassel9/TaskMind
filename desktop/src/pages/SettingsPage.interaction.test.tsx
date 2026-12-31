// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { version } from '../../package.json'
import SettingsPage from './SettingsPage'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

const latest = 'https://github.com/Tassel9/TaskMind/releases/latest'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  call.mockReset()
})

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><SettingsPage /></QueryClientProvider>)
  expect(screen.getByText('v' + version)).toBeTruthy()
  return screen.getByRole('button', { name: '查看新版本' })
}

it('通用页使用客户端打包版本，点击才打开固定的 GitHub 发布页', async () => {
  const openExternal = vi.fn().mockResolvedValue(true)
  vi.stubGlobal('taskmind', { platform: 'win32', openExternal })
  call.mockResolvedValue({ version: 'host-only', model: 'local-model' })
  const button = mount()
  await screen.findByText('local-model')
  expect(screen.queryByText(/host-only/)).toBeNull()
  expect(openExternal).not.toHaveBeenCalled()
  fireEvent.click(button)
  expect(openExternal.mock.calls).toEqual([[latest]])
  expect(call.mock.calls).toEqual([['system.info', {}]])
})

it('本地服务离线时仍可查看版本，浏览器打不开时显示可复制的网址', async () => {
  vi.stubGlobal('taskmind', { platform: 'win32', openExternal: vi.fn().mockRejectedValue(new Error()) })
  call.mockRejectedValue(new Error('offline'))
  const button = mount()
  await screen.findByText('无法连接 TaskMind Host')
  fireEvent.click(button)
  await screen.findByText('无法打开浏览器，请手动访问 ' + latest)
})

it('网页模式在新标签页打开版本链接', () => {
  const open = vi.fn()
  vi.stubGlobal('open', open)
  call.mockResolvedValue({})
  fireEvent.click(mount())
  expect(open.mock.calls).toEqual([[latest, '_blank', 'noopener,noreferrer']])
})

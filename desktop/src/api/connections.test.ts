import { expect, it, vi } from 'vitest'

import { bindQQMail, canBindQQMail } from './connections'

const config = vi.hoisted(() => ({ RPC_URL: '' }))
const call = vi.hoisted(() => vi.fn())
vi.mock('./config', () => config)
vi.mock('../rpc', () => ({ rpcClient: { call } }))

it.each(['ws://127.0.0.1:8000/rpc', 'ws://localhost:8001/rpc'])('允许本机桌面连接 %s', url => {
  config.RPC_URL = url
  expect(canBindQQMail()).toBe(true)
})

it.each(['ws://remote.example/rpc', 'ws://127.0.0.1.example/rpc', 'ws://user@localhost/rpc',
  'ws://localhost/rpc?other=1', 'ws://localhost/other/rpc', 'invalid'])('阻止向非本机桌面端点提交邮箱凭据 %s', async url => {
  config.RPC_URL = url
  await expect(bindQQMail('fixture', 'fake')).rejects.toThrow('本机')
  expect(call).not.toHaveBeenCalled()
})

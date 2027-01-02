// @vitest-environment happy-dom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { rpcClient } from '../rpc'
import { useComputerApprovalQueue } from './ComputerApprovalPopup'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function mountQueue() {
  let status!: (connected: boolean) => void
  vi.spyOn(rpcClient, 'connect').mockImplementation(() => {})
  vi.spyOn(rpcClient, 'setStatusListener').mockImplementation((listener) => {
    status = listener
    return () => {}
  })
  const call = vi.spyOn(rpcClient, 'call')
  const { result } = renderHook(useComputerApprovalQueue)
  return { result, call, connection: (connected: boolean) => act(async () => status(connected)) }
}

const a = { id: 'a', run_id: 'run-a', ui_scope: 'desktop', status: 'pending' }
const b = { ...a, id: 'b', run_id: 'run-b' }

it('A 工作区批准后执行中断线，重连后只展示 B 工作区的待审批项', async () => {
  const { result, call, connection } = mountQueue()
  call.mockResolvedValueOnce({ approvals: [a, { ...a, id: 'queued-a' }] })
    .mockResolvedValueOnce({ approval: { ...a, status: 'approved' } })
    .mockResolvedValueOnce({ approvals: [b] })

  await connection(true)
  await act(async () => result.current.resolve('approve'))
  expect(result.current.phase).toBe('executing')
  expect(result.current.queue).toHaveLength(2)
  await connection(false)
  expect(result.current.active).toBeNull()
  expect(result.current.queue).toEqual([])

  await connection(true)
  expect(result.current.phase).toBe('pending')
  expect(result.current.active).toEqual(b)
  expect(result.current.queue).toEqual([b])
})

it('旧连接迟到的审批列表不能覆盖新工作区', async () => {
  const { result, call, connection } = mountQueue()
  let finish!: () => void
  call.mockReturnValueOnce(new Promise((resolve) => {
    finish = () => resolve({ approvals: [a] })
  })).mockResolvedValueOnce({ approvals: [b] })
  await connection(true)
  await connection(false)
  await connection(true)
  await act(async () => finish())
  expect(result.current.queue).toEqual([b])
})

it('旧连接的提交失败不能把新工作区的审批置为错误', async () => {
  const { result, call, connection } = mountQueue()
  let fail!: () => void
  call.mockResolvedValueOnce({ approvals: [a] })
    .mockReturnValueOnce(new Promise((_, reject) => {
      fail = () => reject(new Error('旧连接已断开'))
    }))
    .mockResolvedValueOnce({ approvals: [b] })
  await connection(true)
  act(() => { void result.current.resolve('approve') })
  await connection(false)
  await connection(true)
  await act(async () => fail())
  expect(result.current.active).toEqual(b)
  expect(result.current.phase).toBe('pending')
  expect(result.current.error).toBeNull()
})

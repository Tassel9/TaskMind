import { beforeEach, describe, expect, it, vi } from 'vitest'

const { callMock } = vi.hoisted(() => ({ callMock: vi.fn() }))

vi.mock('../rpc', () => ({ rpcClient: { call: callMock } }))

import {
  previewArtifact,
  saveArtifact,
  getArtifact,
  listArtifacts,
} from './artifacts'

describe('artifact api', () => {
  beforeEach(() => callMock.mockReset())

  it('artifact.list 映射筛选参数', async () => {
    callMock.mockResolvedValue({ artifacts: [] })
    await listArtifacts({ runId: 'run-1', conversationId: 'conv-1', limit: 12 })
    expect(callMock).toHaveBeenCalledWith('artifact.list', {
      run_id: 'run-1',
      conversation_id: 'conv-1',
      limit: 12,
    })
  })

  it('artifact.get 使用 opaque id', async () => {
    callMock.mockResolvedValue({ artifact: { id: 'abc' } })
    await getArtifact('abc')
    expect(callMock).toHaveBeenCalledWith('artifact.get', { id: 'abc' })
  })

  it('预览和保存只传文件编号和预期工作区', async () => {
    const id = 'a'.repeat(32)
    await previewArtifact(id, '/work')
    await saveArtifact(id, '/work')
    expect(callMock.mock.calls).toEqual([
      ['artifact.preview', { id, workspace_root: '/work' }],
      ['artifact.save', { id, workspace_root: '/work' }],
    ])
  })
})

// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { Artifact } from '../api/artifacts'
import { useToastsStore } from '../stores/toasts'
import { ArtifactLayout } from './ArtifactLayout'
import DeliveryEvidence from './DeliveryEvidence'
import { ToastViewport } from './ToastViewport'
import { WorkspaceContext } from './workspaceContext'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

const root = 'D:\\work'
const scope = { current: { root, default: root, recent: [], switchable: true }, select: vi.fn() }
const files = ['a', 'b'].map(id => ({
  id, kind: 'file', title: '报告 ' + id, filename: id + '.md', size_bytes: 100,
} as Artifact))

function setup(verified = false) {
  const client = new QueryClient()
  const tree = (id: string) => <QueryClientProvider client={client}>
    <WorkspaceContext.Provider value={scope}>
      <ArtifactLayout scope={id}>
        <DeliveryEvidence artifacts={files} report={verified ? {
          status: 'satisfied', artifact_id: 'a', path: 'reports/a.md', checks: [],
        } : null} />
      </ArtifactLayout>
      <ToastViewport />
    </WorkspaceContext.Provider>
  </QueryClientProvider>
  const view = render(tree('chat/1'))
  return () => view.rerender(tree('chat/2'))
}

afterEach(() => {
  cleanup()
  useToastsStore.setState({ toasts: [] })
  vi.unstubAllGlobals()
  call.mockReset()
})

it('点击文件卡片才加载 Markdown，切到源码和关闭都不导航、不写入', async () => {
  const text = '# 月报\n\n![图](https://example.org/p.png)\n\n<script>bad()</script>'
  call.mockResolvedValue({ kind: 'markdown', text })
  setup()
  expect(call).not.toHaveBeenCalled()
  fireEvent.click(screen.getByText('报告 a'))
  const pane = within(screen.getByLabelText('文件预览'))
  expect(await pane.findByRole('heading', { name: '月报' })).toBeTruthy()
  expect(document.querySelector('.artifact-reader :is(img, script, iframe)')).toBeNull()
  fireEvent.click(pane.getByText('源码'))
  expect(document.querySelector('.artifact-text')?.textContent).toBe(text)
  fireEvent.keyDown(window, { key: 'Escape' })
  expect(screen.queryByLabelText('文件预览')).toBeNull()
  expect(document.activeElement).toBe(screen.getByLabelText('预览 a.md'))
  expect(call.mock.calls).toEqual([['artifact.preview', { id: 'a', workspace_root: root }]])
})

it('迟到的响应不会替换下一个预览，切换会话后关闭面板', async () => {
  let finish!: (data: unknown) => void
  call.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce({ kind: 'text', text: '第二份' })
  const change = setup()
  fireEvent.click(screen.getByLabelText('预览 a.md'))
  fireEvent.click(screen.getByLabelText('预览 b.md'))
  await screen.findByText('第二份')
  await act(async () => finish({ kind: 'text', text: '第一份' }))
  expect(screen.queryByText('第一份')).toBeNull()
  change()
  expect(screen.queryByLabelText('文件预览')).toBeNull()
})

it('已核实副本与侧栏传入同一编号，保存提示可打开实际子目录', async () => {
  const openWorkspaceDirectory = vi.fn().mockResolvedValue(true)
  vi.stubGlobal('taskmind', { openWorkspaceDirectory })
  call.mockResolvedValueOnce({ kind: 'too_large' })
    .mockResolvedValueOnce({ path: 'reports/a.md', created: false })
    .mockResolvedValueOnce({ path: 'a (1).md', created: true })
  setup(true)
  fireEvent.click(screen.getByLabelText('预览 reports/a.md'))
  await screen.findByText(/超过 8 MiB/)
  fireEvent.click(within(screen.getByLabelText('文件预览')).getByText('保存到工作区'))
  await screen.findByText(/工作区已有相同文件 · reports\/a.md/)
  fireEvent.click(screen.getByText('打开文件夹'))
  expect(openWorkspaceDirectory).toHaveBeenCalledWith('D:\\work\\reports')
  fireEvent.click(screen.getByLabelText('关闭预览'))
  fireEvent.click(screen.getByText('保存已核实副本到工作区'))
  await screen.findByText('已保存到工作区 · a (1).md')
  const params = { id: 'a', workspace_root: root }
  expect(call.mock.calls).toEqual([
    ['artifact.preview', params], ['artifact.save', params], ['artifact.save', params],
  ])
})

it('保存按钮不触发预览，失败后允许手动重试，无网页下载', async () => {
  const open = vi.spyOn(window, 'open')
  call.mockRejectedValueOnce(new Error('工作区已变更'))
    .mockResolvedValueOnce({ path: 'a.md', created: true })
  setup()
  const save = screen.getAllByText('保存到工作区')[0] as HTMLButtonElement
  fireEvent.click(save)
  await screen.findByText(/保存失败.*工作区已变更/)
  await waitFor(() => expect(save.disabled).toBe(false))
  fireEvent.click(save)
  await screen.findByText('已保存到工作区 · a.md')
  expect(call.mock.calls.map(([method]) => method)).toEqual(['artifact.save', 'artifact.save'])
  expect(screen.queryByLabelText('文件预览')).toBeNull()
  expect(document.querySelector('a[download]')).toBeNull()
  expect(open).not.toHaveBeenCalled()
  open.mockRestore()
})

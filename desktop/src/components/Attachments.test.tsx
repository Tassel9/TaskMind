// @vitest-environment happy-dom
import { useState } from 'react'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { parseAttachments } from '../api/attachments'
import Composer from './Composer'
import MessageList from './MessageList'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

const root = 'D:\\项目'
const location = 'uploads/0123456789abcdef/'
const path = location + '文件.txt'
const uploaded = { files: [{ path, text_path: path }] }
const send = vi.fn()
const enqueue = vi.fn()
const file = () => new File(['TaskMind'], '文件.txt', { type: 'text/plain' })

function Harness({ running = false, workspaceRoot = root } = {}) {
  const [files, setFiles] = useState<File[]>([])
  const [text, setText] = useState('')
  return <Composer disabled={false} files={files} onFilesChange={setFiles} value={text}
    onValueChange={setText} workspaceRoot={workspaceRoot} onSend={send} running={running}
    onEnqueue={running ? enqueue : undefined} />
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.resetAllMocks()
})

function select(...files: File[]) {
  fireEvent.change(screen.getByLabelText('选择附件'), { target: { files } })
}

const input = () => screen.getByLabelText('消息输入框')
const submit = () => fireEvent.keyDown(input(), { key: 'Enter' })

it('选择、拖入和粘贴只修改草稿，移除后不会上传', () => {
  render(<Harness />)
  select(file())
  const image = new File(['bytes'], '图片.png', { type: 'image/png' })
  const pdf = new File(['bytes'], '手册.pdf', { type: 'application/pdf' })
  const dataTransfer = { types: ['Files'], files: [image] }
  fireEvent.dragOver(input(), { dataTransfer })
  expect(screen.getByRole('status').textContent).toContain('松开')
  fireEvent.drop(input(), { dataTransfer })
  expect(screen.queryByRole('status')).toBeNull()
  expect(fireEvent.paste(input(), { clipboardData: { files: [pdf] } })).toBe(false)
  expect(fireEvent.paste(input(), { clipboardData: { files: [] } })).toBe(true)
  for (const name of ['文件.txt', '图片.png', '手册.pdf']) {
    fireEvent.click(screen.getByLabelText('移除附件 ' + name))
  }
  expect(call).not.toHaveBeenCalled()
  expect((screen.getByLabelText('发送') as HTMLButtonElement).disabled).toBe(true)
})

it('只有勾选的当前批次把原图发给已选模型，换图后重新确认', async () => {
  vi.stubGlobal('taskmind', { platform: 'win32' })
  call.mockResolvedValueOnce({
    active_roles: { vision: { enabled: true, provider: 'cloud', model: 'vision' } },
  }).mockResolvedValueOnce(uploaded)
  render(<Harness />)
  select(new File(['bytes'], '图片.png'))
  const box = await screen.findByLabelText(/本次发送原图给 cloud \/ vision/) as HTMLInputElement
  expect(box.checked).toBe(false)
  fireEvent.click(box)
  expect(box.checked).toBe(true)
  select(new File(['bytes'], '图片2.png'))
  expect(box.checked).toBe(false)
  fireEvent.click(screen.getByLabelText('移除附件 图片.png'))
  fireEvent.click(box)
  submit()
  await waitFor(() => expect(send).toHaveBeenCalledTimes(1))
  expect(call).toHaveBeenCalledWith('workspace.upload', expect.objectContaining({
    vision_target: 'cloud / vision',
  }), expect.anything())
})

it('允许单独发送附件，RPC 包含当前工作区，消息只带相对路径', async () => {
  call.mockResolvedValueOnce(uploaded)
  render(<Harness />)
  select(file())
  submit()
  await waitFor(() => expect(send).toHaveBeenCalledTimes(1))
  expect(call).toHaveBeenCalledWith('workspace.upload', {
    workspace_root: root, files: [{ name: '文件.txt', data: 'VGFza01pbmQ=' }],
  }, expect.anything())
  expect(send.mock.calls[0][0]).toBe('请查看附件。\n\n[工作区附件]\n- ' + path)
  expect(screen.queryByText('文件.txt')).toBeNull()
})

it.each([[false, 'followup'], [true, 'steer']])('运行中发送附件 Ctrl=%s 进入 %s', async (ctrlKey, delivery) => {
  call.mockResolvedValueOnce(uploaded)
  render(<Harness running />)
  fireEvent.change(input(), { target: { value: '  读文件  ' } })
  select(file())
  fireEvent.keyDown(input(), { key: 'Enter', ctrlKey })
  await waitFor(() => expect(enqueue).toHaveBeenCalledTimes(1))
  expect(enqueue.mock.calls[0].slice(0, 2)).toEqual(['读文件\n\n[工作区附件]\n- ' + path, delivery])
  expect(send).not.toHaveBeenCalled()
})

it('失败保留文件和文字，重试中阻止重复提交', async () => {
  call.mockRejectedValueOnce(new Error('写入失败')).mockResolvedValueOnce(uploaded)
  render(<Harness />)
  select(file())
  fireEvent.change(input(), { target: { value: '阅读' } })
  submit()
  await screen.findByText('写入失败')
  expect(screen.getByText('文件.txt')).toBeTruthy()
  expect((input() as HTMLTextAreaElement).value).toBe('阅读')
  expect(send).not.toHaveBeenCalled()
  submit()
  submit()
  await waitFor(() => expect(send).toHaveBeenCalledTimes(1))
  expect(call).toHaveBeenCalledTimes(2)
})

it('工作区切换后，旧上传结果不会提交到新工作区', async () => {
  let finish!: (value: typeof uploaded) => void
  call.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  const view = render(<Harness />)
  select(file())
  submit()
  await waitFor(() => expect(call).toHaveBeenCalled())
  view.rerender(<Harness workspaceRoot="D:\其他" />)
  await act(async () => { finish(uploaded) })
  expect(send).not.toHaveBeenCalled()
})

it('超出数量、合计大小或不安全名称时保留已有文件', () => {
  render(<Harness />)
  select(file())
  select(...Array.from({ length: 8 }, file))
  expect(screen.getByRole('alert').textContent).toContain('最多')
  select(new File([new Uint8Array(8 * 1024 * 1024)], 'big.txt'))
  expect(screen.getByRole('alert').textContent).toContain('8 MiB')
  select(new File([''], '.env'))
  expect(screen.getByRole('alert').textContent).toContain('名称')
  expect(screen.getByText('文件.txt')).toBeTruthy()
  expect(call).not.toHaveBeenCalled()
})

it('可读副本和未识别原件都以原始文件名展示，普通消息原样保留', async () => {
  const pdf = location + '有空格 的文档.pdf'
  const image = location + '截图.png'
  call.mockResolvedValueOnce({ files: [
    { path: pdf, text_path: pdf + '.txt' }, { path: image, text_path: null },
  ] })
  render(<Harness />)
  select(new File([''], '有空格 的文档.pdf'), new File([''], '截图.png'))
  submit()
  await waitFor(() => expect(send).toHaveBeenCalled())
  const content = send.mock.calls[0][0]
  expect(content).toContain('可读文本 ' + pdf + '.txt')
  expect(content).toContain('未提取到文字')
  expect(parseAttachments(content)).toEqual({ text: '请查看附件。', files: [pdf, image] })
  const history = render(<MessageList messages={[{ role: 'user', content }]} />)
  expect(history.container.textContent).toContain('有空格 的文档.pdf')
  expect(history.container.textContent).not.toContain('uploads/')
  expect(history.container.textContent).not.toContain('.txt')
  const ordinary = '讨论\n\n[工作区附件]\n- uploads/../不识别.txt'
  expect(parseAttachments(ordinary)).toEqual({ text: ordinary, files: [] })
})

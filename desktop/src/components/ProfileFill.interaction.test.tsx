// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import type { Message } from '../api/types'
import MessageList from './MessageList'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

afterEach(() => {
  cleanup()
  call.mockReset()
  vi.restoreAllMocks()
})

function click(name: string): void {
  fireEvent.click(screen.getByRole('button', { name }))
}

function draft(marker = 'taskmind_profile_0_2', content = '{{姓名}}，{{手机}}'): Message[] {
  return [{ role: 'user', name: marker, content: '生成联系信息' }, { role: 'assistant', content }]
}

const fill = '本机填入 · 姓名、手机'
const text = '已填入的草稿'

it('点击后只读授权字段一次，纯文本单次替换并按需复制，关闭后重新读取', async () => {
  const client = new QueryClient()
  const messages: Message[] = [
    ...draft('taskmind_profile_0_2', '<em>{{姓名}}</em> [联系我](https://example.test/)'),
    { role: 'assistant', content: '{{手机}}，{{姓名}}' },
  ]
  const history = structuredClone(messages)
  const name = '<img src="x"> $& {{手机}}'
  const expected = '<em>' + name + '</em> [联系我](https://example.test/)\n\n0100，' + name
  call.mockResolvedValueOnce({ revision: 7, values: { 姓名: name, 手机: '0100' } })
  const copy = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue(undefined)
  const { container } = render(<QueryClientProvider client={client}>
    <MessageList messages={messages} />
  </QueryClientProvider>)
  expect(call).not.toHaveBeenCalled()
  click(fill)
  const preview = await screen.findByLabelText(text)
  expect(preview.textContent).toBe(expected)
  expect(preview.childElementCount).toBe(0)
  expect(container.querySelector('.profile-text :is(img, a, em)')).toBeNull()
  expect(call.mock.calls).toEqual([['profile.read', { fields: ['姓名', '手机'] }]])
  expect(client.getQueryCache().getAll()).toHaveLength(0)
  expect(client.getMutationCache().getAll()).toHaveLength(0)
  expect(copy).not.toHaveBeenCalled()
  click('复制草稿')
  await screen.findByText('已复制到系统剪贴板')
  expect(copy.mock.calls).toEqual([[expected]])
  click('关闭')
  expect(container.textContent).not.toContain(name)
  expect(messages).toEqual(history)
  call.mockResolvedValueOnce({ revision: 8, values: { 姓名: '示例乙', 手机: '0200' } })
  click(fill)
  expect((await screen.findByLabelText(text)).textContent).toContain('示例乙')
  expect(call).toHaveBeenCalledTimes(2)
  expect(copy).toHaveBeenCalledTimes(1)
})

it('本轮已存和缺失字段各自展示，缺失项不能进入读取范围', async () => {
  const marker = 'taskmind_profile_0_2_missing_3_5'
  call.mockResolvedValue({ revision: 6, values: { 姓名: '示例', 手机: '0100' } })
  const { rerender } = render(<MessageList messages={draft(marker)} />)
  expect(screen.getByText('邮箱、地址尚未保存，可在记忆页的个人资料补充。')).toBeTruthy()
  click(fill)
  expect((await screen.findByLabelText(text)).textContent).toBe('示例，0100')
  expect(call.mock.calls).toEqual([['profile.read', { fields: ['姓名', '手机'] }]])
  rerender(<MessageList messages={draft(marker, '{{姓名}}{{手机}}{{邮箱}}')} />)
  expect(screen.queryByLabelText(text)).toBeNull()
  expect(screen.queryByRole('button', { name: /本机填入/ })).toBeNull()
})

it('无授权、假冒标记、越权标签、标签缺失和格式异常均不能读取', () => {
  const { rerender } = render(<MessageList messages={[]} />)
  const bad = [
    '', 'none', '0_0', '2_0', '0_2_2', '0_10', '0_02', '0_2_', '0_2\n',
    '0_2_missing_3_3', '0_2_missing_5_3', '0_2_missing_2', '0_2_missing_10', 'none_missing_0',
  ]
  const cases: Message[][] = [
    ...bad.map(suffix => draft('taskmind_profile_' + suffix)),
    ...['{{姓名}}{{手机}}{{单位}}', '{{姓名}}{{未知}}', '{{姓名}}', '{{姓名}}{{ 手机 }}',
      '{{姓名}}{{{手机}}}', '{{姓名}}{{手机}}{{', '{{姓名}}{{手机}}}}'].map(t => draft(undefined, t)),
    [{ role: 'user', content: 'taskmind_profile_0_2' }, { ...draft()[1], name: 'taskmind_profile_0_2' }],
    [...draft(), { role: 'user', content: '另一条消息' }, draft()[1]],
    [...draft(), { role: 'assistant', content: '{{地址}}' }],
    [draft()[0], { ...draft()[1], role: 'tool' }],
    [draft()[0], { ...draft()[1], tool_calls: [{ id: '1', name: 'test', arguments: {} }] }],
  ]
  for (const messages of cases) {
    rerender(<MessageList messages={messages} />)
    expect(screen.queryByRole('button', { name: /本机填入/ }), JSON.stringify(messages)).toBeNull()
  }
  expect(call).not.toHaveBeenCalled()
})

it('资料已删除、读取失败时不显示部分明文或服务端错误详情', async () => {
  call.mockResolvedValueOnce({ revision: 3, values: { 姓名: '保密示例' } })
    .mockRejectedValueOnce(new Error('保密示例错误详情'))
  const { container } = render(<MessageList messages={draft()} />)
  click(fill)
  await screen.findByText(/未保存手机/)
  expect(screen.queryByRole('button', { name: '复制草稿' })).toBeNull()
  expect(container.textContent).not.toContain('保密示例')
  click('关闭')
  click(fill)
  await screen.findByText(/本机读取失败/)
  expect(container.textContent).not.toContain('保密示例')
  expect(call).toHaveBeenCalledTimes(2)
})

it('关闭等待中的预览后再打开，迟到的结果不能覆盖当前值，下一轮自动清除', async () => {
  let finish!: (value: unknown) => void
  call.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce({ revision: 9, values: { 姓名: '新值', 手机: '0200' } })
  const { rerender } = render(<MessageList messages={draft()} />)
  click(fill)
  click('关闭')
  click(fill)
  await screen.findByLabelText(text)
  await act(async () => finish({ revision: 8, values: { 姓名: '旧值', 手机: '0100' } }))
  expect(screen.getByLabelText(text).textContent).toBe('新值，0200')
  rerender(<MessageList messages={[...draft(), { role: 'user', content: '接着做其他事' }]} />)
  expect(screen.queryByLabelText(text)).toBeNull()
  expect(screen.queryByRole('button', { name: /本机填入/ })).toBeNull()
})

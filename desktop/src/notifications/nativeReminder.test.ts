import { afterEach, expect, it, vi } from 'vitest'

import { showReminder } from '../../electron/reminder'

const mock = vi.hoisted(() => ({
  handlers: new Map<string, () => void>(), supported: true, show: vi.fn(), options: vi.fn(),
}))

vi.mock('electron', () => ({
  Notification: class {
    static isSupported() { return mock.supported }
    constructor(options: unknown) { mock.options(options) }
    once(event: string, handler: () => void) { mock.handlers.set(event, handler) }
    show() { mock.show() }
  },
}))

afterEach(() => {
  vi.useRealTimers()
  mock.handlers.clear()
  mock.supported = true
  mock.options.mockReset()
  mock.show.mockReset()
})

const link = { mandate_id: '1'.repeat(32), version: 7 }

it('锁屏消息固定，展示和点击分别触发，路径与正文不会带入原生消息和路由', async () => {
  const open = vi.fn()
  const shown = showReminder({ ...link, path: 'private.csv', title: 'user', body: 'private' }, open)
  expect(mock.options.mock.calls).toEqual([[{ title: 'TaskMind 跟进提醒', body: '有一项跟进需要查看，点击打开详情。' }]])
  mock.handlers.get('show')!()
  await expect(shown).resolves.toBe(true)
  expect(open).not.toHaveBeenCalled()
  mock.handlers.get('click')!()
  expect(open.mock.calls).toEqual([[link]])
})

it('拒绝无效版本、私有路径形式的 ID、系统禁用通知', () => {
  expect(showReminder({ ...link, version: 0 }, vi.fn())).toBe(false)
  expect(showReminder({ ...link, mandate_id: 'private.csv' }, vi.fn())).toBe(false)
  mock.supported = false
  expect(showReminder(link, vi.fn())).toBe(false)
  expect(mock.show).not.toHaveBeenCalled()
})

it.each(['failed', 'timeout'])('展示 %s 时保留送达未知', async status => {
  vi.useFakeTimers()
  const shown = showReminder(link, vi.fn())
  if (status === 'failed') mock.handlers.get('failed')!()
  else vi.advanceTimersByTime(5000)
  await expect(shown).resolves.toBe(false)
})

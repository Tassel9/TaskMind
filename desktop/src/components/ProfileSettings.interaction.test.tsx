// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { PROFILE_FIELDS, profileValueError } from '../api/profile'
import MemoryPage from '../pages/MemoryPage'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

afterEach(() => {
  cleanup()
  call.mockReset()
})

function button(name: string): HTMLButtonElement {
  return screen.getByRole('button', { name }) as HTMLButtonElement
}
function click(name: string): void {
  fireEvent.click(button(name))
}
function change(name: string, value: string): void {
  fireEvent.change(screen.getByLabelText(name), { target: { value } })
}
function requests(method: string): unknown[] {
  return call.mock.calls.filter(([name]) => name === method).map(([, params]) => params)
}

async function open() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const handlers: Record<string, () => unknown> = {
    'memory.list': () => ({ core: '', active_count: 0, active: [], archived: [] }),
    'profile.list': () => ({ revision: 7, fields: ['姓名', '邮箱'] }),
    'profile.read': () => ({ revision: 7, values: { 姓名: '示例甲' } }),
  }
  call.mockImplementation(async (method: string) => handlers[method]())
  render(<QueryClientProvider client={client}><MemoryPage /></QueryClientProvider>)
  await screen.findByText('暂无普通记忆')
  expect(requests('profile.list')).toEqual([])
  click('个人资料')
  await screen.findByRole('button', { name: '查看并修改姓名' })
  return { client, handlers }
}

it('打开资料只列名称，多项录入只提交填写项，保存后隐藏，明文不进查询或变更缓存', async () => {
  const { client, handlers } = await open()
  expect(requests('profile.list')).toEqual([{}])
  expect(requests('profile.read')).toEqual([])
  expect(screen.queryByLabelText('姓名')).toBeNull()
  expect(screen.getAllByText('已保存')).toHaveLength(2)
  expect(button('保存资料').disabled).toBe(true)
  change('城市', '星城')
  change('手机', '+001 111 222')
  handlers['profile.update'] = () => ({ revision: 8, fields: ['姓名', '邮箱', '手机', '城市'] })
  click('保存资料')
  await screen.findByText('已保存个人资料')
  expect(requests('profile.update')).toEqual([{
    expected_revision: 7, changes: { 城市: '星城', 手机: '+001 111 222' },
  }])
  expect(screen.queryByDisplayValue('星城')).toBeNull()
  expect(client.getQueryCache().getAll().map(query => query.queryKey)).toEqual([['memories']])
  expect(client.getMutationCache().getAll()).toHaveLength(0)
  expect(JSON.stringify(client.getQueriesData({}))).not.toContain('+001 111 222')
})

it('每次查看只读取选中的字段，收起、更新和离开页面时清除明文', async () => {
  const { handlers } = await open()
  click('查看并修改姓名')
  await screen.findByDisplayValue('示例甲')
  expect(button('保存资料').disabled).toBe(true)
  click('收起姓名')
  expect(screen.queryByDisplayValue('示例甲')).toBeNull()
  click('查看并修改姓名')
  await screen.findByDisplayValue('示例甲')
  expect(requests('profile.read')).toEqual([{ fields: ['姓名'] }, { fields: ['姓名'] }])
  change('姓名', '示例乙')
  handlers['profile.update'] = () => ({ revision: 8, fields: ['姓名', '邮箱'] })
  click('保存资料')
  await screen.findByText('已保存个人资料')
  expect(requests('profile.update')).toEqual([{ changes: { 姓名: '示例乙' }, expected_revision: 7 }])
  expect(screen.queryByDisplayValue('示例乙')).toBeNull()
  handlers['profile.read'] = () => ({ revision: 8, values: { 姓名: '示例乙' } })
  click('查看并修改姓名')
  await screen.findByDisplayValue('示例乙')
  fireEvent.click(screen.getByRole('button', { name: /使用中/ }))
  click('个人资料')
  await screen.findByRole('button', { name: '查看并修改姓名' })
  expect(screen.queryByDisplayValue('示例乙')).toBeNull()
})

it('单项删除先确认，无需读取旧值，不提交其他草稿，后续保存使用新版本', async () => {
  const { handlers } = await open()
  change('邮编', '012345')
  click('删除邮箱')
  click('取消')
  expect(requests('profile.update')).toEqual([])
  handlers['profile.update'] = () => ({ revision: 8, fields: ['姓名'] })
  click('删除邮箱')
  click('确认删除')
  await screen.findByText('已删除邮箱')
  expect(screen.getByDisplayValue('012345')).toBeTruthy()
  handlers['profile.update'] = () => ({ revision: 9, fields: ['姓名', '邮编'] })
  click('保存资料')
  await screen.findByText('已保存个人资料')
  expect(requests('profile.read')).toEqual([])
  expect(requests('profile.update')).toEqual([
    { expected_revision: 7, changes: { 邮箱: null } },
    { expected_revision: 8, changes: { 邮编: '012345' } },
  ])
})

it('读取期间版本已变不显示旧值，写冲突后要求刷新且不重放', async () => {
  const { handlers } = await open()
  handlers['profile.read'] = () => ({ revision: 8, values: { 姓名: '迟到的值' } })
  click('查看并修改姓名')
  await screen.findByText(/资料已变动/)
  expect(screen.queryByDisplayValue('迟到的值')).toBeNull()
  handlers['profile.list'] = () => ({ revision: 8, fields: [] })
  click('重新加载')
  await screen.findByLabelText('姓名')
  change('姓名', '新值')
  handlers['profile.update'] = () => { throw new Error('不能回显的错误详情') }
  click('保存资料')
  await screen.findByText(/无法确认更改/)
  expect(screen.queryByText(/不能回显/)).toBeNull()
  click('重新加载')
  await screen.findByLabelText('姓名')
  expect(screen.queryByDisplayValue('新值')).toBeNull()
  expect(requests('profile.update')).toEqual([{ expected_revision: 8, changes: { 姓名: '新值' } }])
})

it('资料不可用不会阻止普通记忆浏览，手动重试只加载字段名', async () => {
  const { handlers } = await open()
  fireEvent.click(screen.getByRole('button', { name: /使用中/ }))
  handlers['profile.list'] = () => { throw new Error('内部错误') }
  click('个人资料')
  await screen.findByText(/Windows 桌面主窗口/)
  expect(screen.queryByText(/内部错误/)).toBeNull()
  handlers['profile.list'] = () => ({ revision: 0, fields: [] })
  click('重试')
  await screen.findByLabelText('姓名')
  expect(requests('profile.read')).toEqual([])
  fireEvent.click(screen.getByRole('button', { name: /使用中/ }))
  expect(screen.getByText('暂无普通记忆')).toBeTruthy()
})

it('校验原始 Unicode 字数与控制字符，不把空白或清空输入当作删除', async () => {
  const limits = [100, 100, 40, 254, 100, 500, 32, 200, 200, 200]
  PROFILE_FIELDS.forEach((field, i) => {
    const full = '𠮷'.repeat(limits[i])
    expect(profileValueError(field, full)).toBeUndefined()
    expect(profileValueError(field, full + ' ')).toBeTruthy()
    expect(profileValueError(field, '测试\n第二行')).toBeTruthy()
  })
  await open()
  click('查看并修改姓名')
  await screen.findByDisplayValue('示例甲')
  for (const input of ['', '  ', '甲\u200b乙', '甲\u2028乙', '甲'.repeat(101)]) {
    change('姓名', input)
    expect(screen.getByRole('alert')).toBeTruthy()
    expect(button('保存资料').disabled).toBe(true)
  }
  expect(requests('profile.update')).toEqual([])
})

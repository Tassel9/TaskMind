// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { profileEdit } from '../agent/profileEdit'
import Composer from './Composer'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))
afterEach(() => { cleanup(); call.mockReset() })

function submit(text: string) {
  const onSend = vi.fn(async () => {})
  render(<Composer disabled={false} onSend={onSend} />)
  fireEvent.change(screen.getByLabelText('消息输入框'), { target: { value: text } })
  fireEvent.click(screen.getByRole('button', { name: '发送' }))
  return onSend
}

it('明确个人资料编辑与普通聊天分开', () => {
  expect(profileEdit('请记住我叫林溪。')).toEqual({ 姓名: '林溪' })
  expect(profileEdit('我的昵称是小林，帮我记住')).toEqual({ 称呼: '小林' })
  expect(profileEdit('把我的收货地址改为测试路5号')).toEqual({ 地址: '测试路5号' })
  expect(profileEdit('忘掉我的地址和手机号')).toEqual({ 地址: null, 手机: null })
  expect(profileEdit('记住我的邮箱是a@b.test，邮箱是c@d.test')).toEqual({})
  expect(profileEdit('记住我的姓名是林溪，电话是')).toEqual({})
  for (const prompt of ['记住以后先说结论', '我的邮箱是什么？', '把我的笔记整理好', '请用我的姓名写短信', '假设我叫林溪']) {
    expect(profileEdit(prompt)).toBeNull()
  }
})

it('保存前只读取字段名，保存后不把原文送入聊天', async () => {
  call.mockResolvedValueOnce({ revision: 7, fields: ['姓名'] })
  call.mockResolvedValueOnce({ revision: 8, fields: ['姓名', '手机', '邮箱'] })
  const onSend = submit('记住我的姓名是林溪，手机号是13800000001，邮箱是demo@example.invalid')
  await screen.findByText('姓名 · 覆盖原值')
  expect(call.mock.calls).toEqual([['profile.list', {}]])
  fireEvent.click(screen.getByText('保存到本机'))
  await screen.findByRole('status')
  expect(call.mock.calls[1]).toEqual(['profile.update', {
    expected_revision: 7, changes: { 姓名: '林溪', 手机: '13800000001', 邮箱: 'demo@example.invalid' },
  }])
  expect(onSend).not.toHaveBeenCalled()
  expect((screen.getByLabelText('消息输入框') as HTMLTextAreaElement).value).toBe('')
  expect(document.body.textContent).not.toContain('13800000001')
})

it('删除时不回读明文，过期版本保留输入且不可自动重试', async () => {
  call.mockResolvedValueOnce({ revision: 1, fields: ['邮箱'] })
  call.mockRejectedValueOnce(new Error('stale'))
  const onSend = submit('忘记我的邮箱')
  const button = screen.getByText('确认删除') as HTMLButtonElement
  await waitFor(() => expect(button.disabled).toBe(false))
  fireEvent.click(button)
  await screen.findByRole('alert')
  expect(button.disabled).toBe(true)
  expect(call.mock.calls).toEqual([
    ['profile.list', {}], ['profile.update', { expected_revision: 1, changes: { 邮箱: null } }],
  ])
  fireEvent.click(screen.getByText('返回编辑'))
  expect((screen.getByLabelText('消息输入框') as HTMLTextAreaElement).value).toBe('忘记我的邮箱')
  expect(onSend).not.toHaveBeenCalled()
})

it('普通消息不读取任何本机资料', async () => {
  const onSend = submit('请用我的姓名写一条报名短信。')
  await waitFor(() => expect(onSend).toHaveBeenCalledOnce())
  expect(call).not.toHaveBeenCalled()
})

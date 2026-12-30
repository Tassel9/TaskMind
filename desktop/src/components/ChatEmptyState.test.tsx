// @vitest-environment happy-dom
import { expect, it, vi } from 'vitest'
import { render, fireEvent } from '@testing-library/react'
import ChatEmptyState from './ChatEmptyState'
import Composer from './Composer'

it('首页不预设用户的文件，文件相关指令才出现核验入口', () => {
  const page = render(<ChatEmptyState><Composer home disabled={false} onSend={vi.fn()} /></ChatEmptyState>)
  expect(page.getByRole('heading').textContent).toBe('要完成什么任务？')
  expect(page.getAllByRole('button')).toHaveLength(1)
  const input = page.getByLabelText('消息输入框')
  for (const value of ['请帮我写两句感谢的话', '对比 3.14 和 3.15', '文件是什么？', '开源项目发布了新版本', '请读 readme.md 总结']) {
    fireEvent.change(input, { target: { value } })
    expect(page.queryByText('交付核验')).toBeNull()
  }
  fireEvent.keyDown(window, { key: 'k', ctrlKey: true })
  fireEvent.click(page.getByText('设置文件交付要求'))
  expect(page.getByLabelText('输出文件')).toBeTruthy()
  fireEvent.click(page.getByText('返回编辑'))
  fireEvent.change(input, {target: {value: '请保存为报告.md'}})
  expect(page.getByText('交付核验')).toBeTruthy()
  page.unmount()
})

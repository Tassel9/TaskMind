// @vitest-environment happy-dom
import { expect, it, vi } from 'vitest'
import { render, fireEvent } from '@testing-library/react'

import ChatEmptyState from './ChatEmptyState'

it('三个示例填入草稿，发送中不可替换原文', () => {
  const pick = vi.fn()
  const renderHome = (busy: boolean) => (
    <ChatEmptyState onSelectPrompt={pick} busy={busy}>
      <textarea aria-label="消息输入框" />
    </ChatEmptyState>
  )
  const page = render(renderHome(false))
  expect(page.getByRole('heading').textContent).toBe('要完成什么任务？')
  expect(page.getAllByRole('button')).toHaveLength(3)
  fireEvent.click(page.getByText('汇总表格'))
  expect(pick).toHaveBeenCalledWith(expect.stringContaining('sales.csv'))
  page.rerender(renderHome(true))
  expect(page.getAllByRole('button').every(button => button.hasAttribute('disabled'))).toBe(true)
  page.unmount()
})

// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import RunStatusBar from './RunStatusBar'

const base = {
  title: '核对销售汇总',
  conversationSidebarOpen: true,
  onToggleConversationSidebar: () => {},
  activityOpen: false,
  onToggleActivity: () => {},
}
afterEach(cleanup)

describe('RunStatusBar', () => {
  it('空态只保留本地工作区和侧栏入口', () => {
    const toggle = vi.fn()
    render(<RunStatusBar {...base} home title="本地工作区" onToggleConversationSidebar={toggle} />)
    expect(screen.getByText('本地工作区')).toBeTruthy()
    expect(screen.queryByText('执行详情')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '收起侧栏' }))
    expect(toggle).toHaveBeenCalledOnce()
  })

  it('已创建会话没有运行记录时隐藏详情入口', () => {
    render(<RunStatusBar {...base} />)
    expect(screen.getByText(base.title)).toBeTruthy()
    expect(screen.queryByText('执行详情')).toBeNull()
  })

  it('有运行编号时可在状态加载期间打开详情', () => {
    render(<RunStatusBar {...base} hasRun />)
    expect(screen.getByRole('button', { name: '执行详情' })).toBeTruthy()
  })

  it('执行详情入口传递开启状态，页头不重复本轮进度', () => {
    const toggle = vi.fn()
    render(<RunStatusBar {...base} activityOpen runStatus="running" onToggleActivity={toggle} />)
    expect(screen.getByText(base.title)).toBeTruthy()
    expect(screen.queryByText('正在执行')).toBeNull()
    const button = screen.getByRole('button', { name: '执行详情' })
    expect(button.getAttribute('aria-expanded')).toBe('true')
    fireEvent.click(button)
    expect(toggle).toHaveBeenCalledOnce()
  })

  it.each(['completed', 'failed', 'interrupted', 'cancelled'])('终态 %s 不提供取消菜单或第二个恢复入口', (status) => {
    render(<RunStatusBar {...base} runStatus={status} onStop={() => {}} />)
    expect(screen.queryByText('取消运行')).toBeNull()
    expect(screen.queryByText('从断点继续')).toBeNull()
  })

  it('菜单和快捷命令都需要确认才会真正取消，等待中禁止连点', async () => {
    let finish!: () => void
    const stop = vi.fn(() => new Promise<void>((resolve) => { finish = resolve }))
    const { container } = render(<RunStatusBar {...base} runStatus="running" onStop={stop} />)
    fireEvent.click(screen.getByLabelText('更多运行操作'))
    fireEvent.click(screen.getByText('取消运行'))
    expect(stop).not.toHaveBeenCalled()
    fireEvent.click(screen.getByText('返回'))
    expect(screen.queryByRole('dialog')).toBeNull()
    fireEvent.click(container.querySelector('[data-cancel-run]')!)
    const confirm = screen.getByText('确认取消运行')
    fireEvent.click(confirm)
    fireEvent.click(confirm)
    expect(stop).toHaveBeenCalledOnce()
    finish()
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  })
})

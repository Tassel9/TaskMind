// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import Sidebar, { type SidebarProps } from './Sidebar'

afterEach(cleanup)

function show(props: Partial<SidebarProps> = {}) {
  const defaults: SidebarProps = {
    connected: true,
    current: 'chat',
    onNavigate: vi.fn(),
    onNew: vi.fn(),
    onToggle: vi.fn(),
    open: true,
    children: <div>会话列表</div>,
  }
  render(<Sidebar {...defaults} {...props} />)
  return defaults
}

describe('工作区侧栏', () => {
  it('包含品牌、会话列表、常用页面与更多工具', () => {
    show()
    expect(screen.getByText('TaskMind')).toBeTruthy()
    expect(screen.getByText('会话列表')).toBeTruthy()
    const more = screen.getByText('更多工具')
    expect(more.parentElement?.hasAttribute('open')).toBe(false)
    fireEvent.click(more)
    for (const label of ['新建任务', '执行历史', '待审批', '交付物', '自动化', '长期记忆', '电脑控制', '设置']) {
      expect(screen.getByRole('button', { name: label })).toBeTruthy()
    }
  })

  it('管理页标记当前位置，可收起侧栏', () => {
    const { onToggle } = show({ current: 'runs' })
    expect(screen.getByText('执行历史').getAttribute('aria-current')).toBe('page')
    fireEvent.click(screen.getByRole('button', { name: '收起侧栏' }))
    expect(onToggle).toHaveBeenCalledOnce()
  })

  it('连接状态用文字标明', () => {
    show()
    expect(screen.getByRole('status').textContent).toBe('已连接')
  })

  it('离线时保留入口和会话列表', () => {
    show({ connected: false })
    expect(screen.getByRole('status').textContent).toBe('已离线')
    expect(screen.getByText('会话列表')).toBeTruthy()
  })

  it('点击品牌返回原工作区，点击新建进入独立草稿', () => {
    const { onNavigate, onNew } = show({ current: 'settings' })
    fireEvent.click(screen.getByRole('button', { name: '返回工作区' }))
    expect(onNavigate).toHaveBeenCalledWith('chat')
    fireEvent.click(screen.getByRole('button', { name: '新建任务' }))
    expect(onNew).toHaveBeenCalledOnce()
  })

  it('运行数与待审批数对应各自入口，大数收起显示', () => {
    show({ badges: { runs: 2, approvals: 105 } })
    expect(screen.getByLabelText('2 项运行中').textContent).toBe('2')
    expect(screen.getByLabelText('105 项待审批').textContent).toBe('99+')
  })

  it('没有运行和待审批时隐藏数字', () => {
    show({ badges: { runs: 0 } })
    expect(screen.queryByLabelText(/项运行中|项待审批/)).toBeNull()
  })

  it('电脑占用和交付物提示有辅助名称', () => {
    show({ dots: { computer: true, artifacts: true } })
    expect(screen.getByLabelText('电脑使用中')).toBeTruthy()
    expect(screen.getByLabelText('有交付记录')).toBeTruthy()
  })

  it('进入工具页后展开分组，选中态跟随页面', () => {
    const { onNavigate } = show({ current: 'memory' })
    expect(screen.getByText('更多工具').parentElement?.hasAttribute('open')).toBe(true)
    expect(screen.getByText('长期记忆').getAttribute('aria-current')).toBe('page')
    fireEvent.click(screen.getByText('电脑控制'))
    expect(onNavigate).toHaveBeenCalledWith('computer')
  })
})

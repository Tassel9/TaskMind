/** 当前会话任务条展示测试。 */

import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import type { Task } from '../api/types'
import CurrentTaskPanel, { orderConversationTasks } from './CurrentTaskPanel'

function task(status: Task['status'], title: string, updatedAt: string): Task {
  return {
    id: `${title}-id`,
    title,
    description: null,
    goal: `${title}目标`,
    status,
    priority: 'normal',
    constraints: [],
    state: [],
    key_facts: [],
    steps: [
      { id: 's1', title: '检查现状', status: 'done', note: '已完成' },
      { id: 's2', title: '继续实现', status: 'in_progress', note: null },
    ],
    owner_conversation_id: 'conv-1',
    run_ids: [],
    created_at: updatedAt,
    updated_at: updatedAt,
    completed_at: null,
    revision: 1,
  }
}

describe('CurrentTaskPanel', () => {
  it('优先展示活动任务与当前步骤', () => {
    const completed = task('completed', '旧任务', '2026-08-22T10:00:00Z')
    const active = task('active', '当前任务', '2026-08-22T09:00:00Z')
    expect(orderConversationTasks([completed, active])[0]).toBe(active)

    const html = renderToStaticMarkup(<CurrentTaskPanel tasks={[completed, active]} />)
    expect(html).toContain('当前任务 · 进行中')
    expect(html).toContain('当前步骤：继续实现')
    expect(html).toContain('1/2')
    expect(html).toContain('2 个任务')
  })

  it('按运行编号选择任务，历史步骤不会成为新运行进度', () => {
    const previous = { ...task('completed', '历史任务', '2026-08-22T10:00:00Z'), run_ids: ['history'] }
    const html = renderToStaticMarkup(<CurrentTaskPanel tasks={[previous]} runId="new" statusLabel="正在读取" />)
    expect(html).toContain('正在读取')
    expect(html).not.toContain('已完成 1/2 步')
    expect(html).toContain('历史任务')
  })

  it('展开进度显示近期耗时与未收回执，隐藏输入原文', () => {
    const active = task('active', '当前任务', '2026-08-22T09:00:00Z')
    const html = renderToStaticMarkup(<CurrentTaskPanel
      tasks={[active]} statusLabel="执行已中断" terminal recentTools={[
        { id: 'c1', name: 'read_file', label: '已读取文件', state: 'done', details: '', durationMs: 140, isComputer: false },
        { id: 'c2', name: 'computer_type', label: '输入“保密文字”', state: 'active', details: '内部参数', isComputer: true },
      ]}
    />)
    expect(html).toContain('已完成 1/2 步 · 执行已中断')
    expect(html).toContain('已读取文件')
    expect(html).toContain('140ms')
    expect(html).toContain('未收到回执')
    expect(html).not.toContain('保密文字')
    expect(html).not.toContain('内部参数')
  })

  it('没有任务时不渲染面板', () => {
    expect(renderToStaticMarkup(<CurrentTaskPanel tasks={[]} />)).toBe('')
  })
})

import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import type { ApprovalRequest } from '../api/types'
import { ApprovalItem } from './ApprovalsPage'

const request: ApprovalRequest = {
  id: 'approval-1', run_id: 'run-1', conversation_id: 'conv-1',
  tool_name: 'computer_open_app', tool_call_id: 'call-1',
  arguments: { app: '记事本' }, reason: '核对报告', status: 'pending',
  created_at: '2026-12-26T10:00:00Z', resolved_at: null,
}

function renderItem(input: Partial<ApprovalRequest>) {
  return renderToStaticMarkup(
    <ApprovalItem approval={{ ...request, ...input }} busy={false} onApprove={() => {}} onDeny={() => {}} />,
  )
}

describe('审批管理', () => {
  it('联网请求在待处理列表显示方法和目标，历史记录隐藏旧请求的参数', () => {
    const network = { tool_name: 'http_request', can_remember_http: true,
      arguments: { method: 'HEAD', url: 'https://example.org/story' } }
    const html = renderItem(network)
    expect(html).toContain('HEAD')
    expect(html).toContain('example.org')
    expect(html).toContain('本会话记住相同请求')
    const history = renderItem({ ...network, status: 'approved' })
    expect(history).not.toContain('example.org')
    expect(history).not.toContain('<button')
  })

  it('电脑授权交给独立浮窗，列表保留操作和目标', () => {
    const html = renderItem({ ui_scope: 'desktop' })
    expect(html).toContain('独立浮窗')
    expect(html).toContain('打开应用')
    expect(html).toContain('记事本')
    expect(html).not.toContain('<button')
    expect(renderItem({})).not.toContain('<button')
  })

  it('按声明的审批范围分流，已处理记录不能再次操作', () => {
    const html = renderItem({ ui_scope: 'sandbox' })
    expect(html).toContain('允许执行')
    expect(html).toContain('拒绝')
    expect(renderItem({ ui_scope: 'sandbox', status: 'approved' })).not.toContain('<button')
  })
})

// @vitest-environment happy-dom
/** ApprovalCard：统一审批卡片渲染测试。 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { renderToStaticMarkup } from 'react-dom/server'

import type { ApprovalRequest, ExecutionInfo } from '../api/types'
import ApprovalCard from './ApprovalCard'

const approval: ApprovalRequest = {
  id: 'appr-123456',
  run_id: 'run-1',
  conversation_id: 'conv-1',
  tool_name: 'run_command',
  tool_call_id: 'call-abc',
  arguments: { command: 'ls -la' },
  reason: '需要执行 shell 命令',
  status: 'pending',
  created_at: '2026-08-20T00:00:00+00:00',
  resolved_at: null,
}

const execution: ExecutionInfo = {
  policy_version: 'execution-v1',
  workspace: 'D:/project',
  working_directory: 'D:/project/docs',
  program: 'D:/bin/ping.exe',
  program_sha256: 'program-hash',
  sandboxed: true,
  backend: 'windows_appcontainer',
  filesystem: 'read_only',
  network: 'denied',
  input_files: [{ path: 'input.txt', size: 15, sha256: 'input-hash' }],
  output_file: null,
  launch_sha256: 'launch-hash',
  configuration_sha256: 'config-hash',
  arguments_sha256: 'arguments-hash',
}

afterEach(cleanup)

describe('ApprovalCard', () => {
  it('显示隔离进程的实际文件范围，并区分单次和会话授权', () => {
    const onApprove = vi.fn()
    render(
      <ApprovalCard
        approval={{ ...approval, tool_name: 'mcp__demo__ping', execution_info: execution }}
        onApprove={onApprove}
        onDeny={() => {}}
      />,
    )
    const details = screen.getByLabelText('执行信息').textContent
    for (const text of [
      '隔离执行', 'windows_appcontainer', '只读临时副本', '禁止联网', 'input.txt',
      '15 B', '不回写工作区', 'execution-v1', 'program-hash', 'input-hash',
      'D:/bin/ping.exe', 'D:/project/docs',
    ]) expect(details).toContain(text)
    fireEvent.click(screen.getByText('允许这一次'))
    fireEvent.click(screen.getByText('本会话允许相同操作'))
    fireEvent.click(screen.getByText('允许并记住'))
    expect(onApprove.mock.calls).toEqual([[approval.id], [approval.id, 'conversation']])
  })

  it('把地址与方法放在首屏，拒绝始终为本次，切换请求后恢复单次授权', () => {
    const onApprove = vi.fn()
    const onDeny = vi.fn()
    const request = {
      ...approval, tool_name: 'http_request', can_remember_http: true,
      reason: 'Make an HTTP GET/POST/HEAD request',
      arguments: { url: 'https://example.com:8443/article', follow_redirects: true },
    }
    const renderCard = (id: string) => <ApprovalCard approval={{ ...request, id }}
      onApprove={onApprove} onDeny={onDeny} />
    const { rerender } = render(renderCard('a'))
    expect(screen.getByText('example.com:8443').closest('details')).toBeNull()
    expect(screen.getByText('GET · 读取网页')).toBeTruthy()
    expect(screen.getByText('会跟随公开链接跳转')).toBeTruthy()
    expect(screen.queryByText(request.reason)).toBeNull()
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(screen.getByText('拒绝'))
    expect(onDeny.mock.calls).toEqual([['a']])
    expect(onApprove).not.toHaveBeenCalled()
    rerender(renderCard('b'))
    fireEvent.click(screen.getByText('允许这一次'))
    rerender(renderCard('c'))
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(screen.getByText('允许并记住'))
    expect(onApprove.mock.calls).toEqual([['b'], ['c', 'conversation']])
  })

  it('旧版服务的原始 URL、请求头与正文不会泄漏到审批卡片', () => {
    const html = renderToStaticMarkup(<ApprovalCard approval={{
      ...approval, tool_name: 'http_request',
      arguments: { method: 'POST', url: 'https://example.com/path?key=hidden-value',
        headers: { Authorization: 'hidden-value' }, body: 'hidden-value' },
    }} onApprove={() => {}} onDeny={() => {}} />)
    expect(html).toContain('POST')
    expect(html).toContain('含查询参数 · 含自定义请求头 · 含请求正文')
    expect(html).not.toContain('hidden-value')
    expect(html).not.toContain('checkbox')
  })

  it('无法核对目标时保留拒绝入口，禁止确认', () => {
    const onApprove = vi.fn()
    const onDeny = vi.fn()
    render(<ApprovalCard approval={{ ...approval, tool_name: 'http_request',
      arguments: { url: 'https://someone:secret@example.com' } }}
      onApprove={onApprove} onDeny={onDeny} />)
    fireEvent.click(screen.getByText('允许这一次'))
    fireEvent.click(screen.getByText('拒绝'))
    expect(onApprove).not.toHaveBeenCalled()
    expect(onDeny).toHaveBeenCalledWith(approval.id)
  })

  it('宿主权限和网络直接可见，缺少会话时只允许单次审批', () => {
    const info = {
      ...execution, backend: 'host', sandboxed: false, filesystem: 'host',
      network: 'unrestricted', input_files: [],
    }
    const html = renderToStaticMarkup(
      <ApprovalCard
        approval={{ ...approval, execution_info: info, conversation_id: null }}
        onApprove={() => {}} onDeny={() => {}}
      />,
    )
    expect(html).toContain('在本机用户权限下执行')
    expect(html).toContain('网络不受限')
    expect(html).not.toContain('不回写工作区')
    expect(html).not.toContain('本会话允许相同操作')
  })

  it('写模式区分临时副本和实际导入目标', () => {
    const info = { ...execution, filesystem: 'workspace_write', output_file: 'report.txt' }
    const html = renderToStaticMarkup(
      <ApprovalCard
        approval={{ ...approval, execution_info: info }}
        onApprove={() => {}} onDeny={() => {}}
      />,
    )
    expect(html).toContain('可修改临时副本')
    expect(html).toContain('导入新文件')
    expect(html).toContain('report.txt')
  })

  it('展示工具名与 reason', () => {
    const html = renderToStaticMarkup(
      <ApprovalCard approval={approval} onApprove={() => {}} onDeny={() => {}} />,
    )
    expect(html).toContain('run_command')
    expect(html).toContain('需要执行 shell 命令')
    expect(html).toContain('approval-card')
  })

  it('提供中文允许 / 拒绝按钮', () => {
    const html = renderToStaticMarkup(
      <ApprovalCard approval={approval} onApprove={() => {}} onDeny={() => {}} />,
    )
    expect(html).toContain('允许执行')
    expect(html).toContain('拒绝')
    expect(html).toContain('即将执行')
    expect(html).toContain('ls -la')
  })

  it('busy 时按钮禁用', () => {
    const html = renderToStaticMarkup(
      <ApprovalCard approval={approval} busy onApprove={() => {}} onDeny={() => {}} />,
    )
    expect(html).toContain('disabled=""')
  })

  it('desktop 审批显示人类可读动作名与描述', () => {
    const computerApproval: ApprovalRequest = {
      ...approval,
      tool_name: 'computer_type',
      arguments: { text: 'hello' },
    }
    const html = renderToStaticMarkup(
      <ApprovalCard
        approval={computerApproval}
        onApprove={() => {}}
        onDeny={() => {}}
      />,
    )
    expect(html).toContain('允许“输入文本”吗？')
    expect(html).toContain('TaskMind 准备向当前应用输入')
    expect(html).toContain('computer_type')
  })
})

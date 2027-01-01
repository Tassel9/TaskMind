/** 统一审批卡片视觉：Chat 与 ApprovalsPage 均可复用。 */

import type { ReactElement } from 'react'
import type { ApprovalRequest, ApprovalScope } from '../api/types'
import {
  computerActionDescription,
  computerActionLabel,
  isDesktopApproval,
} from '../approval/computerApproval'
import { Icon } from './Icon'
import { Button } from './ui'
import './ApprovalCard.css'

export interface ApprovalCardProps {
  approval: ApprovalRequest
  busy?: boolean
  onApprove: (id: string, scope?: ApprovalScope) => void
  onDeny: (id: string) => void
}

export function sandboxApprovalLabel(approval: ApprovalRequest): string {
  if (['run_shell_command', 'run_command'].includes(approval.tool_name)) {
    return '执行终端命令'
  }
  if (approval.tool_name === 'http_request') return '访问外部网络'
  if (approval.execution_info) return approval.tool_name
  return '执行敏感操作'
}

function sandboxApprovalDescription(approval: ApprovalRequest): string {
  if (approval.execution_info) {
    return '请核对程序、文件范围和调用参数。记住的授权只在本会话内对完全相同的操作生效。'
  }
  if (['run_shell_command', 'run_command'].includes(approval.tool_name)) {
    return 'TaskMind 需要在本地终端执行以下命令。请确认命令内容和影响后再允许。'
  }
  if (approval.tool_name === 'http_request') {
    return 'TaskMind 需要向外部服务发送网络请求。请确认目标和参数后再允许。'
  }
  return '这项操作可能修改本地环境或访问外部资源，请确认后再继续。'
}

const fileModes: Record<string, string> = {
  none: '不提供工作区文件',
  read_only: '只读临时副本',
  workspace_write: '可修改临时副本',
  host: '按本机用户权限访问文件',
}

export function ExecutionDetails({ approval }: { approval: ApprovalRequest }): ReactElement | null {
  const info = approval.execution_info
  if (!info) return null
  return (
    <section className="approval-card__command" aria-label="执行信息">
      <strong>{info.sandboxed ? '隔离执行' : '在本机用户权限下执行'} · {info.backend}</strong>
      <div>{fileModes[info.filesystem] ?? info.filesystem} · {info.network === 'denied' ? '禁止联网' : '网络不受限'}</div>
      {info.script_runtime && (
        <div>{info.script_runtime} · 允许读取 Windows 为 registryRead 开放的注册表项</div>
      )}
      <code>程序 {info.program} · SHA-256 {info.program_sha256.slice(0, 12)}</code>
      <code>工作区 {info.workspace}</code>
      <code>工作目录 {info.working_directory}</code>
      {info.sandboxed && (
        <>
          {info.snapshot_inputs?.map((file) => (
            <code key={file.path}>恢复副本 {file.path} · {file.size} B · SHA-256 {file.sha256.slice(0, 12)}</code>
          ))}
          <div>点名输入 {info.input_files.length} 个</div>
          {info.input_files.map((file) => (
            <code key={file.path}>{file.path} · {file.size} B · SHA-256 {file.sha256.slice(0, 12)}</code>
          ))}
          <div>{info.output_file ? <>导入新文件 <code>{info.output_file}</code></> : '不回写工作区'}</div>
        </>
      )}
      <details className="approval-card__details">
        <summary>查看版本与摘要 · {info.policy_version}</summary>
        <code>程序 SHA-256 {info.program_sha256}</code>
        <div><code>调用参数 SHA-256 {info.arguments_sha256}</code></div>
        <code>启动配置 SHA-256 {info.launch_sha256}</code>
        <div><code>权限配置 SHA-256 {info.configuration_sha256}</code></div>
        {info.input_files.map((file) => (
          <div key={file.path}><code>{file.path} SHA-256 {file.sha256}</code></div>
        ))}
      </details>
    </section>
  )
}

export function RememberExecution({
  approval, busy, onApprove,
}: Omit<ApprovalCardProps, 'onDeny'>): ReactElement | null {
  if (!approval.execution_info || !approval.conversation_id || approval.status !== 'pending') return null
  return (
    <Button
      size="sm"
      disabled={busy}
      title="程序、调用参数、输入版本、输出目标和权限相同时自动允许"
      onClick={() => onApprove(approval.id, 'conversation')}
    >
      本会话允许相同操作
    </Button>
  )
}

function commandPreview(approval: ApprovalRequest): string | null {
  if (!['run_shell_command', 'run_command'].includes(approval.tool_name)) {
    return null
  }
  const command = approval.arguments?.command
  return typeof command === 'string' && command.trim() ? command : null
}

export default function ApprovalCard({
  approval,
  busy = false,
  onApprove,
  onDeny,
}: ApprovalCardProps): ReactElement {
  const desktop = isDesktopApproval(approval)
  const title = desktop
    ? computerActionLabel(approval)
    : sandboxApprovalLabel(approval)
  const description = desktop
    ? computerActionDescription(approval)
    : sandboxApprovalDescription(approval)
  const command = commandPreview(approval)
  const argsText = (() => {
    try {
      return JSON.stringify(approval.arguments, null, 2)
    } catch {
      return String(approval.arguments)
    }
  })()

  return (
    <div className="approval-card" data-testid="approval-card">
      <div className="approval-card__heading">
        <span className="approval-card__icon"><Icon name="approvals" size={17} /></span>
        <div>
          <div className="approval-card__eyebrow">需要你的确认</div>
          <div className="approval-card__title">允许“{title}”吗？</div>
          <div className="approval-card__desc">{description}</div>
        </div>
      </div>
      <ExecutionDetails approval={approval} />
      {command ? (
        <div className="approval-card__command">
          <span>即将执行</span>
          <code>{command}</code>
        </div>
      ) : null}
      {approval.reason ? (
        <div className="approval-card__reason">{approval.reason}</div>
      ) : null}
      {argsText ? (
        <details className="approval-card__details" open={!!approval.execution_info && !command}>
          <summary>{approval.execution_info ? '调用参数' : '查看技术详情'}</summary>
          <div className="approval-card__tech">工具 · {approval.tool_name}</div>
          <pre>{argsText}</pre>
        </details>
      ) : null}
      <div className="approval-card__actions">
        <Button
          variant="danger"
          size="sm"
          disabled={busy}
          onClick={() => onDeny(approval.id)}
        >
          拒绝
        </Button>
        <RememberExecution approval={approval} busy={busy} onApprove={onApprove} />
        <Button
          variant="primary"
          size="sm"
          disabled={busy}
          onClick={() => onApprove(approval.id)}
        >
          {approval.execution_info ? '允许这一次' : '允许执行'}
        </Button>
      </div>
    </div>
  )
}

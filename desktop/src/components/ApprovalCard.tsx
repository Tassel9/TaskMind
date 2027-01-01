/** 统一审批卡片视觉：Chat 与 ApprovalsPage 均可复用。 */

import { useState, type ReactElement } from 'react'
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
      <code>程序 {info.program} · SHA-256 {info.program_sha256.slice(0, 12)}</code>
      <code>工作区 {info.workspace}</code>
      <code>工作目录 {info.working_directory}</code>
      {info.sandboxed && (
        <>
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

function ApprovalActions({ approval, busy, onApprove, onDeny, invalid = false }:
  ApprovalCardProps & { invalid?: boolean }): ReactElement {
  const [remember, setRemember] = useState(false)
  const http = approval.tool_name === 'http_request'
  const canRemember = !invalid && approval.status === 'pending' && approval.conversation_id &&
    (http ? approval.can_remember_http : !!approval.execution_info)
  const save = canRemember && remember
  return (
    <div className="approval-card__actions">
      {canRemember && (
        <label className="approval-card__remember">
          <input type="checkbox" checked={remember} disabled={busy}
            onChange={(event) => setRemember(event.target.checked)} />
          {http ? '本会话记住相同请求' : '本会话允许相同操作'}
        </label>
      )}
      <Button size="sm" disabled={busy} onClick={() => onDeny(approval.id)}>拒绝</Button>
      <Button variant="primary" size="sm" disabled={busy || invalid}
        onClick={() => save ? onApprove(approval.id, 'conversation') : onApprove(approval.id)}>
        {save ? '允许并记住' : (http || approval.execution_info) ? '允许这一次' : '允许执行'}
      </Button>
    </div>
  )
}

function networkTarget(args: ApprovalRequest['arguments']): URL | undefined {
  try {
    const target = new URL(String(args.url))
    if (/^https?:$/.test(target.protocol) && !target.username && !target.password) return target
  } catch { /* Malformed requests have no displayable target. */ }
  return undefined
}

function NetworkRequest({ approval, url }: { approval: ApprovalRequest; url?: URL }): ReactElement {
  const args = approval.arguments
  const method = String(args.method ?? 'GET').toUpperCase()
  const images = args.extract_images === true
  const action = images ? '识别图片文字' : method === 'HEAD' ? '检查链接' : method === 'GET' ? '读取网页' : '发送请求'
  const notes = [
    url?.search && '含查询参数',
    args.headers && '含自定义请求头',
    args.body != null && '含请求正文',
    args.follow_redirects && '会跟随公开链接跳转',
  ].filter(Boolean).join(' · ')
  return (
    <div className="approval-card__heading">
      <span className="approval-card__icon"><Icon name="external" size={17} /></span>
      <div>
        <div className="approval-card__title">
          {url ? <>允许访问 <bdi>{url.host}</bdi> 吗？</> : '请求地址无效'}
        </div>
        {url && <code className="approval-card__target" dir="ltr">
          <strong>{method} · {action}</strong> {url.origin}{url.pathname}{url.search ? '?…' : ''}
        </code>}
        {notes && <div className="approval-card__desc">{notes}</div>}
        {images && <div className="approval-card__desc">
          将读取页面及其引用的公开图片（可能跨站，最多 16 张），发送给 <strong>{approval.reason}</strong> 识别文字。可能产生模型费用。
        </div>}
        <details className="approval-card__details">
          <summary>查看技术详情</summary>
          <div className="approval-card__tech">工具 · http_request</div>
          {args.headers && typeof args.headers === 'object'
            ? <div>请求头名称 · {Object.keys(args.headers).join('、')}</div> : null}
          {typeof args.body_bytes === 'number' && <div>请求正文 · {args.body_bytes} 字节</div>}
          {typeof args.timeout_seconds === 'number' && <div>超时上限 {Math.min(args.timeout_seconds, 60)} 秒</div>}
          <div>{approval.can_remember_http
            ? '记住后，地址、方法和参数全部相同的请求将自动获准。'
            : '本次授权只适用于当前请求。'}</div>
        </details>
      </div>
    </div>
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
  const network = !desktop && approval.tool_name === 'http_request'
  const url = network ? networkTarget(approval.arguments) : undefined
  const actions = <ApprovalActions key={approval.id} approval={approval} busy={busy}
    invalid={network && !url} onApprove={onApprove} onDeny={onDeny} />
  if (network) {
    return (
      <div className="approval-card approval-card--network" data-testid="approval-card">
        <NetworkRequest approval={approval} url={url} />
        {actions}
      </div>
    )
  }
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
      {command ? (
        <div className="approval-card__command">
          <span>即将执行</span>
          <code>{command}</code>
        </div>
      ) : null}
      <ExecutionDetails approval={approval} />
      {approval.reason && !(command && approval.execution_info) ? (
        <div className="approval-card__reason">{approval.reason}</div>
      ) : null}
      {argsText ? (
        <details className="approval-card__details" open={!!approval.execution_info && !command}>
          <summary>{approval.execution_info ? '调用参数' : '查看技术详情'}</summary>
          <div className="approval-card__tech">工具 · {approval.tool_name}</div>
          <pre>{argsText}</pre>
        </details>
      ) : null}
      {actions}
    </div>
  )
}

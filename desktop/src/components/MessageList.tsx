import { memo, type ReactNode } from 'react'
import { Paperclip } from 'lucide-react'
import { parseAttachments } from '../api/attachments'
import { splitCapabilities } from '../agent/slash'
import { CapabilityTags } from './SlashMenu'
import type { Message, VerificationReport } from '../api/types'
import { EmptyState } from './ui'
import { AssistantContent } from './AssistantContent'
import AssistantAuthor from './AssistantAuthor'
import ProfileFill from './ProfileFill'

export { AssistantContent }

/** 渲染单元：一次“角色块”。同一轮回复的多条连续 assistant 消息合并成一组，
   只显示一次作者行（头像），避免每个 step 落库消息都带一个头像。 */
interface RenderedTurn {
  key: number
  role: 'user' | 'assistant'
  /** 是否显示作者行（头像）。组内第一条为 true，后续连续 assistant 为 false。 */
  author: boolean
  content: string
  profile?: string
}

function buildThread(messages: Message[], initialProfile?: string | null): RenderedTurn[] {
  const out: RenderedTurn[] = []
  let assistantOpen = false
  let profile = initialProfile ?? undefined

  messages.forEach((message, index) => {
    switch (message.role) {
      case 'system':
        // 系统消息：协议内部，不渲染。
        return
      case 'tool':
        // ToolResult：属于 Agent 上下文 / Trace，不进入主聊天正文。
        return
      case 'user': {
        assistantOpen = false
        profile = message.name?.startsWith('taskmind_profile_') ? message.name : undefined
        out.push({
          key: index,
          role: 'user',
          author: true,
          content: message.content ?? '',
        })
        return
      }
      case 'assistant': {
        // 1) 带工具调用的中间消息（tool_calls）：协议噪音，无论正文是否为空一律
        //    不渲染 —— 模型一轮回复里可能有很多步，避免回复区出现长串工具调用。
        if (message.tool_calls && message.tool_calls.length > 0) {
          return
        }
        // 2) 无正文的空消息：同样跳过，让一次回复到最后只有一个头像。
        // Provider 原始 reasoning 属于内部推理，历史数据即使包含也不展示。
        const content = message.content ?? ''
        if (!content) return

        out.push({
          key: index,
          role: 'assistant',
          author: !assistantOpen,
          content,
          profile,
        })
        assistantOpen = true
        return
      }
      default:
        // 未知 role：fail closed，不渲染（绝不当 assistant）。
        return
    }
  })

  return out
}

// The structured card following the latest answer already has the full receipt.
// Shorten only an exact host-rendered success. Keep warnings and model text intact.
function receiptText(text: string, proof?: VerificationReport | null): string {
  if (proof?.status !== 'satisfied' || !proof.path || !proof.artifact_id
    || proof.extra_artifact_ids?.length || proof.invalidated_task_ids?.length
    || !proof.checks.every(c => c.status === 'satisfied')) return text
  const lead = `文件交付已核实（${proof.path}）。`
  const receipt = lead + proof.checks.map(c => c.detail).join('。') + `。\n末次交付物 ID 为 ${proof.artifact_id}。`
  if (text !== receipt) return text
  const summary = proof.checks.find(c => c.name === 'csv_sum')?.detail
  return summary ? `${lead}${summary}。` : lead
}

/** memo：messages 引用未变时跳过整棵树渲染，避免流式事件导致历史消息反复 markdown 解析。 */
export default memo(function MessageList({
  messages,
  initialProfile,
  proof,
  beforeLastReply,
  afterLastReply,
}: {
  messages: Message[]
  initialProfile?: string | null
  proof?: VerificationReport | null
  beforeLastReply?: ReactNode
  afterLastReply?: ReactNode
}): React.JSX.Element {
  if (messages.length === 0) {
    return (
      <EmptyState
        title="开始对话"
        hint="向 TaskMind 描述你想做的事，Enter 发送。"
      />
    )
  }
  const thread = buildThread(messages, initialProfile)
  const finalReply = thread.at(-1)?.role === 'assistant'
    ? [...thread].reverse().find((item) => item.author)
    : null
  const last = thread.at(-1)
  const draft = finalReply?.profile && messages.at(-1)?.role === 'assistant' && !messages.at(-1)?.tool_calls?.length
    ? thread.filter(item => item.key >= finalReply.key).map(item => item.content).join('\n\n')
    : null
  return (
    <div className="tm-history">
      {thread.map((turn) => {
        if (turn.role === 'user') {
          const { text: content, files } = parseAttachments(turn.content)
          const { text, items } = splitCapabilities(content)
          return (
            <div key={turn.key} className="message-user">
              <div className="message-user__body">
                <CapabilityTags items={items} />
                {text}
                {!!files.length && <div className="message-files">
                  {files.map(file => <span key={file} title={file}><Paperclip size={14} />{file.split('/').pop()}</span>)}
                </div>}
              </div>
            </div>
          )
        }
        return (
          <div key={turn.key} className={turn.author ? 'message-assistant' : 'message-assistant message-assistant--continuation'}>
            {turn.author && <AssistantAuthor />}
            {turn === finalReply && beforeLastReply}
            {turn.profile ? <div className="profile-text">{turn.content}</div> : <AssistantContent content={turn === last ? receiptText(turn.content, proof) : turn.content} />}
            {turn === last && !turn.profile && afterLastReply}
            {turn === last && turn.profile && draft && (
              <ProfileFill key={turn.profile + ':' + draft} marker={turn.profile} template={draft} />
            )}
          </div>
        )
      })}
      {!finalReply && beforeLastReply}
    </div>
  )
})

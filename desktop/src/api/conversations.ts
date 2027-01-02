/** Conversation API：全部走共享 JSON-RPC WebSocket。 */

import { rpcClient } from '../rpc'
import { RpcMethods } from '../rpc/methods'
import type { PreferenceUsage } from './preferences'
import type { ChatModel } from './chatModel'
import type {
  AgentMode,
  Conversation,
  DeliveryRequirement,
  Message,
  SendMessageResponse,
} from './types'

export async function listConversations(limit = 50): Promise<Conversation[]> {
  const data = await rpcClient.call<{ conversations: Conversation[] }>(
    RpcMethods.conversationList,
    { limit },
  )
  return data.conversations
}

export interface HistoryPage {
  revision: string
  before: number | null
  sequences: number[]
  initial_profile: string | null
}

export interface ConversationHistory {
  conversation: Conversation
  messages: Message[]
  page?: HistoryPage
  preference_result_id?: string | null
  preference_usage?: PreferenceUsage[]
}

export async function getConversation(
  conversationId: string,
  cursor?: { before: number; revision: string },
): Promise<ConversationHistory> {
  return rpcClient.call(RpcMethods.conversationGet, {
    conversation_id: conversationId,
    page_size: 64,
    ...cursor,
  })
}

export async function createConversation(): Promise<Conversation> {
  const data = await rpcClient.call<{ conversation: Conversation }>(
    RpcMethods.conversationCreate,
    {},
  )
  return data.conversation
}

export async function renameConversation(
  conversationId: string,
  title: string,
): Promise<Conversation> {
  const data = await rpcClient.call<{ conversation: Conversation }>(
    RpcMethods.conversationRename,
    { conversation_id: conversationId, title },
  )
  return data.conversation
}

export async function deleteConversation(conversationId: string): Promise<boolean> {
  const data = await rpcClient.call<{ deleted: boolean }>(
    RpcMethods.conversationDelete,
    { conversation_id: conversationId },
  )
  return data.deleted
}

export interface ChatInput {
  input_id: string
  reply_to_result_id?: string
  skip_preference_once?: boolean
}

export type InboxDelivery = 'followup' | 'steer'

export interface InboxItem {
  id: string
  content: string
  mode: AgentMode
  verified?: boolean
  before?: string
}

export interface ChatInbox {
  run_id: string | null
  mode?: AgentMode | null
  automatic?: boolean
  revision: number
  paused: boolean
  queue: InboxItem[]
  steering: InboxItem[]
  active: InboxItem[]
}

export type InboxAction =
  | { action: 'list' | 'resume' }
  | { action: 'edit'; item_id: string; content: string }
  | { action: 'remove'; item_id: string }
  | { action: 'steer'; item_id: string; run_id: string }
  | { action: 'steer_all'; run_id: string }
  | {
    action: 'enqueue'
    item_id: string
    run_id?: string
    content: string
    delivery: InboxDelivery
    mode: AgentMode
    delivery_requirement?: DeliveryRequirement
    skip_preference_once?: boolean
    model_selection?: ChatModel
  }

export async function conversationInbox(conversationId: string, action: InboxAction): Promise<ChatInbox> {
  const data = await rpcClient.call<ChatInbox>(RpcMethods.conversationInbox, { conversation_id: conversationId, ...action })
  if (!Array.isArray(data?.queue) || !Array.isArray(data.steering) || !Array.isArray(data.active)) {
    throw new Error('未收到有效的会话队列，请刷新后重试。')
  }
  return data
}

export async function sendMessage(
  conversationId: string,
  content: string,
  mode: AgentMode = 'normal',
  delivery?: DeliveryRequirement,
  input?: ChatInput,
  model?: ChatModel,
): Promise<SendMessageResponse> {
  // conversation.send 可能长时间运行（Agent 多步 / 等待审批），不设客户端
  // 固定超时（timeoutMs: 0 = 无客户端超时；WebSocket 断线仍会 reject）。
  return rpcClient.call<SendMessageResponse>(
    RpcMethods.conversationSend,
    {
      conversation_id: conversationId,
      content,
      mode,
      ...(delivery ? { delivery_requirement: delivery } : {}),
      ...input,
      ...(model ? { model_selection: model } : {}),
    },
    { timeoutMs: 0 },
  )
}

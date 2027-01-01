import { useIsMutating, useMutation, useMutationState, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState, type Dispatch, type SetStateAction } from 'react'

import { createConversation, sendMessage, type ChatInput, type InboxAction } from '../api/conversations'
import { modelKey, rememberModel, type ChatModel } from '../api/chatModel'
import type { AgentMode, DeliveryRequirement, Run, VerificationReport } from '../api/types'
import { RpcError, RpcErrorCode } from '../rpc/errors'
import { useEventsStore } from '../stores/events'
import type { DeliveryDraft } from '../agent/deliveryDraft'

export type Drafts = Record<string, {
  text: string
  files?: File[]
  mode: AgentMode
  review?: DeliveryDraft
  error?: string
  retryInput?: ChatInput
  retryAfter?: { runId: string | null; count: number }
  retryInbox?: Extract<InboxAction, { action: 'enqueue' }>
  skipPreferenceOnce?: boolean
}>
interface Submission {
  id: string
  content: string
  mode: AgentMode
  delivery?: DeliveryRequirement
  review?: DeliveryDraft
  previousRun: string | null
  previousCount: number
  input?: ChatInput
  model?: ChatModel
  fullControl?: boolean
}

// 恢复会生成新的运行 ID，同一运行的终态不能被迟到的进行中快照覆盖。
export function rememberRuns(runs: Run[]): void {
  const store = useEventsStore.getState()
  const updates: Record<string, string> = {}
  const reports: Record<string, VerificationReport> = {}
  for (const run of runs) {
    const current = store.runStatuses[run.id]
    if (current && current !== 'running' && current !== 'pending' &&
        (run.status === 'running' || run.status === 'pending')) continue
    updates[run.id] = run.status
    if (run.verification) reports[run.id] = run.verification
  }
  store.syncRunStatuses(updates, reports)
}

const createKey = ['chat-create']
const sendKey = ['chat-send']

/** 草稿由应用持有，在途请求按会话隔离。导航离开后只更新原会话的记录。 */
export function useChatSubmission(
  selectedId: string | null,
  onConversationChange: (id: string) => void,
  setDrafts: Dispatch<SetStateAction<Drafts>>,
) {
  const client = useQueryClient()
  const connected = useEventsStore(state => state.connected)
  // No storage, retries or queue entries carry this grant across sessions.
  const [granted, setGranted] = useState<string | null>()
  const fullControl = connected && granted === selectedId
  useEffect(() => {
    if (!connected || granted !== selectedId) setGranted(undefined)
  }, [connected, selectedId, granted])
  const active = useRef<string | null | undefined>(selectedId)
  useEffect(() => {
    active.current = selectedId
    return () => { active.current = undefined }
  }, [selectedId])

  const creating = useIsMutating({ mutationKey: createKey }) > 0
  const pending = useMutationState({
    filters: { mutationKey: sendKey, status: 'pending' },
    select: mutation => mutation.state.variables as Submission,
  }).find(item => item.id === selectedId)

  function failed(id: string, params: Omit<Submission, 'id'>, cause: unknown): void {
    const { content, mode, review, input, previousRun, previousCount } = params
    const error = cause instanceof Error ? cause.message : String(cause)
    // 断线时宿主可能已接收原请求。原样重发沿用输入与原回复的关联，编辑后重新分配。
    const uncertain = cause instanceof RpcError &&
      (cause.code === RpcErrorCode.NotConnected || cause.code === RpcErrorCode.RequestTimeout)
    setDrafts(prev => prev[id]?.text || prev[id]?.files?.length ? prev : {
      ...prev, [id]: {
        text: content, mode, review, error, skipPreferenceOnce: input?.skip_preference_once,
        ...(uncertain ? { retryInput: input, retryAfter: { runId: previousRun, count: previousCount } } : {}),
      },
    })
  }

  const create = useMutation({ mutationKey: createKey, mutationFn: createConversation, retry: false })
  const send = useMutation({
    mutationKey: sendKey,
    retry: false,
    gcTime: 0,
    mutationFn: ({ id, content, mode, delivery, input, model, fullControl }: Submission) =>
      sendMessage(id, content, mode, delivery, input, model, fullControl),
    onSuccess: (data, { id }) => {
      rememberRuns([data.run])
      // 旧的 run.list 快照可能仍在路上，不能覆盖刚返回的运行。
      void client.cancelQueries({ queryKey: ['chat-latest', id] })
      client.setQueryData<Run>(['chat-latest', id], current =>
        current && current.created_at > data.run.created_at ? current : data.run)
      if (data.plan_task_id && data.run.mode === 'plan') {
        client.setQueryData(['chat-plan', id], data.plan_task_id)
      }
    },
    onError: (error, params) => failed(params.id, params, error),
    onSettled: (_, __, { id }) => {
      for (const key of [['conversations'], ['runs'], ['tasks', id], ['chat-artifacts']]) {
        void client.invalidateQueries({ queryKey: key })
      }
      return client.invalidateQueries({ queryKey: ['conversation', id] })
    },
  })

  async function submit(params: Omit<Submission, 'id'>): Promise<void> {
    let id = selectedId
    if (!id) {
      if (client.isMutating({ mutationKey: createKey })) return
      try {
        const conversation = await create.mutateAsync()
        id = conversation.id
        rememberModel(modelKey(id, ''), params.model)
        setDrafts(prev => ({ ...prev, '': { text: '', mode: 'normal' }, [conversation.id]: { text: '', mode: params.mode } }))
        client.setQueryData(['conversation', id], { conversation, messages: [] })
        // 用户已切走时仍发送已确认的原请求，但不夺回焦点。
        if (active.current === null) {
          if (params.fullControl) setGranted(current => current === null ? id : current)
          onConversationChange(id)
        }
        void client.invalidateQueries({ queryKey: ['conversations'] })
      } catch (cause) {
        failed('', params, cause)
        throw cause
      }
    }
    await send.mutateAsync({ ...params, id })
  }

  return { submit, pending, sending: selectedId ? !!pending : creating, fullControl,
    setFullControl: (on: boolean) => setGranted(on ? selectedId : undefined) }
}

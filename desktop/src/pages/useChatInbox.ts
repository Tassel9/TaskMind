import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, type Dispatch, type SetStateAction } from 'react'

import type { DeliveryDraft } from '../agent/deliveryDraft'
import type { ChatModel } from '../api/chatModel'
import { conversationInbox, type ChatInbox, type InboxAction, type InboxDelivery } from '../api/conversations'
import type { AgentMode, DeliveryRequirement } from '../api/types'
import { RpcError, RpcErrorCode } from '../rpc/errors'
import type { Drafts } from './useChatSubmission'

function hasInputs(inbox?: ChatInbox) {
  return !!(inbox?.queue.length || inbox?.steering.length || inbox?.active.length)
}

/** 消息入队与当前长请求分开。队列由宿主消费，切换页面不影响执行。 */
export function useChatInbox(
  id: string | null,
  runId: string | null,
  draft: Drafts[string],
  setDrafts: Dispatch<SetStateAction<Drafts>>,
  runMode?: AgentMode,
  model?: ChatModel,
) {
  const client = useQueryClient()
  const key = ['chat-inbox', id]
  const desktop = !!window.taskmind
  const query = useQuery({
    queryKey: key,
    enabled: !!id && desktop,
    queryFn: () => conversationInbox(id!, { action: 'list' }),
    retry: false,
    refetchInterval: query => {
      const inbox = query.state.data
      if (query.state.error) return false
      return runId || inbox?.run_id || (hasInputs(inbox) && !inbox?.paused) ? 800 : false
    },
  })
  const inbox = desktop && query.isSuccess ? query.data : undefined
  const inFlight = runId && runId === inbox?.run_id && !inbox.paused ? inbox : undefined
  const mode = inFlight?.mode ?? runMode ?? draft.mode
  const previous = useRef(inbox)
  useEffect(() => {
    const old = previous.current
    previous.current = inbox
    if (!id || !inbox || !old || old === inbox) return
    // 自动出队没有原始 conversation.send 回执。运行切换或最后一个输入离开
    // 队列时，重新载入已写回的对话，包括在两次轮询之间完成的短任务。
    if (old.run_id !== inbox.run_id || old.active.length > inbox.active.length ||
        (hasInputs(old) && !hasInputs(inbox))) {
      for (const queryKey of [['conversation', id], ['chat-latest', id], ['tasks', id], ['runs'], ['conversations']]) {
        void client.invalidateQueries({ queryKey })
      }
    }
  }, [id, client, inbox])

  const previousRun = useRef(runId)
  useEffect(() => {
    if (id && previousRun.current !== runId) {
      void client.invalidateQueries({ queryKey: ['chat-inbox', id] })
      if (previousRun.current) void client.invalidateQueries({ queryKey: ['conversation', id] })
    }
    previousRun.current = runId
  }, [client, id, runId])

  const busy = useIsMutating({ mutationKey: key }) > 0
  const mutation = useMutation({
    mutationKey: key,
    mutationFn: (action: InboxAction) => conversationInbox(id!, action),
    retry: false,
    gcTime: 0,
    onSuccess: data => {
      // 忽略提交前已发出的 list，防止旧队列闪回。
      void client.cancelQueries({ queryKey: key })
      client.setQueryData<ChatInbox>(key, current =>
        current && current.revision > data.revision ? current : data)
    },
    onError: () => { void client.invalidateQueries({ queryKey: key }) },
  })

  async function change(action: InboxAction): Promise<boolean> {
    if (!id || client.isMutating({ mutationKey: key })) return false
    try {
      await mutation.mutateAsync(action)
      return true
    } catch {
      return false
    }
  }

  async function enqueue(content: string, delivery: InboxDelivery,
    requirement?: DeliveryRequirement, review?: DeliveryDraft): Promise<void> {
    if (!id || client.isMutating({ mutationKey: key })) return
    const retry = draft.retryInbox
    const same = retry && retry.content === content &&
      JSON.stringify(retry.delivery_requirement) === JSON.stringify(requirement)
    const action: Extract<InboxAction, { action: 'enqueue' }> = same ? retry : {
      action: 'enqueue', item_id: crypto.randomUUID(), content, mode,
      delivery, ...(runId ? { run_id: runId } : {}),
      ...(requirement ? { delivery_requirement: requirement } : {}),
      ...(model ? { model_selection: model } : {}),
      ...(draft.skipPreferenceOnce ? { skip_preference_once: true } : {}),
    }
    try {
      await mutation.mutateAsync(action)
      setDrafts(prev => prev[id]?.text === draft.text && prev[id]?.files === draft.files
        ? { ...prev, [id]: { text: '', mode: draft.mode } } : prev)
    } catch (cause) {
      const uncertain = cause instanceof RpcError &&
        (cause.code === RpcErrorCode.NotConnected || cause.code === RpcErrorCode.RequestTimeout)
      setDrafts(prev => prev[id]?.text === draft.text && prev[id]?.files === draft.files ? {
        ...prev, [id]: { ...draft, text: content, files: undefined, review, retryInbox: uncertain ? action : undefined },
      } : prev)
    }
  }

  return {
    inbox, inFlight, mode, busy, change, enqueue,
    error: mutation.error?.message ?? (runId && desktop ? query.error?.message : undefined),
    clearError: mutation.reset,
    rows: inbox?.paused ? [...inbox.steering, ...inbox.queue] : inbox?.queue ?? [],
    sendViaInbox: !!id && !!inbox && !draft.retryAfter && !!(runId || hasInputs(inbox) || draft.retryInbox),
  }
}

import { useLayoutEffect, useMemo, useRef, useState, type RefObject } from 'react'
import { getConversation, type ConversationHistory, type HistoryPage } from '../api/conversations'
import type { Message } from '../api/types'
import { RpcError, RpcErrorCode } from '../rpc/errors'

interface Earlier {
  page: HistoryPage
  messages: Message[]
}

export function useEarlierMessages(
  id: string | null, latest: ConversationHistory | undefined,
  scroll: RefObject<HTMLDivElement>, following: { current: boolean },
  refresh: () => Promise<unknown>,
) {
  const [earlier, setEarlier] = useState<Earlier>()
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const anchor = useRef<{ top: number; height: number; revision: string }>()
  const revision = latest?.page?.revision
  const active = earlier?.page.revision === revision ? earlier : undefined
  const first = active?.page ?? latest?.page
  const messages = useMemo(() => {
    const tail = latest?.messages ?? []
    return active ? [...active.messages, ...tail] : tail
  }, [active, latest?.messages])

  useLayoutEffect(() => {
    const el = scroll.current
    const previous = anchor.current
    if (el && previous && revision === previous.revision && !following.current) {
      el.scrollTop = previous.top + el.scrollHeight - previous.height
    }
    anchor.current = undefined
  }, [active, revision])

  async function load() {
    if (!id || busy || !first?.before || !revision) return
    setBusy(true)
    setFailed(false)
    try {
      const older = await getConversation(id, { before: first.before, revision })
      if (older.page?.revision !== revision) {
        await refresh()
        return
      }
      const el = scroll.current
      if (el) {
        following.current = false
        anchor.current = { top: el.scrollTop, height: el.scrollHeight, revision }
      }
      setEarlier({ messages: [...older.messages, ...(active?.messages ?? [])], page: older.page })
    } catch (err) {
      if (err instanceof RpcError && err.code === RpcErrorCode.InvalidState) {
        await refresh()
      } else {
        setFailed(true)
      }
    } finally {
      setBusy(false)
    }
  }
  return { messages, more: !!first?.before, profile: first?.initial_profile, busy, failed, load }
}

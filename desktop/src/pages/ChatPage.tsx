import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useRef, useState, type Dispatch, type SetStateAction } from 'react'

import { approveApproval, denyApproval, listApprovals } from '../api/approvals'
import { listArtifacts } from '../api/artifacts'
import { attachmentSummary } from '../api/attachments'
import { getConversation } from '../api/conversations'
import type { PreferenceUsage } from '../api/preferences'
import { cancelRun, interruptRun, listRuns, recoverRun } from '../api/runs'
import { getTask, listTasks, planAccept, planReject } from '../api/tasks'
import type { AgentMode, ApprovalScope, Message, Run } from '../api/types'
import { latestRunId } from '../agent/runAnalysis'
import { chatShouldShowApproval } from '../approval/computerApproval'
import ApprovalCard from '../components/ApprovalCard'
import { useArtifactFiles } from '../components/ArtifactLayout'
import ChatEmptyState from '../components/ChatEmptyState'
import { ChatModelPicker, useChatModel } from '../components/ChatModelPicker'
import { useWorkspace } from '../components/workspaceContext'
import RunStatusBar from '../components/RunStatusBar'
import { CollaborationProgress } from '../components/Collaboration'
import Composer, { type ComposerCommand } from '../components/Composer'
import CurrentTaskPanel from '../components/CurrentTaskPanel'
import DeliveryEvidence from '../components/DeliveryEvidence'
import LiveAgentTurn from '../components/LiveAgentTurn'
import MessageList from '../components/MessageList'
import PlanCard from '../components/PlanCard'
import PreferenceReceipt from '../components/PreferenceReceipt'
import QueueDock from '../components/QueueDock'
import RunActivity from '../components/RunActivity'
import { useEventsStore } from '../stores/events'
import type { PageKey } from '../App'
import { rememberRuns, useChatSubmission, type Drafts } from './useChatSubmission'
import { useEarlierMessages } from './useEarlierMessages'
import { useChatInbox } from './useChatInbox'
import './ChatPage.css'

interface ChatProps {
  selectedId: string | null
  onConversationChange: (id: string) => void
  onNewConversation: () => void
  conversationSidebarOpen: boolean
  onToggleConversationSidebar: () => void
  onNavigate: (page: PageKey) => void
  onOpenRun: (id: string) => void
  drafts: Drafts
  setDrafts: Dispatch<SetStateAction<Drafts>>
  onSettings?: (section: 'models' | 'extensions' | 'mcp') => void
}

export default function ChatPage(props: ChatProps): React.JSX.Element {
  const submission = useChatSubmission(props.selectedId, props.onConversationChange, props.setDrafts)
  // 会话切换时销毁旧弹窗、滚动位置和操作错误，保留按会话保存的草稿。
  return <ConversationPane key={props.selectedId ?? ''} {...props} submission={submission} />
}

function ConversationPane({
  selectedId: id, submission, drafts, setDrafts, onNewConversation, onOpenRun,
  onNavigate, conversationSidebarOpen, onToggleConversationSidebar, onSettings,
}: ChatProps & { submission: ReturnType<typeof useChatSubmission> }): React.JSX.Element {
  const client = useQueryClient()
  const connected = useEventsStore(state => state.connected)
  const eventsByRun = useEventsStore(state => state.eventsByRun)
  const statuses = useEventsStore(state => state.runStatuses)
  const [inspecting, setInspecting] = useState(false)
  const files = useArtifactFiles()
  useEffect(() => { if (files?.activeId) setInspecting(false) }, [files?.activeId])
  const [error, setError] = useState('')
  const [planNotice, setPlanNotice] = useState('')
  const [usage, setUsage] = useState<{ resultId: string; items: PreferenceUsage[] }>()
  const root = useRef<HTMLDivElement>(null)
  const scroll = useRef<HTMLDivElement>(null)
  const following = useRef(true)
  const { pending, sending } = submission
  const draftKey = id ?? ''
  const workspace = useWorkspace()
  const models = useChatModel(id, workspace?.current.root ?? '')
  const draft = drafts[draftKey] ?? { text: '', mode: 'normal' }
  const setDraft = (text: string) => setDrafts(prev => ({
    ...prev, [draftKey]: { text, mode, files: prev[draftKey]?.files, skipPreferenceOnce: !!text && draft.skipPreferenceOnce },
  }))
  const setFiles = (files: File[]) => setDrafts(prev => ({
    ...prev, [draftKey]: { ...(prev[draftKey] ?? draft), files, retryInbox: undefined, retryInput: undefined, retryAfter: undefined },
  }))
  const setMode = (mode: AgentMode) => setDrafts(prev => ({
    ...prev, [draftKey]: { ...(prev[draftKey] ?? draft), mode, retryInput: undefined, retryInbox: undefined, skipPreferenceOnce: false },
  }))
  const skipOnce = (skipPreferenceOnce: boolean) => {
    setDrafts(prev => ({ ...prev, [draftKey]: { ...draft, skipPreferenceOnce, retryInput: undefined } }))
    root.current?.querySelector<HTMLTextAreaElement>('.composer__input')?.focus()
  }

  const history = useQuery({
    queryKey: ['conversation', id],
    queryFn: async ({ signal }) => {
      // 只让当前会话持有这一版回复的说明，偏好明细不进入共享的聊天缓存。
      const { preference_usage, ...data } = await getConversation(id!)
      if (!signal.aborted) {
        setUsage(data.preference_result_id && preference_usage?.length
          ? { resultId: data.preference_result_id, items: preference_usage } : undefined)
      }
      return data
    },
    enabled: !!id,
  })
  const latest = useQuery({
    queryKey: ['chat-latest', id],
    queryFn: async ({ signal }) => {
      const runs = await listRuns({ conversationId: id!, limit: 50 })
      const latestId = latestRunId(runs)
      const row = runs.find(run => run.id === latestId) ?? null
      if (!signal.aborted) rememberRuns(runs)
      const known = client.getQueryData<Run>(['chat-latest', id])
      return known && (!row || known.created_at > row.created_at) ? known : row
    },
    enabled: !!id,
  })
  const wasConnected = useRef(connected)
  useEffect(() => {
    if (connected && !wasConnected.current && id) {
      for (const key of ['conversation', 'chat-latest', 'chat-inbox', 'tasks']) {
        void client.invalidateQueries({ queryKey: [key, id] })
      }
    }
    wasConnected.current = connected
  }, [connected, client, id])

  // 完整回执晚于流式事件。比较每轮的起始时间，保留先到的终态，忽略旧轮次的迟到事件。
  const last = latest.data
  const candidate = useMemo(() => {
    if (!id) return null
    let current = last?.id ?? null
    let time = last?.created_at ?? ''
    for (const [runId, events] of Object.entries(eventsByRun)) {
      const first = events[0]
      if (!first || first.conversation_id !== id || !statuses[runId] || first.event_time <= time) continue
      current = runId
      time = first.event_time
    }
    return current
  }, [eventsByRun, id, statuses, last])
  const activeId = pending && candidate === pending.previousRun ? null : candidate
  const status = activeId ? statuses[activeId] ?? (last?.id === activeId ? last.status : undefined) : undefined
  const running = status === 'running' || status === 'pending'
  const runId = running ? activeId : null
  const runMode = runId ? (last?.id === runId ? last.mode : pending?.mode) : undefined
  const queue = useChatInbox(id, runId, draft, setDrafts, runMode, models.selection)
  const { inbox, inFlight, mode } = queue
  const canSteerAll = !!inFlight?.queue.length && inFlight.queue.every(row => !row.verified && row.mode === mode)
  const report = useEventsStore(state => activeId ? state.verifications[activeId] : undefined)
  const events = activeId ? eventsByRun[activeId] ?? [] : []
  const step = [...events].reverse().find(event => event.type === 'model_started')?.step ?? null
  const tasks = useQuery({
    queryKey: ['tasks', id], queryFn: () => listTasks(id!), enabled: !!id,
    refetchInterval: running ? 1500 : 5000,
  }).data ?? []
  const approvals = useQuery({
    queryKey: ['chat-approvals', activeId], queryFn: () => listApprovals('pending'),
    enabled: !!activeId && running, refetchInterval: 2000,
  })
  const approval = running && approvals.data?.find(item => chatShouldShowApproval(item, activeId))
  const artifacts = useQuery({
    queryKey: ['chat-artifacts', activeId], queryFn: () => listArtifacts({ runId: activeId! }),
    enabled: !!activeId, refetchInterval: running ? 3000 : false,
  })
  const resolveApproval = useMutation({
    mutationFn: ({ approvalId, allow, scope }: { approvalId: string; allow: boolean; scope?: ApprovalScope }) =>
      allow ? approveApproval(approvalId, scope) : denyApproval(approvalId),
    onSettled: () => {
      for (const key of ['chat-approvals', 'approvals', 'sidebar-approvals']) {
        void client.invalidateQueries({ queryKey: [key] })
      }
    },
  })
  const planId = client.getQueryData<string>(['chat-plan', id])
  const plan = useQuery({
    queryKey: ['pending-plan', id, planId],
    queryFn: () => getTask(planId!), enabled: !!planId,
  })
  const pendingPlan = plan.data?.status === 'pending' ? plan.data :
    tasks.find(task => task.status === 'pending' && (!!activeId && task.run_ids.includes(activeId)))
  const resolvePlan = useMutation({
    mutationFn: ({ taskId, accept }: { taskId: string; accept: boolean }) =>
      accept ? planAccept(taskId) : planReject(taskId),
    onSuccess: async (_, { accept }) => {
      client.removeQueries({ queryKey: ['chat-plan', id] })
      setPlanNotice(accept ? '已接受计划。用普通模式发送下一条指令即可开始执行。' : '已拒绝计划')
      await client.invalidateQueries({ queryKey: ['tasks', id] })
    },
  })

  const runAction = useMutation({
    mutationFn: async ({ action, runId }: { action: 'pause' | 'cancel' | 'recover'; runId: string }) => {
      if (action === 'recover') return (await recoverRun(runId, models.selection)).run
      return action === 'pause' ? interruptRun(runId) : cancelRun(runId)
    },
    onMutate: () => setError(''),
    onSuccess: row => {
      rememberRuns([row])
      void client.cancelQueries({ queryKey: ['chat-latest', id] })
      client.setQueryData<typeof row>(['chat-latest', id], current =>
        current && current.created_at > row.created_at ? current : row)
    },
    onError: (cause) => {
      setError(cause.message)
      void client.invalidateQueries({ queryKey: ['chat-latest', id] })
    },
    onSettled: () => {
      for (const key of [['runs'], ['conversations'], ['conversation', id], ['chat-inbox', id], ['tasks', id], ['chat-artifacts']]) {
        void client.invalidateQueries({ queryKey: key })
      }
    },
  })
  async function act(action: 'pause' | 'cancel' | 'recover'): Promise<void> {
    if (!activeId || (runAction.isPending && runAction.variables.runId === activeId) || (action === 'recover' ? status !== 'interrupted' : !running)) return
    await runAction.mutateAsync({ action, runId: activeId }).catch(() => undefined)
  }

  const commands: ComposerCommand[] = [
    { id: 'new', label: '新建任务', icon: 'plus', onSelect: onNewConversation },
    ...(typeof window !== 'undefined' && window.taskmind && mode === 'normal' ? [{
      id: 'skip-preference', label: draft.skipPreferenceOnce ? '取消本次跳过' : '本次不用日常偏好',
      icon: 'memory' as const, disabled: sending || running, onSelect: () => skipOnce(!draft.skipPreferenceOnce),
    }] : []),
    { id: 'plan', label: mode === 'plan' ? '切换到普通模式' : '切换到规划模式', icon: 'check',
      disabled: sending || running, onSelect: () => setMode(mode === 'plan' ? 'normal' : 'plan') },
    { id: 'runs', label: '查看当前运行', icon: 'runs', disabled: !activeId, onSelect: () => activeId && onOpenRun(activeId) },
    { id: 'pause', label: '暂停运行', icon: 'pause', disabled: !running, onSelect: () => void act('pause') },
    { id: 'stop', label: '取消运行', icon: 'close', disabled: !running,
      onSelect: () => root.current?.querySelector<HTMLButtonElement>('[data-cancel-run]')?.click() },
    { id: 'computer', label: '打开电脑控制', icon: 'computer', onSelect: () => onNavigate('computer') },
    { id: 'artifacts', label: '查看交付物', icon: 'artifacts', onSelect: () => onNavigate('artifacts') },
    { id: 'settings', label: '打开设置', icon: 'settings', onSelect: () => onNavigate('settings') },
  ]
  const earlier = useEarlierMessages(id, history.data, scroll, following, history.refetch)
  const stored = earlier.messages
  const count = history.data?.conversation.message_count ?? stored.length
  // 首条长请求因断线失去回执时，先核对发出之后的新运行或新增历史。
  // 只清理由断线自动恢复的原文，用户后续编辑会移除 retryAfter。
  useEffect(() => {
    const after = draft.retryAfter
    if (!after || !id) return
    const accepted = last && last.id !== after.runId && last.user_message === draft.text
    const saved = history.data?.messages.some((row, i) =>
      (history.data.page?.sequences[i] ?? i) >= after.count &&
      row.role === 'user' && row.content === draft.text)
    if (accepted || saved) {
      setDrafts(prev => prev[id]?.retryAfter === after ? { ...prev, [id]: { text: '', mode: draft.mode } } : prev)
    }
  }, [draft, history.data, id, last, setDrafts])
  const opening = pending && count <= pending.previousCount && !inFlight?.automatic ? pending.content
    : !pending && inFlight?.automatic === false && last?.id === runId && !last.recovered_from_run_id
      ? last.user_message : undefined
  const messages = useMemo(() => {
    if (!opening && !inFlight?.active.length) return stored
    const visible: Message[] = [...stored]
    if (opening) visible.push({ role: 'user', content: opening })
    for (const row of inFlight?.active ?? []) {
      if (row.before) visible.push({ role: 'assistant', content: row.before })
      visible.push({ role: 'user', content: row.content })
    }
    return visible
  }, [stored, opening, inFlight?.active])
  const loading = !!id && !history.data && history.isPending && !pending
  const home = !loading && !history.isError && !messages.length && !activeId && !tasks.length && !pendingPlan && !planNotice && !queue.rows.length
  const problem = error || draft.error || queue.error || resolveApproval.error?.message || resolvePlan.error?.message
  const hasReply = messages.at(-1)?.role === 'assistant' && !messages.at(-1)?.tool_calls?.length
  const showLive = running || (!!pending && !hasReply)
  const inspector = !!activeId && inspecting
  const turn = activeId || showLive ? (
    <>
      {activeId && id && window.taskmind && (
        <CollaborationProgress key={'team-' + activeId} id={id} runId={activeId} running={running} />
      )}
      <LiveAgentTurn key={activeId ?? 'starting'} runId={activeId} step={step} events={events}
        runStatus={status} verification={report} tasks={tasks} awaitingReceipt={!!pending}
        historyOnly={hasReply && !showLive}
        onRecover={() => act('recover')} />
    </>
  ) : <CurrentTaskPanel tasks={tasks} />
  const inlineTurn = hasReply && !showLive && status === 'completed'
  // 只关联本窗口画出的最终正文。宿主仍会验证连接、会话与版本，流式事件和旧缓存都不能单独作凭据。
  const replyTo = inlineTurn && !pending && history.data?.preference_result_id === activeId &&
    messages.at(-1)?.content?.trim() && (!report || report.status === 'satisfied') &&
    !last?.recovered_from_run_id ? activeId : null
  useEffect(() => {
    if (!inspector) return
    const box = root.current
    const trigger = box?.querySelector<HTMLButtonElement>('[data-execution-toggle]')
    box?.querySelector<HTMLButtonElement>('[data-execution-close]')?.focus()
    const escape = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented || document.querySelector('dialog[open], .command-palette-layer')) return
      setInspecting(false)
    }
    window.addEventListener('keydown', escape)
    return () => {
      window.removeEventListener('keydown', escape)
      trigger?.focus()
    }
  }, [inspector])
  useEffect(() => {
    const el = scroll.current
    if (!el) return
    const follow = () => { if (following.current) el.scrollTop = el.scrollHeight }
    const frame = requestAnimationFrame(follow)
    const observer = new ResizeObserver(follow)
    observer.observe(el)
    if (el.firstElementChild) observer.observe(el.firstElementChild)
    return () => { cancelAnimationFrame(frame); observer.disconnect() }
  }, [home, messages.length, activeId])

  return (
    <div className="chat-desk" ref={root}>
      <RunStatusBar key={activeId ?? 'idle'} title={home ? '本地工作区' : history.data?.conversation.title || '新任务'}
        home={home} hasRun={!!activeId} conversationSidebarOpen={conversationSidebarOpen}
        onToggleConversationSidebar={onToggleConversationSidebar} runStatus={status}
        activityOpen={inspector} onToggleActivity={() => {
          if (files?.activeId) files.close()
          setInspecting(value => !value)
        }}
        onStop={() => act('cancel')} />
      <div className="chat-stage">
        <main className="chat-column" data-home={home}>
          {!home && (
            <div className="chat-reading" ref={scroll} onScroll={e => {
              const el = e.currentTarget
              following.current = el.scrollHeight - el.scrollTop - el.clientHeight < 100
            }}>
              <div className="chat-body">
                {loading && <div role="status">正在加载会话…</div>}
                {history.isError && <p role="alert">无法读取会话。<button className="btn" onClick={() => void history.refetch()}>重试</button></p>}
                {earlier.more && (
                  <button className="chat-earlier" disabled={earlier.busy} onClick={() => void earlier.load()}>
                    {earlier.busy ? '正在加载…' : earlier.failed ? '加载失败，点击重试' : '加载更早的消息'}
                  </button>
                )}
                {messages.length > 0 && <MessageList messages={messages} initialProfile={earlier.profile} proof={report} beforeLastReply={inlineTurn ? turn : null}
                  afterLastReply={replyTo && usage?.resultId === replyTo && !history.isError ?
                    <PreferenceReceipt key={'preference-' + replyTo} items={usage.items}
                      onSkip={mode === 'normal' && !draft.skipPreferenceOnce ? () => skipOnce(true) : undefined} /> : null} />}
                {!inlineTurn && turn}
                {!!inFlight?.steering.length && <div className="tm-history" role="status">
                  {inFlight.steering.map(row => (
                    <div key={row.id} className="message-user">
                      <div className="message-user__body">
                        <div className="message-user__pending">等待插话</div>{attachmentSummary(row.content)}
                      </div>
                    </div>
                  ))}
                </div>}
                <DeliveryEvidence key={`proof-${activeId}`} report={report} artifacts={artifacts.data} />
                {pendingPlan && !planNotice && <PlanCard task={pendingPlan} busy={resolvePlan.isPending}
                  onAccept={taskId => resolvePlan.mutate({ taskId, accept: true })}
                  onReject={taskId => resolvePlan.mutate({ taskId, accept: false })} />}
                {planNotice && <p role="status">{planNotice}</p>}
                {approval && <ApprovalCard approval={approval} busy={resolveApproval.isPending}
                  onApprove={(approvalId, scope) => resolveApproval.mutate({ approvalId, allow: true, scope })}
                  onDeny={approvalId => resolveApproval.mutate({ approvalId, allow: false })} />}
              </div>
            </div>
          )}
          <ChatEmptyState home={home}>
            {problem && <div role="alert" className="chat-problem">{problem}</div>}
            {draft.skipPreferenceOnce && <div className="preference-skip" role="status">
              本次不学习也不使用日常偏好
              <button type="button" onClick={() => skipOnce(false)}>取消跳过</button>
            </div>}
            <QueueDock rows={queue.rows} paused={!!inbox?.paused} runId={inFlight?.run_id ?? null} mode={mode}
              busy={queue.busy} change={queue.change}
              restore={text => setDraft([draft.text, text].filter(Boolean).join('\n\n'))} />
            <Composer disabled={!!models.activating || loading || history.isError ||
              (runAction.isPending && !(runAction.variables.action === 'recover' && running))}
              home={home} sending={sending} running={running} onStop={() => void act('pause')}
              queueBusy={queue.busy}
              onSteerQueue={runId && canSteerAll
                ? () => void queue.change({ action: 'steer_all', run_id: runId }) : undefined}
              onResumeQueue={!running && inbox?.paused && queue.rows.length
                ? () => void queue.change({ action: 'resume' }) : undefined}
              onEnqueue={queue.sendViaInbox ? async (...args) => {
                setError('')
                setPlanNotice('')
                following.current = true
                await queue.enqueue(...args)
              } : undefined}
              mode={mode} onModeChange={setMode} commands={commands}
              onOpenModel={models.choices ? () => models.setMenu('model') : undefined}
              onOpenExtensions={kind => onSettings ? onSettings(kind === 'mcp' ? 'mcp' : 'extensions') : onNavigate('settings')}
              workspaceRoot={workspace?.current.root} files={draft.files} onFilesChange={setFiles}
              modelPicker={<ChatModelPicker state={models} disabled={queue.busy || loading}
                running={running} openSettings={() => onSettings ? onSettings('models') : onNavigate('settings')} />}
              value={draft.text} onValueChange={text => { queue.clearError(); setDraft(text) }} retryDraft={draft.review}
              onSend={async (content, delivery, review) => {
                setPlanNotice('')
                setError('')
                following.current = true
                setInspecting(false)
                const input = window.taskmind && mode === 'normal' && !delivery && crypto.randomUUID
                  ? draft.retryInput ?? {
                    input_id: crypto.randomUUID(),
                    ...(draft.skipPreferenceOnce ? { skip_preference_once: true } : replyTo ? { reply_to_result_id: replyTo } : {}),
                  } : undefined
                await submission.submit({ content, mode, delivery, review, input, model: models.selection,
                  previousRun: activeId, previousCount: count })
              }} />
          </ChatEmptyState>
        </main>
        {inspector && (
          <>
            <button className="chat-shade" aria-label="返回会话" onClick={() => setInspecting(false)} />
            <div className="chat-inspector">
              <RunActivity runId={activeId} onClose={() => setInspecting(false)} onOpenFullDetail={onOpenRun} />
            </div>
          </>
        )}
      </div>
    </div>
  )
}

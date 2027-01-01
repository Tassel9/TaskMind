import { useQuery, useQueryClient } from '@tanstack/react-query'
import { PanelLeftOpen, ShieldCheck, WifiOff } from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'

import { listApprovals } from './api/approvals'
import { listArtifacts } from './api/artifacts'
import { getComputerStatus } from './api/computer'
import { deleteConversation, listConversations, renameConversation } from './api/conversations'
import { listRuns } from './api/runs'
import type { Conversation, Run } from './api/types'
import { modelKey, rememberModel } from './api/chatModel'
import { useEventsStore } from './stores/events'
import { WorkspaceHistory, WorkspaceSession } from './components/WorkspaceSession'
import { useWorkspaceChat, useWorkspaceDrafts } from './components/workspaceContext'
import { toast } from './stores/toasts'
import { createDesktopNotificationController } from './notifications/desktop'
import { startMandateDelivery } from './notifications/mandates'
import { mandateKey, openMandate, type ReminderLink } from './api/mandates'
import ConversationList from './components/ConversationList'
import { ArtifactLayout } from './components/ArtifactLayout'
import Sidebar from './components/Sidebar'
import { ToastViewport } from './components/ToastViewport'
import ApprovalsPage from './pages/ApprovalsPage'
import ArtifactsPage from './pages/ArtifactsPage'
import AutomationsPage from './pages/AutomationsPage'
import ChatPage from './pages/ChatPage'
import ComputerPage from './pages/ComputerPage'
import MemoryPage from './pages/MemoryPage'
import RunDetailPage from './pages/RunDetailPage'
import RunsPage from './pages/RunsPage'
import SettingsPage, { type SettingsSection } from './pages/SettingsPage'
import './navigation.css'

export type PageKey =
  | 'chat'
  | 'runs'
  | 'automations'
  | 'approvals'
  | 'artifacts'
  | 'computer'
  | 'memory'
  | 'settings'

export default function App(): React.JSX.Element {
  const connect = useEventsStore(state => state.connect)
  const disconnect = useEventsStore(state => state.disconnect)
  useEffect(() => {
    connect()
    return () => disconnect()
  }, [connect, disconnect])
  return <WorkspaceSession><WorkspacePage /></WorkspaceSession>
}

function WorkspacePage(): React.JSX.Element {
  const queryClient = useQueryClient()
  const [page, setPage] = useState<PageKey>('chat')
  const [settingsSection, setSettingsSection] = useState<SettingsSection>('general')
  const [followup, setFollowup] = useState<ReminderLink>()
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null)
  const [selectedConversationId, setSelectedConversationId] = useWorkspaceChat()
  const [sidebarOpen, setSidebarOpen] = useState(true)
  // 未发送的草稿不创建会话。切换到管理页时也保留各个会话的输入。
  const [drafts, setDrafts] = useWorkspaceDrafts()
  const [everConnected, setEverConnected] = useState(false)

  const connected = useEventsStore((state) => state.connected)
  const runStatuses = useEventsStore((state) => state.runStatuses)

  useEffect(() => {
    if (connected) setEverConnected(true)
  }, [connected])

  useEffect(() => {
    const controller = createDesktopNotificationController()
    controller?.start()
    return () => controller?.stop()
  }, [])

  const showFollowup = useCallback((link: ReminderLink) => {
    setSelectedRunId(null)
    setFollowup(link)
    setPage('automations')
  }, [])

  useEffect(() => window.taskmind?.onReminderClick?.(showFollowup), [showFollowup])
  useEffect(() => {
    if (!connected || !followup) return
    void openMandate(followup).then(
      () => queryClient.invalidateQueries({ queryKey: mandateKey }),
      () => toast.info('暂时无法核对该提醒，请查看最新跟进记录。'),
    )
  }, [connected, followup, queryClient])

  useEffect(() => {
    if (!connected) return
    return startMandateDelivery(() => {
      void queryClient.invalidateQueries({ queryKey: mandateKey })
      void queryClient.invalidateQueries({ queryKey: ['connections'] })
      void queryClient.invalidateQueries({ queryKey: ['dependency-tasks'] })
    }, showFollowup)
  }, [connected, queryClient, showFollowup])

  const pendingApprovalsQuery = useQuery({
    queryKey: ['sidebar-approvals'],
    queryFn: () => listApprovals('pending'),
    refetchInterval: 4000,
    enabled: connected,
  })

  const conversations = useQuery({
    queryKey: ['conversations'],
    queryFn: () => listConversations(),
    enabled: connected,
  })
  // 与执行历史共享查询。断线重连时以持久化结果校正未收到的终态。
  const runs = useQuery({
    queryKey: ['runs'],
    queryFn: () => listRuns({ limit: 100 }),
    enabled: connected,
  })

  const artifactsIndicatorQuery = useQuery({
    queryKey: ['rail-artifacts'],
    queryFn: () => listArtifacts({ limit: 1 }),
    refetchInterval: 6000,
    enabled: connected,
  })
  const hasArtifacts = (artifactsIndicatorQuery.data?.length ?? 0) > 0
  const computerIndicatorQuery = useQuery({
    queryKey: ['computer-status'],
    queryFn: getComputerStatus,
    refetchInterval: 3000,
    enabled: connected,
    retry: false,
  })
  const computerActive = Boolean(computerIndicatorQuery.data?.lease?.busy)

  const running = new Set(Object.keys(runStatuses).filter(id => runStatuses[id] === 'running'))
  for (const run of runs.data ?? []) {
    if (run.status === 'running' && !runStatuses[run.id]) running.add(run.id)
    if (run.status !== 'running' && run.status !== 'pending') running.delete(run.id)
  }
  const pendingApprovalCount = pendingApprovalsQuery.data?.length ?? 0

  const navigate = (next: PageKey): void => {
    setSettingsSection('general')
    setFollowup(undefined)
    setPage(next)
    setSelectedRunId(null)
  }

  const openRun = (runId: string): void => {
    setSelectedRunId(runId)
    setPage('runs')
  }

  const openConversation = (conversationId: string | null): void => {
    setFollowup(undefined)
    setSelectedConversationId(conversationId)
    setSelectedRunId(null)
    setPage('chat')
  }

  const newConversation = (): void => {
    openConversation(null)
    requestAnimationFrame(() => {
      document.querySelector<HTMLTextAreaElement>('.workspace-main textarea[aria-label="消息输入框"]')?.focus()
    })
  }

  const rename = async (id: string, title: string): Promise<void> => {
    try {
      const updated = await renameConversation(id, title)
      queryClient.setQueryData<Conversation[]>(['conversations'], previous =>
        previous?.map(item => item.id === id ? updated : item))
      void queryClient.invalidateQueries({ queryKey: ['conversation', id] })
    } catch (error) {
      toast.error(`重命名失败：${error instanceof Error ? error.message : String(error)}`)
    }
  }

  const remove = async (id: string): Promise<void> => {
    try {
      if (!await deleteConversation(id)) throw new Error('未收到删除确认')
    } catch (error) {
      toast.error(`删除会话失败：${error instanceof Error ? error.message : String(error)}`)
      throw error
    }
    setSelectedConversationId(current => current === id ? null : current)
    rememberModel(modelKey(id, ''))
    setDrafts(previous => {
      const next = { ...previous }
      delete next[id]
      return next
    })
    queryClient.setQueryData<Conversation[]>(['conversations'], previous =>
      previous?.filter(item => item.id !== id))
    // 在详情页删掉所属会话时回到执行历史，避免继续轮询已失效的运行。
    setSelectedRunId(current => current && queryClient.getQueryData<Run>(['run', current])?.conversation_id === id
      ? null : current)
    for (const key of ['conversation', 'chat-inbox', 'chat-latest', 'chat-plan', 'pending-plan', 'tasks']) {
      queryClient.removeQueries({ queryKey: [key, id] })
    }
    for (const key of ['conversations', 'runs', 'artifacts', 'approvals', 'automations', 'sidebar-approvals', 'rail-artifacts']) {
      void queryClient.invalidateQueries({ queryKey: [key] })
    }
  }

  const toggleSidebar = (): void => setSidebarOpen(open => !open)

  return (
    <div className="app-shell workspace-shell" data-window-platform={window.taskmind?.platform}>
      <Sidebar
        open={sidebarOpen}
        current={page}
        onNavigate={navigate}
        onNew={newConversation}
        onToggle={toggleSidebar}
        connected={connected}
        badges={{
          runs: running.size,
          approvals: pendingApprovalCount,
        }}
        dots={{
          artifacts: hasArtifacts,
          computer: computerActive,
        }}
      >
        <WorkspaceHistory />
        <ConversationList
          conversations={conversations.data ?? []}
          selectedId={page === 'chat' ? selectedConversationId : null}
          onSelect={openConversation}
          onRename={rename}
          onDelete={remove}
          runs={runs.data}
          pendingApprovals={pendingApprovalsQuery.data}
          loading={connected && conversations.isPending}
          onRetry={conversations.isError ? () => void conversations.refetch() : undefined}
        />
      </Sidebar>
      <ArtifactLayout scope={page + '/' + (selectedRunId ?? selectedConversationId ?? '')}>
        {!sidebarOpen && page !== 'chat' && (
          <div className="workspace-toolbar">
            <button type="button" aria-label="展开侧栏" onClick={toggleSidebar} title="展开侧栏">
              <PanelLeftOpen size={17} aria-hidden="true" /> 展开侧栏
            </button>
          </div>
        )}
        {(!connected && (everConnected || !sidebarOpen)) || (!sidebarOpen && pendingApprovalCount > 0) ? (
          <div className="workspace-alert" role="status">
            {!connected && <><WifiOff size={15} aria-hidden="true" />{everConnected ? '本地服务已断开，正在重连…' : '正在连接本地服务…'}</>}
            {!sidebarOpen && pendingApprovalCount > 0 && (
              <button type="button" onClick={() => navigate('approvals')}>
                <ShieldCheck size={15} aria-hidden="true" /> 待审批 {pendingApprovalCount}
              </button>
            )}
          </div>
        ) : null}
        {page === 'chat' && (
          <ChatPage
            onSettings={section => { navigate('settings'); setSettingsSection(section) }}
            onNavigate={navigate}
            onOpenRun={openRun}
            selectedId={selectedConversationId}
            onConversationChange={setSelectedConversationId}
            onNewConversation={newConversation}
            conversationSidebarOpen={sidebarOpen}
            onToggleConversationSidebar={toggleSidebar}
            drafts={drafts}
            setDrafts={setDrafts}
          />
        )}
        {page === 'runs' &&
          (selectedRunId ? (
            <RunDetailPage
              runId={selectedRunId}
              onBack={() => setSelectedRunId(null)}
              onOpenConversation={openConversation}
              onOpenRun={openRun}
            />
          ) : (
            <RunsPage openRun={openRun} />
          ))}
        {page === 'automations' && <AutomationsPage focus={followup} onOpenConversation={openConversation} />}
        {page === 'approvals' && <ApprovalsPage />}
        {page === 'artifacts' && <ArtifactsPage onOpenRun={openRun} />}
        {page === 'computer' && <ComputerPage />}
        {page === 'memory' && <MemoryPage />}
        {page === 'settings' && <SettingsPage initialSection={settingsSection} />}
      </ArtifactLayout>
      <ToastViewport />
    </div>
  )
}

import { QueryClient, QueryClientProvider, useIsMutating } from '@tanstack/react-query'
import { Check, ChevronDown, FolderOpen, FolderPlus, SquareArrowOutUpRight } from 'lucide-react'
import {
  createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState,
  type Dispatch, type ReactNode, type SetStateAction,
} from 'react'
import type { Drafts } from '../pages/useChatSubmission'
import { rpcClient } from '../rpc'
import { RpcMethods } from '../rpc/methods'
import { resetWorkspaceEvents, useEventsStore } from '../stores/events'
import { toast, useToastsStore } from '../stores/toasts'
import { ChoicePopover } from './ChoicePopover'

interface Workspace {
  root: string
  default: string
  recent: string[]
  switchable: boolean
  live_switch?: boolean
  background?: string[]
}
interface Scope {
  current: Workspace
  select: (path: string) => Promise<void>
}
const Context = createContext<Scope | null>(null)
export const useWorkspace = () => useContext(Context)
type DraftState = [Drafts, Dispatch<SetStateAction<Drafts>>]
const DraftContext = createContext<DraftState | null>(null)
type ChatState = [string | null, Dispatch<SetStateAction<string | null>>]
const ChatContext = createContext<ChatState | null>(null)
const newCache = () => new QueryClient({
  defaultOptions: { queries: { refetchOnWindowFocus: false, retry: 1 } },
})

export function useWorkspaceDrafts(): DraftState {
  const fallback = useState<Drafts>({})
  return useContext(DraftContext) ?? fallback
}

export function useWorkspaceChat(): ChatState {
  const fallback = useState<string | null>(null)
  return useContext(ChatContext) ?? fallback
}

function DesktopSession({ children }: { children: ReactNode }) {
  const connected = useEventsStore(state => state.connected)
  const [current, setCurrent] = useState<Workspace>()
  const [pending, setPending] = useState('')
  const [problem, setProblem] = useState('')
  const [retry, setRetry] = useState(0)
  const [bank, setBank] = useState<Record<string, Drafts>>({})
  const [chats, setChats] = useState<Record<string, string | null>>({})
  const lastRoot = useRef('')
  const target = useRef('')
  const [cache, setCache] = useState(newCache)

  const activate = useCallback((info: Workspace) => {
    if (!info?.root) throw new Error('未获取到工作区信息。')
    if (lastRoot.current && lastRoot.current !== info.root) {
      setCache(newCache())
      resetWorkspaceEvents()
      useToastsStore.setState({ toasts: [] })
    }
    lastRoot.current = info.root
    if (target.current && info.root !== target.current) toast.error('无法打开所选文件夹，已返回可用工作区。')
    target.current = ''
    setCurrent(info)
    setPending('')
    setProblem('')
  }, [])

  useEffect(() => {
    if (!connected) return
    let alive = true
    void rpcClient.call<Workspace>(RpcMethods.workspaceGet, {}).then(info => {
      if (!alive) return
      activate(info)
    }).catch(error => {
      if (alive) setProblem(error.message)
    })
    return () => { alive = false }
  }, [connected, retry, activate])

  useEffect(() => {
    if (!connected || pending || !current?.background?.length) return
    let live = true
    const timer = setInterval(() => {
      void rpcClient.call<Workspace>(RpcMethods.workspaceGet, {}).then(next => {
        if (live && !target.current && next.root === current.root) setCurrent(next)
      }).catch(() => {})
    }, 4000)
    return () => { live = false; clearInterval(timer) }
  }, [connected, pending, current])

  useLayoutEffect(() => {
    const shell = document.querySelector<HTMLElement>('.workspace-shell')
    if (!pending || !shell) return
    shell.inert = true
    return () => { shell.inert = false }
  }, [pending])

  const select = async (path: string) => {
    if (!current || target.current || path === current.root) return
    setPending(path)
    target.current = path
    try {
      const result = await rpcClient.call<Workspace & { switching: boolean }>(
        RpcMethods.workspaceSwitch, { path, current: current.root }, { timeoutMs: 0 },
      )
      if (result.switching) {
        // Older hosts send the new catalog when the connection comes back.
        target.current = result.root
        return
      }
      if (result.live_switch) return activate(result)
    } catch (error) {
      toast.error(error instanceof Error ? error.message : '无法切换工作区')
    }
    setPending('')
    target.current = ''
  }

  const root = current?.root ?? ''
  const chat: ChatState = [chats[root] ?? null, change => setChats(previous => ({
    ...previous, [root]: typeof change === 'function' ? change(previous[root] ?? null) : change,
  }))]
  const drafts: DraftState = [bank[root] ?? {}, change => setBank(previous => ({
    ...previous, [root]: typeof change === 'function' ? change(previous[root] ?? {}) : change,
  }))]
  return <>
    {current && <Context.Provider value={{ current, select }}>
      <DraftContext.Provider value={drafts}>
        <ChatContext.Provider value={chat}>
          <QueryClientProvider key={root} client={cache}>{children}</QueryClientProvider>
        </ChatContext.Provider>
      </DraftContext.Provider>
    </Context.Provider>}
    {current && pending && !problem && <div className="tm-workspace-progress" role="status">
      <span className="spinner" />正在切换工作区…
    </div>}
    {(!current || problem) && <div className="tm-workspace-loading" role="status">
      {problem ? <>{problem}<button className="btn" onClick={() => setRetry(i => i + 1)}>重试</button></> :
        <><span className="spinner" />正在连接本地服务…</>}
    </div>}
  </>
}

export function WorkspaceSession({ children }: { children: ReactNode }) {
  return window.taskmind?.pickWorkspaceDirectory
    ? <DesktopSession>{children}</DesktopSession> : <>{children}</>
}

export function WorkspacePicker({ home }: { home: boolean }) {
  const scope = useWorkspace()
  if (!scope) return home ? <><FolderOpen size={16} aria-hidden />本地工作区</> : null
  return <FolderMenu scope={scope} home={home} />
}

function useWorkspaceLocked(current: Workspace) {
  const busy = useIsMutating({
    predicate: mutation => !current.live_switch || mutation.options.mutationKey?.[0] !== 'chat-send',
  }) > 0
  const connected = useEventsStore(state => state.connected)
  const running = useEventsStore(state => Object.values(state.runStatuses).some(s => s === 'running' || s === 'pending'))
  return busy || (running && !current.live_switch) || !connected || !current.switchable
}

function folders(current: Workspace) {
  const paths = [...new Set([current.root, ...current.recent, current.default])]
  const labels = new Map<string, string>()
  const used = new Set<string>()
  const duplicates = new Set<string>()
  for (const path of paths) {
    const label = path === current.default ? '本地工作区' : path.split(/[\\/]/).pop() || path
    labels.set(path, label)
    if (used.has(label)) duplicates.add(label)
    used.add(label)
  }
  const name = (path: string) => {
    const label = labels.get(path) ?? path
    return duplicates.has(label) ? path.split(/[\\/]/).slice(-2).join('/') : label
  }
  return { paths, name }
}

async function browseFolder(scope: Scope) {
  try {
    const path = await window.taskmind?.pickWorkspaceDirectory?.()
    if (path) await scope.select(path)
  } catch { toast.error('无法打开文件夹选择器。') }
}

export function WorkspaceHistory() {
  const scope = useWorkspace()
  return scope ? <HistoryList scope={scope} /> : null
}

function HistoryList({ scope }: { scope: Scope }) {
  const { current, select } = scope
  const locked = useWorkspaceLocked(current)
  const [expanded, setExpanded] = useState(false)
  const { paths, name } = folders(current)
  return <section className="tm-folders" aria-label="历史工作区">
    <div className="tm-folders-head">
      <span>工作区</span>
      <button type="button" className="workspace-icon" onClick={() => void browseFolder(scope)}
        disabled={locked} aria-label="打开其他工作区" title="打开其他工作区"><FolderPlus size={15} /></button>
    </div>
    <div className="tm-folder-rows">
      {(expanded ? paths : paths.slice(0, 3)).map(path => {
        const active = current.root === path
        return <button type="button" key={path} className="tm-folder-row" title={path}
          aria-current={active ? 'true' : undefined} disabled={locked && !active}
          onClick={() => void select(path)}>
          <FolderOpen size={15} /><span>{name(path)}</span>
          {current.background?.includes(path) && <small>进行中</small>}
          {active && <Check size={14} />}
        </button>
      })}
    </div>
    {paths.length > 3 && <button type="button" className="tm-folder-more" aria-expanded={expanded}
      onClick={() => setExpanded(value => !value)}>
      {expanded ? '收起' : '全部工作区（' + paths.length + '）'}<ChevronDown size={13} />
    </button>}
  </section>
}

function FolderMenu({ scope, home }: { scope: Scope; home: boolean }) {
  const [open, setOpen] = useState(false)
  const anchor = useRef<HTMLButtonElement>(null)
  const { current, select } = scope
  const locked = useWorkspaceLocked(current)
  const { paths, name } = folders(current)
  const choose = (path: string) => {
    setOpen(false)
    void select(path)
  }
  const browse = async () => {
    setOpen(false)
    await browseFolder(scope)
  }
  const reveal = async () => {
    setOpen(false)
    try {
      if (await window.taskmind?.openWorkspaceDirectory?.(current.root)) return
    } catch { /* same feedback for a missing directory and a shell error */ }
    toast.error('无法打开当前文件夹，请检查目录是否存在。')
  }

  return <>
    <button className="tm-project" ref={anchor} type="button" title={current.root}
      aria-haspopup="dialog" aria-expanded={open} aria-label={'切换工作区，当前为' + name(current.root)}
      onClick={() => setOpen(v => !v)}>
      <FolderOpen size={16} aria-hidden /><span>{name(current.root)}</span><ChevronDown size={13} aria-hidden />
    </button>
    {!home && <span aria-hidden className="tm-project-divider">/</span>}
    {open && <ChoicePopover wide label="选择工作区" anchor={anchor} close={() => setOpen(false)}>
      <div className="tm-choices-title">历史工作区 · 选择后直接切换</div>
      {paths.map(path => <button key={path} type="button" title={path}
        aria-pressed={path === current.root} disabled={locked && path !== current.root} onClick={() => choose(path)}>
        <FolderOpen size={16} /><span>{name(path)}<small dir="auto">{path}</small></span>
        {path === current.root && <Check size={15} />}
      </button>)}
      <hr />
      <button type="button" onClick={reveal}><SquareArrowOutUpRight size={15} />在资源管理器中打开</button>
      <button type="button" disabled={locked} onClick={browse}><FolderPlus size={16} />选择其他文件夹…</button>
      {locked && <div className="tm-choices-title">{!current.switchable ? '当前服务不支持切换' : '当前操作结束后可切换'}</div>}
    </ChoicePopover>}
  </>
}

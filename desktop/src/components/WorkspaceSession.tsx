import { QueryClient, QueryClientProvider, useIsMutating } from '@tanstack/react-query'
import { Check, ChevronDown, FolderOpen, FolderPlus, SquareArrowOutUpRight } from 'lucide-react'
import {
  createContext, useContext, useEffect, useRef, useState,
  type Dispatch, type ReactNode, type SetStateAction,
} from 'react'
import type { Drafts } from '../pages/useChatSubmission'
import { rpcClient } from '../rpc'
import { RpcMethods } from '../rpc/methods'
import { useEventsStore } from '../stores/events'
import { toast, useToastsStore } from '../stores/toasts'
import { ChoicePopover } from './ChoicePopover'
import { ConfirmDialog } from './ConfirmDialog'

interface Workspace {
  root: string
  default: string
  recent: string[]
  switchable: boolean
}
interface Scope {
  current: Workspace
  select: (path: string) => Promise<void>
}
const Context = createContext<Scope | null>(null)
export const useWorkspace = () => useContext(Context)
type DraftState = [Drafts, Dispatch<SetStateAction<Drafts>>]
const DraftContext = createContext<DraftState | null>(null)
const newCache = () => new QueryClient({
  defaultOptions: { queries: { refetchOnWindowFocus: false, retry: 1 } },
})

export function useWorkspaceDrafts(): DraftState {
  const fallback = useState<Drafts>({})
  return useContext(DraftContext) ?? fallback
}

function DesktopSession({ children }: { children: ReactNode }) {
  const connected = useEventsStore(state => state.connected)
  const [current, setCurrent] = useState<Workspace>()
  const [pending, setPending] = useState('')
  const [problem, setProblem] = useState('')
  const [retry, setRetry] = useState(0)
  const [bank, setBank] = useState<Record<string, Drafts>>({})
  const lastRoot = useRef('')
  const target = useRef('')
  const [cache, setCache] = useState(newCache)

  useEffect(() => {
    if (!connected) return
    let alive = true
    void rpcClient.call<Workspace>(RpcMethods.workspaceGet, {}).then(info => {
      if (!alive) return
      if (!info?.root) throw new Error('未获取到工作区信息。')
      if (lastRoot.current && lastRoot.current !== info.root) {
        // Reset every page and query, including approvals, task history and settings.
        setCache(newCache())
        useEventsStore.setState({ eventsByRun: {}, streamTextByRun: {}, reasoningByRun: {}, runStatuses: {}, verifications: {} })
        useToastsStore.setState({ toasts: [] })
      }
      lastRoot.current = info.root
      if (target.current && info.root !== target.current) toast.error('无法打开所选文件夹，已返回可用工作区。')
      target.current = ''
      setCurrent(info)
      setPending('')
      setProblem('')
    }).catch(error => {
      if (alive) setProblem(error.message)
    })
    return () => { alive = false }
  }, [connected, retry])

  const select = async (path: string) => {
    if (!current || target.current || path === current.root) return
    setPending(path)
    target.current = path
    try {
      const result = await rpcClient.call<{ root: string; switching: boolean }>(
        RpcMethods.workspaceSwitch, { path, current: current.root },
      )
      if (result.switching) {
        target.current = result.root
        return
      }
    } catch (error) {
      toast.error(error instanceof Error ? error.message : '无法切换工作区')
    }
    setPending('')
    target.current = ''
  }

  const root = current?.root ?? ''
  const drafts: DraftState = [bank[root] ?? {}, change => setBank(previous => ({
    ...previous, [root]: typeof change === 'function' ? change(previous[root] ?? {}) : change,
  }))]
  return <>
    {current && !pending && <Context.Provider value={{ current, select }}>
      <DraftContext.Provider value={drafts}>
        <QueryClientProvider key={root} client={cache}>{children}</QueryClientProvider>
      </DraftContext.Provider>
    </Context.Provider>}
    {(!current || pending || problem) && <div className="tm-workspace-loading" role="status">
      {problem ? <>{problem}<button className="btn" onClick={() => setRetry(i => i + 1)}>重试</button></> :
        <><span className="spinner" />{pending ? '正在切换工作区…' : '正在连接本地服务…'}</>}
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

function FolderMenu({ scope, home }: { scope: Scope; home: boolean }) {
  const [open, setOpen] = useState(false)
  const [confirm, setConfirm] = useState('')
  const anchor = useRef<HTMLButtonElement>(null)
  const busy = useIsMutating() > 0
  const connected = useEventsStore(state => state.connected)
  const running = useEventsStore(state => Object.values(state.runStatuses).some(s => s === 'running' || s === 'pending'))
  const { current, select } = scope
  const locked = busy || running || !connected || !current.switchable
  const paths = [...new Set([current.root, current.default, ...current.recent])]
  const name = (path: string) => path === current.default ? '本地工作区' : path.split(/[\\/]/).pop()
  const choose = (path: string) => {
    setOpen(false)
    if (path && path !== current.root) setConfirm(path)
  }
  const browse = async () => {
    setOpen(false)
    try {
      const path = await window.taskmind?.pickWorkspaceDirectory?.()
      if (path) choose(path)
    } catch { toast.error('无法打开文件夹选择器。') }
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
      <div className="tm-choices-title">工作区</div>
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
    <ConfirmDialog open={!!confirm} title={'切换到“' + name(confirm) + '”？'} tone="primary"
      message={<><p className="tm-directory-path">{confirm}</p>助手将使用这个目录读写文件。各工作区的会话与任务分开保存，定时任务只在所属工作区打开时运行。</>}
      confirmLabel="切换工作区" onConfirm={() => { setConfirm(''); void select(confirm) }} onCancel={() => setConfirm('')} />
  </>
}

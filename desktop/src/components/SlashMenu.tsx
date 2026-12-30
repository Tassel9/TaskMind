import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type RefObject } from 'react'
import { createPortal } from 'react-dom'
import {
  Blocks, Bot, Box, FilePlus2, ListChecks, Paperclip, Plug, Puzzle, RefreshCw, ShieldCheck, Sparkles, X,
  type LucideIcon,
} from 'lucide-react'

import { listExtensionCommands, type ExtensionCommands } from '../api/extensions'
import { RpcError, RpcErrorCode } from '../rpc/errors'
import { useEventsStore } from '../stores/events'
import { capabilityKey, matchScore, slashAt, withCapabilities, type Capability, type SlashToken } from '../agent/slash'
import './SlashMenu.css'

interface SlashProps {
  input: RefObject<HTMLTextAreaElement>
  text: string
  items: Capability[]
  change: (value: string) => void
  disabled: boolean
  planning: boolean
  pickFile?: () => void
  togglePlan?: () => void
  openModel?: () => void
  openExtensions?: (kind?: Capability['kind']) => void
  newChat?: () => void
  artifacts?: () => void
}

interface Entry {
  group: string
  label: string
  alias: string
  description: string
  icon: LucideIcon
  run: () => void
  available?: number
  capability?: Capability
  approval?: boolean
}

export function CapabilityTags({ items, remove }: {
  items: Capability[]
  remove?: (index: number) => void
}) {
  if (!items.length) return null
  return <div className="capability-tags">
    {items.map((item, i) => {
      const Icon = item.kind === 'skill' ? Sparkles : Plug
      const label = item.kind === 'skill' ? item.name : item.name.slice(5).replace('__', ' · ')
      return <span className="capability-tag" title={capabilityKey(item)} key={i}>
        <Icon size={14} aria-hidden /><span>{label}</span>
        {remove && <button type="button" aria-label={'移除 ' + label} onClick={() => remove(i)}><X size={13} /></button>}
      </span>
    })}
  </div>
}

/** The textarea retains focus. The menu follows the composer outside scrolling containers. */
function SlashPanel({ input, id, rows, active, highlight, status }: {
  input: SlashProps['input']
  id: string
  rows: Entry[]
  active: number
  highlight: (index: number) => void
  status: string
}) {
  const panel = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const anchor = input.current?.closest('.composer')
    const el = panel.current
    if (!anchor || !el) return
    const position = () => {
      const box = anchor.getBoundingClientRect()
      const top = anchor.closest('.chat-column')?.getBoundingClientRect().top ?? 0
      const above = box.top - top - 12
      const below = window.innerHeight - box.bottom - 12
      const flip = above < 134 && below > above
      el.style.left = box.left + 'px'
      el.style.width = box.width + 'px'
      const space = Math.max(80, Math.min(400, flip ? below : above))
      // At rest leave the last visible option fully readable on short windows.
      let height = 0
      for (let row = el.firstElementChild; row instanceof HTMLElement; row = row.nextElementSibling) {
        const edge = row.offsetTop + row.offsetHeight + 5
        if (edge > space) break
        height = edge
      }
      el.style.maxHeight = (height || space) + 'px'
      el.style.bottom = flip ? 'auto' : window.innerHeight - box.top + 4 + 'px'
      el.style.top = flip ? box.bottom + 4 + 'px' : 'auto'
    }
    position()
    const observer = new ResizeObserver(position)
    observer.observe(anchor)
    window.addEventListener('resize', position)
    const column = anchor.closest('.chat-column')
    column?.addEventListener('scroll', position)
    return () => {
      observer.disconnect()
      window.removeEventListener('resize', position)
      column?.removeEventListener('scroll', position)
    }
  }, [input, rows.length, status])
  useLayoutEffect(() => {
    const el = panel.current
    if (!el) return
    if (active <= 0) el.scrollTop = 0
    else el.querySelector<HTMLElement>('[aria-selected=true]')?.scrollIntoView({ block: 'nearest' })
  }, [active, rows.length])

  return createPortal(
    <div className="slash-menu" role="listbox" aria-label="快捷指令与扩展" ref={panel} id={id}
      onMouseDown={event => event.preventDefault()}>
      {rows.map(({ group, icon: Icon, label, alias, available, description, approval, run }, index) =>
        <div key={index} role="presentation">
          {group !== rows[index - 1]?.group && <div className="slash-group">{group}</div>}
          <button type="button" tabIndex={-1} role="option" id={id + '-' + index}
            title={[label, alias, description].join(' · ')} aria-selected={index === active}
            onMouseMove={() => highlight(index)} onClick={run}>
            <Icon size={16} strokeWidth={1.65} aria-hidden />
            <span className="slash-name">{label}</span>
            <span className="slash-alias">{alias}</span>
            {available !== undefined && <span className="slash-alias">{available} 个可用</span>}
            {approval && <span className="slash-approval"><ShieldCheck size={13} />需审批</span>}
            <span className="slash-description">{description}</span>
          </button>
        </div>)}
      {status && <div className="slash-status" role="status">{status}</div>}
    </div>, document.body,
  )
}

export function useSlashMenu(props: SlashProps) {
  const { input, text, items, change, disabled, planning, pickFile, togglePlan, openModel, openExtensions, newChat, artifacts } = props
  const id = useId()
  const [token, setToken] = useState<SlashToken>()
  const [index, setIndex] = useState(0)
  const [result, setResult] = useState<ExtensionCommands | 'outdated' | 'failed'>()
  const catalog = typeof result === 'object' ? result : undefined
  const [retry, setRetry] = useState(0)
  const connected = useEventsStore(state => state.connected)
  const cursor = useRef<number>()
  const close = () => setToken(undefined)
  const lookup = !!token && !disabled && !planning && connected

  // Fetch once per opening, never on each keystroke or for an ordinary message.
  useEffect(() => {
    setResult(undefined)
    if (!lookup) return
    let live = true
    void listExtensionCommands().then(
      data => { if (live) setResult(data) },
      error => {
        if (live) setResult(error instanceof RpcError && error.code === RpcErrorCode.MethodNotFound
          ? 'outdated' : 'failed')
      },
    )
    return () => { live = false }
  }, [lookup, retry])

  useEffect(() => {
    const el = input.current
    if (!el || cursor.current === undefined) return
    el.setSelectionRange(cursor.current, cursor.current)
    cursor.current = undefined
  })

  function update(value: string, caret: number) {
    setIndex(0)
    setToken(slashAt(value, caret))
  }

  function inspect(el: HTMLTextAreaElement) {
    if (el.selectionStart !== el.selectionEnd) close()
    else update(el.value, el.selectionStart)
  }

  function replace(replacement = '', next = items) {
    if (!token) return
    const value = text.slice(0, token.start) + replacement + text.slice(token.end)
    cursor.current = token.start + replacement.length
    change(withCapabilities(next, value))
    if (replacement) update(value, cursor.current)
    else close()
  }

  function remove(i: number) {
    if (disabled) return
    close()
    change(withCapabilities(items.filter((_, index) => index !== i), text))
    input.current?.focus()
  }

  const entries: Entry[] = []
  function action(group: string, label: string, alias: string, description: string, icon: LucideIcon, run?: () => void) {
    if (run) entries.push({ group, label, alias, description, icon, run: () => { replace(); run() } })
  }
  function extension(capability: Capability, label: string, alias: string, description: string, approval = false) {
    if (token?.kind && token.kind !== capability.kind) return
    const skill = capability.kind === 'skill'
    const included = items.some(item => capabilityKey(item) === capabilityKey(capability))
    entries.push({
      group: skill ? '技能' : 'MCP 工具', icon: skill ? Sparkles : Plug,
      capability, label, alias, description: included ? '已添加' : description, approval,
      run: () => replace('', included ? items : [...items, capability]),
    })
  }

  if (token && !disabled) {
    if (!token.kind) {
      action('添加', '文件', 'file', '选择本地文件作为附件', Paperclip, pickFile)
      if (!planning) {
        // 在已有正文前筛选时，避免把光标右侧的单词提前认作已提交的技能名。
        const separator = token.end < text.length ? ':' : ' '
        entries.push(
          {
            group: '添加', label: '技能', alias: 'skill', icon: Sparkles, available: catalog?.skills.length,
            description: catalog?.skills.length === 0 ? '安装或启用技能' : '按名称或用途选择技能',
            run: () => replace('/skill' + separator),
          },
          {
            group: '添加', label: 'MCP 工具', alias: 'mcp', icon: Plug,
            available: catalog?.mcp_error ? undefined : catalog?.tools.length,
            description: catalog?.mcp_error ? '无法读取 MCP 配置'
              : catalog?.tools.length === 0 ? '添加或检查 MCP 服务' : '选择已连接的工具',
            run: () => replace('/mcp' + separator),
          },
        )
      }
      action('添加', '计划', 'plan', planning ? '退出规划模式' : '进入规划模式', ListChecks, togglePlan)
      action('指令', '模型', 'model', '选择本次会话使用的模型', Bot, openModel)
      action('指令', '新任务', 'new', '开始新对话', FilePlus2, newChat)
      action('指令', '交付物', 'artifacts', '查看已生成的文件', Box, artifacts)
      action('指令', '扩展管理', 'extensions', '安装或管理技能和 MCP 服务', Blocks, openExtensions)
    }
    if (lookup && catalog) {
      for (const skill of catalog.skills) {
        extension({ kind: 'skill', name: skill.name }, skill.name, skill.scope === 'project' ? '项目' : '个人', skill.description)
      }
      for (const tool of catalog.tools) {
        extension({ kind: 'mcp', name: tool.name }, tool.name.slice(('mcp__' + tool.server + '__').length), tool.server,
          tool.description, tool.permission === 'human_approval')
      }
    }
  }
  const query = token?.query ?? ''
  const score = (entry: Entry) => matchScore(query, [entry.label, entry.alias, entry.capability?.name ?? ''], entry.description)
  const rows = query ? entries.map(entry => ({ entry, rank: score(entry) }))
    .filter(row => Number.isFinite(row.rank)).sort((a, b) => a.rank - b.rank).map(row => row.entry) : entries
  let status = ''
  if (planning && token?.kind) {
    status = '切换到普通模式后可使用技能和 MCP 工具'
  } else if (!connected && token?.kind) {
    status = '本地服务已断开，重连后将刷新扩展'
  } else if (lookup && result === undefined) {
    status = '正在读取可用扩展…'
  } else if (lookup && result === 'outdated') {
    status = '本地服务版本过旧，请退出旧服务并启动新版 TaskMind。'
  } else if (lookup && result === 'failed') {
    rows.push({ group: '扩展', label: '重新加载', alias: 'retry', icon: RefreshCw,
      description: '读取技能和 MCP 工具失败', run: () => setRetry(value => value + 1) })
  } else if (token?.kind && !rows.length) {
    const skill = token.kind === 'skill'
    status = !skill && catalog?.mcp_error ? '无法读取 MCP 配置'
      : query && entries.length ? '没有匹配的扩展'
      : skill ? '暂无可用技能' : '暂无可用工具。添加或修改 MCP 服务后，请重启本地服务。'
    if (openExtensions) rows.push({ group: skill ? '技能' : 'MCP 工具', label: '扩展管理', alias: 'extensions', icon: Puzzle,
      description: skill ? '安装或启用技能' : '添加或检查 MCP 服务', run: () => { replace(); openExtensions(token.kind) } })
  }
  const open = !!token && !disabled && !!(rows.length || status)
  const active = Math.min(index, rows.length - 1)

  function keyDown(event: KeyboardEvent<HTMLTextAreaElement>): boolean {
    if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return false
    if (!open) {
      if (items.length && event.key === 'Backspace' && !event.repeat && !event.currentTarget.selectionEnd) {
        event.preventDefault()
        remove(items.length - 1)
        return true
      }
      return false
    }
    if (event.key === 'Escape' || (event.key === 'Tab' && event.shiftKey)) {
      close()
    } else if (event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) {
      return false
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      if (rows.length) setIndex((active + (event.key === 'ArrowDown' ? 1 : -1) + rows.length) % rows.length)
    } else if (event.key === 'Tab' || event.key === 'Enter') {
      if (!event.repeat) rows[active]?.run()
    } else return false
    event.preventDefault()
    return true
  }

  return {
    close, inspect, keyDown, remove,
    controls: {
      'aria-autocomplete': 'list' as const,
      'aria-haspopup': 'listbox' as const,
      'aria-controls': open ? id : undefined,
      'aria-activedescendant': open && active >= 0 ? id + '-' + active : undefined,
    },
    menu: open && <SlashPanel input={input} id={id} rows={rows} active={active} highlight={setIndex} status={status} />,
  }
}

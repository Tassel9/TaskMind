import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Brain, Check, ChevronDown, Monitor, Plus, Settings2 } from 'lucide-react'
import { useRef, useState } from 'react'
import { rpcClient } from '../rpc'
import { RpcMethods } from '../rpc/methods'
import {
  activateLocalModel, availableModels, modelKey, readModel, rememberModel, sameModel, type ModelChoices, type ModelOption,
} from '../api/chatModel'
import { useEventsStore } from '../stores/events'
import { ChoicePopover } from './ChoicePopover'

const depth: Record<string, string> = {
  off: '关闭', minimal: '极低', low: '低', medium: '中', high: '高', xhigh: '极高', max: '最高', on: '开启',
}
const providers: Record<string, string> = {
  deepseek: 'DeepSeek', openai: 'OpenAI', anthropic: 'Anthropic', qwen: '通义千问',
  'local-qwen4': '本机 Qwen4 · Basalt',
  'local-deepseek': '本机 DeepSeek V4.1 Flash 1214 · Basalt',
}
const providerName = (provider: string) => providers[provider] ?? provider

function localLabel(provider: string) {
  if (provider === 'local-deepseek') return 'DeepSeek 1214'
  if (provider === 'local-qwen4') return '本机 Qwen4'
}
const isLocal = (item: { provider: string }) => !!localLabel(item.provider)

export function useChatModel(id: string | null, root: string) {
  const [menu, setMenu] = useState<'model' | 'depth' | 'custom'>()
  const connected = useEventsStore(s => s.connected)
  const key = modelKey(id, root)
  const [selection, setSelection] = useState(() => window.taskmind ? readModel(key) : undefined)
  const [activating, setActivating] = useState<string>()
  const [custom, setCustom] = useState<ModelOption>()
  const choices = useQuery({
    queryKey: ['chat-models'], queryFn: () => availableModels(),
    enabled: !!window.taskmind && connected, retry: false,
  })
  const data = choices.data
  const options = data?.options ?? []
  const current = selection ?? data?.default
  const option = current && options.find(item => sameModel(item, current))
  const needsCustom = !!data && !!selection && !isLocal(selection) && !option
    && (!custom || !sameModel(custom, selection))
  const extra = useQuery({
    queryKey: ['chat-custom-model', current?.provider, current?.model],
    enabled: connected && needsCustom,
    queryFn: () => availableModels(selection),
    retry: false,
  })
  const missingLocal = !!selection && isLocal(selection) && (!option || option.local_state === 'stopped')
  const selected = missingLocal ? undefined
    : option ?? (selection && custom && sameModel(custom, selection) ? custom : extra.data?.custom)

  function choose(model: ModelOption, effort?: string) {
    const next = !effort && data && sameModel(model, data.default) ? undefined : {
      provider: model.provider, model: model.model, ...(effort ? { reasoning_effort: effort } : {}),
    }
    if (!options.some(item => sameModel(item, model))) setCustom(model)
    rememberModel(key, next)
    setSelection(next)
  }
  const all = custom ?? (needsCustom ? extra.data?.custom : undefined)
  return {
    current, selection, selected, choose, choices: data, menu, setMenu, activating, setActivating,
    options: all && !options.some(row => sameModel(row, all)) ? [...options, all] : options,
    // A disabled query can retain an error from before a local switch.
    error: missingLocal || (!selected && (choices.isError || (needsCustom && extra.isError))),
  }
}

export function ChatModelPicker({ state, disabled, running, openSettings }: {
  state: ReturnType<typeof useChatModel>
  disabled: boolean
  running: boolean
  openSettings: () => void
}) {
  const { current, selected, choose, options, choices, error, menu, setMenu, activating, setActivating } = state
  const modelButton = useRef<HTMLButtonElement>(null)
  const depthButton = useRef<HTMLButtonElement>(null)
  const [provider, setProvider] = useState('')
  const [name, setName] = useState('')
  const [problem, setProblem] = useState('')
  const [checking, setChecking] = useState(false)
  const client = useQueryClient()
  if (!current || !choices) return null
  const local = options.filter(isLocal).sort((a, b) => a.provider.localeCompare(b.provider))
  const cloud = options.filter(option => !isLocal(option))
  const discover = async () => {
    setProblem('')
    setChecking(true)
    try {
      const result = await rpcClient.call<ModelChoices>(RpcMethods.modelSettingsOptions, { discover_local: true })
      client.setQueryData(['chat-models'], result)
      if (!result.options.some(isLocal)) setProblem('未在本机 8080 端口发现可用的 Basalt 模型。')
    } catch { setProblem('暂时无法检测本机模型。') }
    finally { setChecking(false) }
  }
  const openModels = () => {
    if (menu === 'model' || menu === 'custom') return setMenu(undefined)
    setMenu('model')
    if (!running && !checking && local.some(item => item.local_state)) void discover()
  }
  const close = () => setMenu(undefined)
  const levels = selected?.efforts ?? []
  const effort = current.reasoning_effort
  const label = effort ? depth[effort] ?? effort : '默认'
  const setModel = (item: ModelOption) => {
    choose(item, effort && item.efforts.includes(effort) ? effort : undefined)
    close()
  }
  const pick = async (item: ModelOption) => {
    if (activating || checking) return
    if (item.local_state !== 'stopped') return setModel(item)
    if (running) return
    setProblem('')
    setActivating(item.provider)
    try {
      const result = await activateLocalModel(item.provider)
      client.setQueryData(['chat-models'], result)
      const ready = result.options.find(row => sameModel(row, item) && row.local_state === 'loaded')
      if (!ready) throw new Error('目标模型尚未就绪，请重新检测。')
      setModel(ready)
    } catch (e) {
      // The old engine may already have shut down. Keep the user's choice and draft.
      await client.refetchQueries({ queryKey: ['chat-models'] })
      setProblem(e instanceof Error ? e.message : '本地模型加载失败，请重试。')
      setMenu('model')
    } finally { setActivating(undefined) }
  }
  const add = async () => {
    if (checking || !name.trim()) return
    setProblem('')
    setChecking(true)
    try {
      const result = await availableModels({ provider, model: name.trim() })
      if (!result.custom) throw new Error('模型名称无效。')
      setModel(result.custom)
    } catch (e) { setProblem(e instanceof Error ? e.message : '请检查模型名称。') }
    finally { setChecking(false) }
  }
  return <>
    <button type="button" className="tm-choice-trigger tm-choice-model" ref={modelButton}
      aria-label={'切换模型，当前为' + current.model} aria-haspopup="dialog" aria-expanded={menu === 'model' || menu === 'custom'}
      title={providerName(current.provider) + ' · ' + current.model + (running ? '（下轮生效）' : '')}
      disabled={disabled || !!activating} onClick={openModels}>
      {isLocal(current) && !activating && <i className="tm-model-dot" data-state={selected ? 'loaded' : 'stopped'} />}
      <span>{activating ? '加载 ' + localLabel(activating) + '…' : localLabel(current.provider) ?? current.model}</span><ChevronDown size={13} />
    </button>
    {!activating && selected && levels.length > 0 && <button type="button" className="tm-choice-trigger" ref={depthButton}
      aria-label={'思考深度，当前为' + label} aria-expanded={menu === 'depth'} aria-haspopup="dialog"
      title={'思考深度' + (running ? '（下轮生效）' : '')}
      disabled={disabled} onClick={() => setMenu(menu === 'depth' ? undefined : 'depth')}>
      <Brain size={15} /><span>{effort ? label : '思考深度'}</span><ChevronDown size={13} />
    </button>}
    {menu === 'model' && <ChoicePopover anchor={modelButton} label="切换模型" close={close}>
      <div className="tm-choices-title">{running ? '模型 · 下轮生效' : '对话模型'}</div>
      {activating && <div className="tm-choices-title" role="status">
        {local.some(item => item.local_state === 'loaded') ? '正在切换至' : '正在加载'} {localLabel(activating)}…
      </div>}
      {!activating && error && <div className="tm-choices-title">
        {local.some(item => sameModel(item, current) && item.local_state === 'stopped')
          ? '上次选择的本机模型未加载，点击可重新加载。' : '当前模型不可用，请重新选择。'}
      </div>}
      {[...local, ...cloud].map(item => <button type="button" key={item.provider + '/' + item.model}
        disabled={!!activating || checking || (running && item.local_state === 'stopped')}
        aria-pressed={sameModel(item, current) && item.local_state !== 'stopped'}
        onClick={() => void pick(item)} title={item.model}>
        {isLocal(item) && <i aria-hidden="true" className="tm-model-dot"
          data-state={activating ? activating === item.provider ? 'loading' : 'stopped' : item.local_state ?? 'loaded'} />}
        <span>{item.provider === 'local-deepseek' ? 'DeepSeek V4.1 Flash 1214' : item.model}
          <small>{item.provider === 'local-deepseek' ? '本机 · Basalt' : providerName(item.provider)}
            {sameModel(item, choices.default) && ' · 默认'}
            {activating === item.provider ? ' · 加载中…' : item.local_state === 'stopped'
              ? running ? ' · 任务结束后可加载' : ' · 未加载，点击加载'
              : item.local_state === 'loaded' && (activating ? ' · 切换中' : ' · 已加载')}
          </small></span>
        {sameModel(item, current) && item.local_state !== 'stopped' && <Check size={15} />}
      </button>)}
      <hr />
      <button type="button" disabled={checking || running || !!activating} onClick={() => void discover()}>
        <Monitor size={15} />{checking ? '正在检测…' : '检测本机 Basalt 模型'}
      </button>
      {problem && <div className="tm-choices-title" role="alert">{problem}</div>}
      {!!cloud.length && <button type="button" disabled={!!activating} onClick={() => {
        setProvider(selected && !isLocal(selected) ? selected.provider : cloud[0].provider)
        setName(''); setProblem(''); setMenu('custom')
      }}><Plus size={15} />自定义模型</button>}
      <button type="button" onClick={() => { close(); openSettings() }}><Settings2 size={15} />模型设置</button>
    </ChoicePopover>}
    {menu === 'custom' && <ChoicePopover anchor={modelButton} label="自定义模型" close={close} wide>
      <form onSubmit={e => { e.preventDefault(); void add() }}>
        <strong>自定义模型</strong>
        <select aria-label="模型提供商" value={provider} onChange={e => setProvider(e.target.value)}>
          {[...new Set(cloud.map(row => row.provider))].map(p => <option key={p} value={p}>{providerName(p)}</option>)}
        </select>
        <input aria-label="模型名称" value={name} placeholder="输入服务商提供的模型 ID" maxLength={256}
          onChange={e => setName(e.target.value)} />
        {problem && <div role="alert">{problem}</div>}
        <button className="btn" type="submit" disabled={checking || !name.trim()}>使用此模型</button>
      </form>
    </ChoicePopover>}
    {menu === 'depth' && selected && <ChoicePopover anchor={depthButton} label="思考深度" close={close}>
      <div className="tm-choices-title">{running ? '思考深度 · 下轮生效' : '思考深度'}</div>
      {[undefined, ...levels].map(level => <button type="button" key={level ?? 'default'} aria-pressed={level === effort}
        onClick={() => { choose(selected, level); close() }}>
        <span>{level ? depth[level] ?? level : '默认'}</span>{effort === level && <Check size={15} />}
      </button>)}
    </ChoicePopover>}
  </>
}

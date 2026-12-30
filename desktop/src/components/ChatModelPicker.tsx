import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Brain, Check, ChevronDown, Monitor, Plus, Settings2 } from 'lucide-react'
import { useRef, useState } from 'react'
import { rpcClient } from '../rpc'
import { RpcMethods } from '../rpc/methods'
import {
  availableModels, modelKey, readModel, rememberModel, sameModel, type ModelChoices, type ModelOption,
} from '../api/chatModel'
import { useEventsStore } from '../stores/events'
import { ChoicePopover } from './ChoicePopover'

const depth: Record<string, string> = {
  off: '关闭', minimal: '极低', low: '低', medium: '中', high: '高', xhigh: '极高', max: '最高', on: '开启',
}
const providers: Record<string, string> = {
  deepseek: 'DeepSeek', openai: 'OpenAI', anthropic: 'Anthropic', qwen: '通义千问',
  'local-qwen4': '本机 Qwen4 · Basalt',
}
const providerName = (provider: string) => providers[provider] ?? provider

export function useChatModel(id: string | null, root: string) {
  const [menu, setMenu] = useState<'model' | 'depth' | 'custom'>()
  const connected = useEventsStore(s => s.connected)
  const key = modelKey(id, root)
  const [selection, setSelection] = useState(() => window.taskmind ? readModel(key) : undefined)
  const [custom, setCustom] = useState<ModelOption>()
  const choices = useQuery({
    queryKey: ['chat-models'], queryFn: () => availableModels(),
    enabled: !!window.taskmind && connected, retry: false,
  })
  const data = choices.data
  const options = data?.options ?? []
  const current = selection ?? data?.default
  const option = current && options.find(item => sameModel(item, current))
  const extra = useQuery({
    queryKey: ['chat-custom-model', current?.provider, current?.model],
    enabled: connected && !!data && !!selection && !option && (!custom || !sameModel(custom, selection)),
    queryFn: () => availableModels(selection),
    retry: false,
  })
  const selected = option ?? (selection && custom && sameModel(custom, selection) ? custom : extra.data?.custom)

  function choose(model: ModelOption, effort?: string) {
    const next = !effort && data && sameModel(model, data.default) ? undefined : {
      provider: model.provider, model: model.model, ...(effort ? { reasoning_effort: effort } : {}),
    }
    if (!options.some(item => sameModel(item, model))) setCustom(model)
    rememberModel(key, next)
    setSelection(next)
  }
  const all = custom ?? extra.data?.custom
  return {
    current, selection, selected, choose, choices: data, menu, setMenu,
    options: all && !options.some(row => sameModel(row, all)) ? [...options, all] : options,
    error: extra.isError || choices.isError,
  }
}

export function ChatModelPicker({ state, disabled, running, openSettings }: {
  state: ReturnType<typeof useChatModel>
  disabled: boolean
  running: boolean
  openSettings: () => void
}) {
  const { current, selected, choose, options, choices, error, menu, setMenu } = state
  const modelButton = useRef<HTMLButtonElement>(null)
  const depthButton = useRef<HTMLButtonElement>(null)
  const [provider, setProvider] = useState('')
  const [name, setName] = useState('')
  const [problem, setProblem] = useState('')
  const [checking, setChecking] = useState(false)
  const client = useQueryClient()
  if (!current || !choices) return null
  const local = options.find(option => option.provider === 'local-qwen4')
  const cloud = options.filter(option => option.provider !== 'local-qwen4')
  const discover = async () => {
    setProblem('')
    setChecking(true)
    try {
      const result = await rpcClient.call<ModelChoices>(RpcMethods.modelSettingsOptions, { discover_local: true })
      client.setQueryData(['chat-models'], result)
      if (!result.options.some(row => row.provider === 'local-qwen4')) setProblem('未在本机 8080 端口发现 Basalt Qwen4。')
    } catch { setProblem('暂时无法检测本机模型。') }
    finally { setChecking(false) }
  }
  const close = () => setMenu(undefined)
  const levels = selected?.efforts ?? []
  const effort = current.reasoning_effort
  const label = effort ? depth[effort] ?? effort : '默认'
  const setModel = (item: ModelOption) => {
    choose(item, effort && item.efforts.includes(effort) ? effort : undefined)
    close()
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
      disabled={disabled} onClick={() => setMenu(menu === 'model' || menu === 'custom' ? undefined : 'model')}>
      {current.provider === 'local-qwen4' && <Monitor size={15} />}
      <span>{current.provider === 'local-qwen4' ? '本机 Qwen4' : current.model}</span><ChevronDown size={13} />
    </button>
    {selected && levels.length > 0 && <button type="button" className="tm-choice-trigger" ref={depthButton}
      aria-label={'思考深度，当前为' + label} aria-expanded={menu === 'depth'} aria-haspopup="dialog"
      title={'思考深度' + (running ? '（下轮生效）' : '')}
      disabled={disabled} onClick={() => setMenu(menu === 'depth' ? undefined : 'depth')}>
      <Brain size={15} /><span>{effort ? label : '思考深度'}</span><ChevronDown size={13} />
    </button>}
    {menu === 'model' && <ChoicePopover anchor={modelButton} label="切换模型" close={close}>
      <div className="tm-choices-title">{running ? '模型 · 下轮生效' : '对话模型'}</div>
      {error && <div className="tm-choices-title">当前模型不可用，请重新选择。</div>}
      {(local ? [local, ...cloud] : cloud).map(item => <button type="button" key={item.provider + '/' + item.model}
        aria-pressed={sameModel(item, current)} onClick={() => setModel(item)} title={item.model}>
        <span>{item.model}<small>{providerName(item.provider)}{sameModel(item, choices.default) && ' · 默认'}</small></span>
        {sameModel(item, current) && <Check size={15} />}
      </button>)}
      <hr />
      {!local && <button type="button" disabled={checking} onClick={() => void discover()}><Monitor size={15} />检测本机 Qwen4</button>}
      {!local && problem && <div className="tm-choices-title" role="alert">{problem}</div>}
      {!!cloud.length && <button type="button" onClick={() => {
        setProvider(selected && selected !== local ? selected.provider : cloud[0].provider)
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

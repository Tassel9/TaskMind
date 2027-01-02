import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { KeyRound } from 'lucide-react'
import { useState } from 'react'

import {
  getModelSettings,
  restartHost,
  testModelConnection,
  updateModelSettings,
  type ApiStyle,
  type ModelProvider,
  type ModelSettingsUpdate,
  type ModelSettingsView,
  type ProviderModelSettingsUpdate,
} from '../api/modelSettings'
import { ModelIdField, isOfficialEndpoint } from './ModelIdField'
import { ErrorState } from './PageStates'

const roles = [
  ['summary', '会话摘要'], ['reflection', '记忆反思'], ['maintenance', '容量维护'],
] as const

// Keep display metadata out of the strict update and connection-test payloads.
function editable(data: ModelSettingsView): ModelSettingsUpdate {
  return {
    default_provider: data.default_provider,
    providers: data.providers.map(({ provider, model, base_url, api_style }) => ({
      provider, model, base_url, api_style,
    })),
    reflection: data.reflection,
    maintenance: data.maintenance,
    summary: data.summary ?? { enabled: true, inherit_main: true, provider: null, model: null },
  }
}

function modelLabel(data: ModelSettingsView, provider: string, model: string): string {
  const name = data.providers.find(item => item.provider === provider)?.label ?? provider
  return `${name} / ${model.trim() || '待填写'}`
}

function validationError(data: ModelSettingsView, form: ModelSettingsUpdate): string | undefined {
  for (const item of form.providers) {
    const source = data.providers.find(p => p.provider === item.provider)!
    const model = item.model.trim()
    if (!model) return `请填写 ${source.label} 的模型 ID。`
    if (model.length > 256 || /[\s\p{Cc}]/u.test(model)) {
      return `${source.label} 的模型 ID 最长 256 个字符，不能包含空白或控制字符。`
    }
    if ((item.provider === 'deepseek' || item.provider === 'qwen') && !item.base_url?.trim()) {
      return `请填写 ${source.label} 的 API 端点。`
    }
    const required = item.provider === form.default_provider || roles.some(([key]) => {
      const role = form[key]
      return role.enabled && !role.inherit_main && role.provider === item.provider
    })
    if (required && !source.configured && !item.api_key?.trim()) return `请填写 ${source.label} 的 API 密钥。`
  }
  for (const [key, title] of roles) {
    if (!form[key].inherit_main && !form[key].model?.trim()) return `请填写${title}的模型 ID。`
  }
}

export default function ModelSettingsPanel(): React.JSX.Element {
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: ['model-settings'],
    queryFn: getModelSettings,
    refetchInterval: 5000,
    retry: false,
  })
  // Poll live and restart status independently from unsaved provider edits.
  const [draft, setDraft] = useState<ModelSettingsUpdate>()
  const [editing, setEditing] = useState<ModelProvider>()
  const test = useMutation({ mutationFn: testModelConnection, gcTime: 0 })
  const restart = useMutation({ mutationFn: restartHost })
  const save = useMutation({
    mutationFn: updateModelSettings,
    gcTime: 0,
    onSuccess: (data) => {
      test.reset()
      restart.reset()
      save.reset()
      void queryClient.cancelQueries({ queryKey: ['model-settings'] })
      queryClient.setQueryData(['model-settings'], data)
      setDraft(undefined)
    },
  })

  if (query.isLoading) {
    return <div className="settings-loading"><span className="spinner" />正在读取模型设置…</div>
  }
  const data = query.data
  if (!data) return <ErrorState message="无法读取模型设置" onRetry={() => void query.refetch()} />

  const form = draft ?? editable(data)
  const selected = editing ?? form.default_provider
  const current = form.providers.find(p => p.provider === selected)!
  const source = data.providers.find(p => p.provider === selected)!
  const saved = data.providers.find(p => p.provider === data.default_provider)!
  const main = form.providers.find(p => p.provider === form.default_provider)!
  const switchingMain = saved.provider !== data.active_provider || saved.model !== data.active_model
  const official = isOfficialEndpoint(source, current.base_url)
  const firstSetup = !data.providers.some(p => p.configured) && !form.providers.some(p => p.api_key?.trim())
  const invalid = validationError(data, form)
  const restartMessage = data.restart_blocked_by_workspace
    ? '其他工作区有任务进行中，请稍后重启。'
    : data.restart_blocked_by_run_ids.length > 0
      ? `等待 ${data.restart_blocked_by_run_ids.length} 次执行结束后可重启。`
      : data.restart_supported ? '已保存模型设置，当前任务可继续执行。' : '请在终端重启 TaskMind Host。'
  const error = save.error ?? test.error ?? restart.error

  const change = (changes: Partial<ModelSettingsUpdate>) => {
    save.reset()
    setDraft({ ...form, ...changes })
  }
  const setDefault = (provider: ModelProvider) => {
    test.reset()
    setEditing(undefined)
    change({ default_provider: provider })
  }
  const updateCurrent = (changes: Partial<ProviderModelSettingsUpdate>) => {
    test.reset()
    change({ providers: form.providers.map(item => item.provider === selected ? { ...item, ...changes } : item) })
  }

  return (
    <div className="settings-models">
      <fieldset disabled={save.isPending || restart.isPending}>
        <div className="model-overview">
          <label className="model-field">
            <span>默认提供商</span>
            <select value={form.default_provider} title={modelLabel(data, main.provider, main.model)}
              onChange={event => setDefault(event.target.value as ModelProvider)}>
              {form.providers.map(item => (
                <option key={item.provider} value={item.provider}>{modelLabel(data, item.provider, item.model)}</option>
              ))}
            </select>
          </label>
          <div className="model-field">
            <span>当前生效</span>
            <strong className="settings-active-model">
              {data.active_roles?.main?.enabled === false ? '尚未配置主模型' : modelLabel(data, data.active_provider, data.active_model)}
            </strong>
          </div>
        </div>
        {data.restart_required && (
          <div className="model-restart-notice" role="status">
            <div>
              <strong>{switchingMain ? '重启后生效 · ' + modelLabel(data, saved.provider, saved.model) : '重启本地服务以应用模型设置'}</strong>
              <span>{restartMessage}</span>
            </div>
            {data.restart_supported && (
              <button type="button" className="btn" disabled={!data.can_restart || !!draft || restart.isSuccess}
                onClick={() => restart.mutate()}>
                {restart.isPending || restart.isSuccess ? '正在重启…' : '重启并应用'}
              </button>
            )}
          </div>
        )}

        <section className="settings-group model-provider">
          <header className="settings-group__header">
            <h3>提供商配置</h3>
            {selected !== form.default_provider && (
              <button type="button" className="model-make-default" onClick={() => setDefault(selected)}>
                将 {source.label} 设为默认
              </button>
            )}
          </header>
          <div className="model-provider-tabs" role="group" aria-label="选择要配置的提供商">
            {form.providers.map(item => {
              const info = data.providers.find(p => p.provider === item.provider)!
              return (
                <button key={item.provider} type="button" aria-pressed={selected === item.provider}
                  title={modelLabel(data, item.provider, item.model)}
                  onClick={() => {
                    if (firstSetup && item.provider !== form.default_provider) setDefault(item.provider)
                    else {
                      test.reset()
                      setEditing(item.provider)
                    }
                  }}>
                  <span>
                    {info.label}
                    {info.configured && <KeyRound size={13} aria-label="已配置密钥" />}
                    {item.provider === form.default_provider && <small>默认</small>}
                  </span>
                  <span className="model-provider-id">{item.model.trim() || '待填写'}</span>
                </button>
              )
            })}
          </div>
          <div className="model-form">
            <div className="model-field">
              <span>{source.label} 模型</span>
              <ModelIdField key={selected} label={source.label + ' 模型'} source={source} provider={current}
                value={current.model} onChange={model => updateCurrent({ model })} />
            </div>
            <label className="model-field">
              <span>API 密钥</span>
              <input type="password" autoComplete="new-password" aria-label={source.label + ' API 密钥'}
                value={current.api_key ?? ''}
                placeholder={source.configured ? `已配置（${source.key_source === 'environment' ? '环境变量' : 'Windows 凭据管理器'}）` : '输入 API 密钥'}
                onChange={event => updateCurrent({ api_key: event.target.value })} />
            </label>
          </div>
          <details key={selected} className="model-endpoint" open={!isOfficialEndpoint(source, source.base_url)}>
            <summary>API 端点与格式</summary>
            <div className="model-form">
              <label className="model-field">
                <span>API 端点</span>
                <input value={current.base_url ?? ''} placeholder={selected === 'openai' || selected === 'anthropic' ? '使用官方默认端点' : undefined}
                  onChange={event => updateCurrent({ base_url: event.target.value || null })} />
              </label>
              <label className="model-field">
                <span>API 格式</span>
                <select value={current.api_style} disabled={selected === 'anthropic'}
                  onChange={event => updateCurrent({ api_style: event.target.value as ApiStyle })}>
                  {selected === 'anthropic' ? <option value="anthropic_messages">Anthropic Messages</option> : (
                    <>
                      <option value="responses">Responses</option>
                      <option value="chat_completions">Chat Completions</option>
                    </>
                  )}
                </select>
              </label>
            </div>
          </details>
          <div className="model-actions model-actions--secondary">
            <button type="button" className="btn" disabled={test.isPending || !current.model.trim() ||
              (!official && !!source.official_host) || !(current.api_key?.trim() || source.configured)}
              onClick={() => test.mutate(current)}>
              {test.isPending ? '正在测试…' : '测试官方连接'}
            </button>
            <span>{test.data ? `连接成功 · ${test.data.model} · ${Math.round(test.data.duration_ms)} ms`
              : !official && source.official_host ? '自定义端点请手填模型 ID。连接测试仅支持官方端点。'
              : source.configured ? '留空可保留现有密钥。' : '密钥保存在 Windows 凭据管理器中。'}</span>
          </div>
        </section>

        <details className="model-background">
          <summary>后台模型 <span>{roles.every(([key]) => form[key].inherit_main) ? '跟随主模型' : '已单独指定模型'}</span></summary>
          {roles.map(([key, title]) => (
            <RoleEditor key={key} title={title} role={key} form={form} data={data}
              onChange={value => change({ [key]: value })} />
          ))}
        </details>
        {error && <div role="alert" className="model-notice model-notice--error">{error.message}</div>}
        <div className="model-actions">
          <span role="status">{invalid ?? (draft ? '有未保存的更改，保存并重启本地服务后生效。' : '单个对话可在输入框下方切换模型。')}</span>
          {draft && <button type="button" className="btn" onClick={() => {
            setDraft(undefined)
            setEditing(undefined)
            save.reset()
            test.reset()
          }}>取消更改</button>}
          <button type="button" className="btn btn--primary" disabled={!draft || !!invalid}
            onClick={() => save.mutate(form)}>
            {save.isPending ? '正在保存…' : '保存模型设置'}
          </button>
        </div>
      </fieldset>
    </div>
  )
}

function RoleEditor({ title, role, form, data, onChange }: {
  title: string
  role: typeof roles[number][0]
  form: ModelSettingsUpdate
  data: ModelSettingsView
  onChange: (value: ModelSettingsUpdate['summary']) => void
}) {
  const value = form[role]
  const active = data.active_roles?.[role]
  const provider = form.providers.find(item => item.provider === (value.provider ?? form.default_provider))!
  const source = data.providers.find(item => item.provider === provider.provider)!
  return (
    <div className="model-role-row">
      <div className="model-role-row__identity">
        <strong className="model-role-row__name">{title}</strong>
        <small>{active?.enabled === false ? '当前 · 已关闭' : active?.provider
          ? `当前 · ${modelLabel(data, active.provider, active.model ?? '默认模型')}` : '等待本地服务响应'}</small>
      </div>
      <label className="model-role-toggle">
        <input type="checkbox" checked={value.enabled} onChange={event => onChange({ ...value, enabled: event.target.checked })} />
        启用
      </label>
      <label className="model-role-inherit">
        <input type="checkbox" checked={value.inherit_main}
          onChange={event => onChange(event.target.checked
            ? { ...value, inherit_main: true, provider: null, model: null }
            : { ...value, inherit_main: false, provider: provider.provider, model: provider.model })} />
        跟随主模型
      </label>
      {!value.inherit_main && (
        <div className="model-role-custom">
          <select aria-label={title + '的提供商'} value={provider.provider} onChange={event => {
            const next = form.providers.find(item => item.provider === event.target.value)!
            onChange({ ...value, provider: next.provider, model: next.model })
          }}>
            {data.providers.map(item => <option key={item.provider} value={item.provider}>{item.label}</option>)}
          </select>
          <ModelIdField key={provider.provider} label={title + '的模型'} source={source} provider={provider}
            value={value.model ?? ''} onChange={model => onChange({ ...value, model })} />
        </div>
      )}
    </div>
  )
}

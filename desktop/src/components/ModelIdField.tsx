import { useState } from 'react'
import type { ProviderModelSettings, ProviderModelSettingsUpdate } from '../api/modelSettings'

export function isOfficialEndpoint(source: ProviderModelSettings, url: string | null): boolean {
  if (!url?.trim()) return source.provider === 'openai' || source.provider === 'anthropic'
  try {
    const endpoint = new URL(url)
    return endpoint.protocol === 'https:' && endpoint.hostname === source.official_host
  } catch {
    return false
  }
}

export function ModelIdField({ label, source, provider, value, onChange }: {
  label: string
  source: ProviderModelSettings
  provider: ProviderModelSettingsUpdate
  value: string
  onChange: (model: string) => void
}) {
  const presets = isOfficialEndpoint(source, provider.base_url) ? source.preset_models ?? [] : []
  // A typed deployment ID can start with a complete preset. Keep the input
  // mounted while the user types the suffix.
  const [typed, setTyped] = useState<string>()
  const custom = typed === value || !presets.includes(value)
  return (
    <div className="model-id-field">
      {presets.length > 0 && (
        <select aria-label={label} value={custom ? '' : value} onChange={event => {
          const id = event.target.value
          setTyped(undefined)
          onChange(id)
        }}>
          {presets.map(id => <option key={id} value={id}>{id}</option>)}
          <option value="">自定义模型 ID…</option>
        </select>
      )}
      {custom && (
        <input
          aria-label={presets.length ? label + '的自定义 ID' : label}
          placeholder="输入模型 ID"
          value={value}
          onChange={event => {
            setTyped(event.target.value)
            onChange(event.target.value)
          }}
        />
      )}
    </div>
  )
}

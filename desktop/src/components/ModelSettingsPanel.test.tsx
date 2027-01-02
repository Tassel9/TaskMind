// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { ModelSettingsView } from '../api/modelSettings'
import ModelSettingsPanel from './ModelSettingsPanel'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

const role = { enabled: true, inherit_main: true, provider: null, model: null }
const active = { enabled: true, provider: 'openai', model: 'gpt-5.4-mini' }
const deepseek = {
  provider: 'deepseek' as const, model: 'deepseek-flash', api_style: 'chat_completions' as const,
  base_url: 'https://api.deepseek.com',
}
function settings(): ModelSettingsView {
  return {
    default_provider: 'openai', active_provider: active.provider, active_model: active.model,
    providers: [
      { provider: 'openai', label: 'OpenAI', model: active.model, base_url: null, api_style: 'responses',
        configured: true, key_source: 'environment', official_host: 'api.openai.com', preset_models: [active.model] },
      { ...deepseek, label: 'DeepSeek', configured: false, key_source: 'none', official_host: 'api.deepseek.com',
        preset_models: ['deepseek-flash', 'deepseek-v4-pro'] },
    ],
    summary: role, reflection: role, maintenance: role,
    active_roles: { main: active, summary: active, reflection: active, maintenance: active },
    restart_required: false, restart_supported: true, restart_blocked_by_run_ids: [], can_restart: true,
  }
}

function openPanel(data = settings()) {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } })
  client.setQueryData(['model-settings'], data)
  render(<QueryClientProvider client={client}><ModelSettingsPanel /></QueryClientProvider>)
  return client
}

afterEach(() => {
  cleanup()
  call.mockReset()
})

const field = (name: string) => screen.getByLabelText(name) as HTMLInputElement | HTMLSelectElement
const change = (name: string, value: string) => fireEvent.change(field(name), { target: { value } })
const button = (name: string | RegExp) => screen.getByRole('button', { name }) as HTMLButtonElement

it('首次点击 DeepSeek 即可选预设，测试和保存只发送可编辑字段，已保存与生效分开显示', async () => {
  const data = settings()
  data.providers[0].configured = false
  data.active_roles.main = { enabled: false, provider: '未配置', model: '请选择模型' }
  openPanel(data)
  fireEvent.click(button(/DeepSeek.*deepseek-flash/))
  expect(field('默认提供商').value).toBe('deepseek')
  expect(field('DeepSeek 模型').value).toBe('deepseek-flash')
  change('DeepSeek 模型', 'deepseek-v4-pro')
  expect(button('保存模型设置').disabled).toBe(true)
  change('DeepSeek API 密钥', 'demo')
  const expected = { ...deepseek, model: 'deepseek-v4-pro', api_key: 'demo' }
  call.mockResolvedValueOnce({ model: expected.model, success: true, duration_ms: 15 })
  fireEvent.click(button('测试官方连接'))
  await screen.findByText('连接成功 · deepseek-v4-pro · 15 ms')
  expect(call).toHaveBeenCalledWith('model_settings.test', expected)
  const saved = { ...data, default_provider: 'deepseek', restart_required: true, providers: [
    data.providers[0], { ...data.providers[1], configured: true, model: expected.model },
  ] }
  call.mockResolvedValueOnce(saved)
  fireEvent.click(button('保存模型设置'))
  await screen.findByText('重启后生效 · DeepSeek / deepseek-v4-pro')
  expect(screen.getByText('尚未配置主模型')).toBeTruthy()
  expect(field('DeepSeek API 密钥').value).toBe('')
  expect(call).toHaveBeenCalledWith('model_settings.update', expect.objectContaining({
    default_provider: 'deepseek', providers: [expect.anything(), expected],
  }))
})

it('切换默认提供商联动编辑区，轮询刷新生效状态时保留各提供商的草稿', async () => {
  const client = openPanel()
  change('默认提供商', 'deepseek')
  expect(screen.queryByLabelText('OpenAI 模型')).toBeNull()
  change('DeepSeek 模型', 'deepseek-v4-pro')
  change('DeepSeek API 密钥', 'demo')
  fireEvent.click(button(/OpenAI.*gpt/))
  expect(field('默认提供商').value).toBe('deepseek')
  expect(field('OpenAI API 密钥').value).toBe('')
  act(() => { client.setQueryData(['model-settings'], { ...settings(), active_model: 'updated' }) })
  await screen.findByText('OpenAI / updated')
  expect(field('OpenAI 模型').value).toBe(active.model)
  fireEvent.click(button(/DeepSeek.*deepseek-v4-pro/))
  expect(field('DeepSeek API 密钥').value).toBe('demo')
  expect(field('DeepSeek 模型').value).toBe('deepseek-v4-pro')
  fireEvent.click(button('取消更改'))
  expect(field('默认提供商').value).toBe('openai')
  expect(button(/DeepSeek.*deepseek-flash/)).toBeTruthy()
})

it('私有端点保留部署名，官方端点支持预设和任意自定义 ID', async () => {
  const data = settings()
  const item = data.providers[1]
  item.base_url = 'https://proxy.example/v1'
  item.model = 'private/deployment'
  item.configured = true
  openPanel(data)
  fireEvent.click(button(/DeepSeek.*private/))
  expect(screen.queryByRole('option', { name: 'deepseek-v4-pro' })).toBeNull()
  expect(field('DeepSeek 模型').value).toBe(item.model)
  expect(button('测试官方连接').disabled).toBe(true)
  change('API 端点', 'https://api.deepseek.com/v1/')
  expect(field('DeepSeek 模型的自定义 ID').value).toBe(item.model)
  change('DeepSeek 模型', 'deepseek-v4-pro')
  change('DeepSeek 模型', '')
  expect(button('保存模型设置').disabled).toBe(true)
  change('DeepSeek 模型的自定义 ID', 'DeepSeek V4 Pro')
  expect(button('保存模型设置').disabled).toBe(true)
  change('DeepSeek 模型的自定义 ID', 'deepseek-flash')
  change('DeepSeek 模型的自定义 ID', 'deepseek-flash-custom')
  fireEvent.click(button('将 DeepSeek 设为默认'))
  call.mockRejectedValueOnce(new Error('保存失败'))
  fireEvent.click(button('保存模型设置'))
  await screen.findByText('保存失败')
  expect(field('DeepSeek 模型的自定义 ID').value).toBe('deepseek-flash-custom')
  expect(call).toHaveBeenCalledWith('model_settings.update', expect.objectContaining({
    default_provider: 'deepseek', providers: [expect.anything(), {
      ...deepseek, base_url: 'https://api.deepseek.com/v1/', model: 'deepseek-flash-custom',
    }],
  }))
})

it('独立后台角色从所选主模型开始，可单独选择同一提供商的另一模型', async () => {
  openPanel()
  change('默认提供商', 'deepseek')
  change('DeepSeek API 密钥', 'demo')
  change('DeepSeek 模型', 'deepseek-v4-pro')
  fireEvent.click(screen.getByText('后台模型'))
  fireEvent.click(screen.getAllByLabelText('跟随主模型')[0])
  expect(field('会话摘要的提供商').value).toBe('deepseek')
  expect(field('会话摘要的模型').value).toBe('deepseek-v4-pro')
  change('会话摘要的模型', 'deepseek-flash')
  expect(field('DeepSeek 模型').value).toBe('deepseek-v4-pro')
  call.mockResolvedValueOnce(settings())
  fireEvent.click(button('保存模型设置'))
  await waitFor(() => expect(call).toHaveBeenCalledWith('model_settings.update', expect.objectContaining({
    summary: { ...role, inherit_main: false, provider: 'deepseek', model: 'deepseek-flash' },
  })))
})

it('其他工作区仍在执行时显示等待原因，空闲后可重启', async () => {
  const saved = { ...settings(), restart_required: true }
  const client = openPanel({ ...saved, restart_blocked_by_workspace: true, can_restart: false })
  expect(screen.getByText('其他工作区有任务进行中，请稍后重启。')).toBeTruthy()
  expect(button('重启并应用').disabled).toBe(true)
  act(() => { client.setQueryData(['model-settings'], saved) })
  await waitFor(() => expect(button('重启并应用').disabled).toBe(false))
  expect(screen.queryByText('其他工作区有任务进行中，请稍后重启。')).toBeNull()
})

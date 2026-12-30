// @vitest-environment happy-dom
/** 从实际设置页面点击到 RPC 边界，拦截网络和命令执行。 */

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { AddMCPServerInput, MCPPreflight, ManagedMCPServer } from '../api/extensions'
import ExtensionsSettings from './ExtensionsSettings'

const call = vi.hoisted(() => vi.fn())
vi.mock('../rpc', () => ({ rpcClient: { call } }))

afterEach(() => {
  cleanup()
  call.mockReset()
})

const file = 'C:\\Tools\\ping-mcp.exe'
const report: MCPPreflight = {
  supported: true, backend: 'windows_appcontainer', workspace: 'work',
  filesystem: 'none', network: 'denied', input_files: [],
  supported_filesystems: ['none', 'read_only', 'workspace_write'],
  supported_networks: ['denied'], reasons: [], suggestions: [],
}
const saved: ManagedMCPServer = {
  name: 'ping', command: file, argument_count: 1, cwd: null, enabled: true,
  permission: 'human_approval', env_names: [], host: null, offline_revision: null,
  sandbox: {
    filesystem: 'none', network: 'denied', input_files: [],
    allowed_domains: [], readable_roots: [], writable_roots: [],
  },
  preflight: report, sandboxed: null, sandbox_backend: null,
  state: 'restart_required', handshake_ok: null, last_call_ok: null,
  tool_names: [], error: null,
}

function button(name: string | RegExp): HTMLButtonElement {
  return screen.getByRole('button', { name }) as HTMLButtonElement
}

function change(name: string | RegExp, value: string): void {
  fireEvent.change(screen.getByLabelText(name), { target: { value } })
}

async function openSettings(servers: ManagedMCPServer[] = []): Promise<void> {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  call.mockImplementation(async (method: string, params: AddMCPServerInput) => {
    switch (method) {
      case 'extension.list':
        return { skills: [], skill_diagnostics: [], mcp: { config_path: 'mcp.json', servers } }
      case 'mcp.preflight':
        return { ...report, ...params.sandbox }
      case 'mcp.add':
        return { server: saved, restart_required: true }
      case 'mcp.confirm_host':
      case 'mcp.set_offline':
        return { restart_required: true }
      default:
        throw new Error(method)
    }
  })
  render(<QueryClientProvider client={client}><ExtensionsSettings /></QueryClientProvider>)
  fireEvent.click(button(/MCP 服务/))
  await screen.findByText('配置文件')
}

function newServer(): void {
  fireEvent.click(button('手动添加 MCP'))
  change('服务名称', 'ping')
  change('启动命令', file)
  change('参数（每行一个）', '--stdio')
}

describe('MCP 配置与确认', () => {
  it('点名文件后重做预检，保存的结构与界面预览、预检一致', async () => {
    await openSettings()
    newServer()
    expect(button('保存 MCP 配置').disabled).toBe(true)
    fireEvent.click(button('静态预检'))
    await screen.findByText('静态预检通过')
    expect(call).toHaveBeenCalledWith('mcp.preflight', expect.objectContaining({
      sandbox: { filesystem: 'none', network: 'denied', input_files: [] },
    }))
    change(/输入文件/, ' docs/a.txt \n\ndata/b.csv')
    expect(button('保存 MCP 配置').disabled).toBe(true)
    expect(screen.queryByText('静态预检通过')).toBeNull()
    const preview = JSON.parse(document.querySelector('pre')!.textContent!).servers[0]
    expect(preview.sandbox).toEqual({
      filesystem: 'read_only', network: 'denied', input_files: ['docs/a.txt', 'data/b.csv'],
    })
    fireEvent.click(button('静态预检'))
    await screen.findByText('静态预检通过')
    expect(call).toHaveBeenLastCalledWith('mcp.preflight', preview)
    fireEvent.click(button('保存 MCP 配置'))
    await waitFor(() => expect(call).toHaveBeenCalledWith('mcp.add', preview))
  })

  it('拒绝结果可见，不自动改用本机权限，清空文件恢复无输入默认值', async () => {
    await openSettings()
    newServer()
    change(/输入文件/, 'docs/a.txt')
    change(/文件权限/, 'workspace_write')
    expect(screen.getByText(/不自动回写/)).toBeTruthy()
    change(/输入文件/, '')
    change('网络权限', 'unrestricted')
    call.mockResolvedValueOnce({
      ...report, supported: false, network: 'unrestricted',
      reasons: ['不支持此网络权限'], suggestions: ['请禁止联网'],
    })
    fireEvent.click(button('静态预检'))
    await screen.findByText('不支持此网络权限')
    expect(screen.getByText('请禁止联网')).toBeTruthy()
    expect(button('保存 MCP 配置').disabled).toBe(true)
    expect((screen.getByLabelText('文件权限') as HTMLSelectElement).value).toBe('none')
    change('文件权限', 'host')
    expect(screen.getByText('危险 · 在本机用户权限下执行')).toBeTruthy()
    expect((screen.getByLabelText('网络权限') as HTMLSelectElement).disabled).toBe(true)
    expect(call).not.toHaveBeenCalledWith('mcp.confirm_host', expect.anything())
    change('文件权限', 'none')
    expect((screen.getByLabelText('网络权限') as HTMLSelectElement).value).toBe('denied')
  })

  it('宿主启动须核对已保存的身份并二次确认，取消不授权', async () => {
    await openSettings([{
      ...saved,
      sandbox: { ...saved.sandbox, filesystem: 'host', network: 'unrestricted' },
      preflight: { ...report, filesystem: 'host', network: 'unrestricted', backend: 'host' },
      host: {
        program: file, program_sha256: 'program-version', signature: 'reviewed',
        confirmed: false, working_directory: 'work', workspace: 'root',
      },
    }])
    fireEvent.click(button('核对本机启动'))
    const text = screen.getByRole('dialog').textContent
    expect(text).toContain('工具审批前启动')
    expect(text).toContain('program-version')
    fireEvent.click(button('取消'))
    expect(call).toHaveBeenCalledTimes(1)
    fireEvent.click(button('核对本机启动'))
    fireEvent.click(button('确认以本机权限启动'))
    await waitFor(() => expect(call).toHaveBeenCalledWith('mcp.confirm_host', {
      name: 'ping', signature: 'reviewed', confirmed: true,
    }))
  })

  it('旧服务按原值显示，用户确认后才提交禁网变更', async () => {
    await openSettings([{
      ...saved, offline_revision: 'v1', handshake_ok: true, last_call_ok: false,
      sandbox: { ...saved.sandbox, network: 'unrestricted', allowed_domains: ['example.org'] },
      preflight: { ...report, supported: false, network: 'unrestricted' },
    }])
    expect(screen.getByText(/握手 成功 · 最近调用 失败/)).toBeTruthy()
    fireEvent.click(button('改为禁止联网'))
    expect(screen.getByRole('dialog').textContent).toContain('example.org')
    expect(call).toHaveBeenCalledTimes(1)
    fireEvent.click(button('确认禁止联网'))
    await waitFor(() => expect(call).toHaveBeenCalledWith('mcp.set_offline', {
      name: 'ping', revision: 'v1', confirmed: true,
    }))
  })

  it('逐个显示最终权限、来源和默认值差异，改权限后原确认失效', async () => {
    await openSettings()
    fireEvent.click(button('统一导入'))
    const input = JSON.stringify({ mcpServers: {
      explicit: { command: file, permission: 'allowed', args: ['private-arg'], env: { TOKEN: 'private-env' } },
      same: { command: file, permission: 'forbidden' },
      inherited: { command: file },
    } })
    change('扩展来源或配置', input)
    change('MCP 默认权限', 'forbidden')
    const common = { kind: 'mcp', source: '外部 MCP 配置', preflight: report, default_permission: 'forbidden' }
    call.mockResolvedValueOnce({ plan: {
      fingerprint: 'reviewed', actions: [], warnings: [], requires_restart: true,
      items: [
        { ...common, name: 'explicit', permission: 'allowed', permission_source: 'json', permission_differs_from_default: true },
        { ...common, name: 'same', permission: 'forbidden', permission_source: 'json', permission_differs_from_default: false },
        { ...common, name: 'inherited', permission: 'forbidden', permission_source: 'default', permission_differs_from_default: false },
      ],
    } })
    fireEvent.click(button('生成导入预览'))
    await screen.findByText('确认写入配置')
    const row = (name: string) => screen.getByText(name).closest('article')!.textContent!
    expect(row('explicit')).toContain('工具权限 · 自动允许')
    expect(row('explicit')).toContain('JSON 指定')
    expect(row('explicit')).toContain('覆盖默认权限「禁止调用」')
    expect(row('same')).toContain('工具权限 · 禁止调用')
    expect(row('same')).toContain('JSON 指定')
    expect(row('same')).toContain('与默认权限一致')
    expect(row('same')).not.toContain('覆盖')
    expect(row('inherited')).toContain('工具权限 · 禁止调用')
    expect(row('inherited')).toContain('使用默认权限')
    expect(screen.getAllByText('静态预检通过')).toHaveLength(3)
    expect(document.querySelector('.extension-import__preview')!.textContent).not.toContain('private-')
    change('MCP 默认权限', 'human_approval')
    expect(screen.queryByText('确认写入配置')).toBeNull()
    expect(screen.queryByText('explicit')).toBeNull()
    expect(call).not.toHaveBeenCalledWith('extension.import.apply', expect.anything())
  })

  it('混合导入故障后保留已核对的预览，用户可用原指纹重试', async () => {
    await openSettings()
    fireEvent.click(button('统一导入'))
    const input = JSON.stringify({ mcpServers: {
      skills: { command: 'npx', args: ['skills', 'add', 'owner/repo'] },
      ping: { command: file, permission: 'forbidden' },
    } })
    change('扩展来源或配置', input)
    call.mockResolvedValueOnce({ plan: {
      fingerprint: 'mixed', actions: [], warnings: [], requires_download: true, requires_restart: true,
      items: [
        { kind: 'skill', name: 'repo', source: 'owner/repo' },
        {
          kind: 'mcp', name: 'ping', permission: 'forbidden', preflight: report,
          permission_source: 'json', default_permission: 'human_approval', permission_differs_from_default: true,
        },
      ],
    } })
    fireEvent.click(button('生成导入预览'))
    await screen.findByText('确认下载并安装')
    call.mockRejectedValueOnce(new Error('MCP 写入失败'))
    fireEvent.click(button('确认下载并安装'))
    await screen.findByText('MCP 写入失败')
    expect(screen.getByText('ping').closest('article')!.textContent).toContain('覆盖默认权限「需要审批」')
    call.mockResolvedValueOnce({ skills: [{ name: 'demo' }], mcp_servers: ['ping'], restart_required: true })
    fireEvent.click(button('确认下载并安装'))
    await waitFor(() => expect(screen.queryByText('确认下载并安装')).toBeNull())
    const request = {
      input, skill_scope: 'project', mcp_permission: 'human_approval', fingerprint: 'mixed', confirmed: true,
    }
    expect(call.mock.calls.filter(([method]) => method === 'extension.import.apply')).toEqual([
      ['extension.import.apply', request], ['extension.import.apply', request],
    ])
  })

  it('统一导入展示不兼容项并停在预览，不能直接写入', async () => {
    await openSettings()
    fireEvent.click(button('统一导入'))
    change('扩展来源或配置', '{"mcpServers":{"old":{"command":"uvx"}}}')
    call.mockResolvedValueOnce({ plan: {
      items: [{ kind: 'mcp', name: 'old', preflight: {
        ...report, supported: false, reasons: ['不支持此启动器'],
      } }],
      actions: [], warnings: [], requires_restart: true,
    } })
    fireEvent.click(button('生成导入预览'))
    await screen.findByText('不支持此启动器')
    expect(screen.queryByText('确认写入配置')).toBeNull()
    expect(button('重新预检')).toBeTruthy()
  })
})

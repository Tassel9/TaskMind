/** 扩展能力设置：安装技能，并用结构化表单生成 MCP JSON。 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useMemo, useState } from 'react'

import {
  addMCPServer,
  applyExtensionImport,
  confirmMCPHost,
  deleteMCPServer,
  deleteSkill,
  installSkill,
  listExtensions,
  preflightMCPServer,
  previewExtensionImport,
  setMCPServerEnabled,
  setMCPServerOffline,
  setSkillEnabled,
  type AddMCPServerInput,
  type ExtensionImportInput,
  type ExtensionImportPlan,
  type InstallSkillInput,
  type MCPPermission,
  type MCPPreflight,
  type MCPSandboxFilesystem,
  type MCPSandboxNetwork,
  type ManagedMCPServer,
} from '../api/extensions'
import { ConfirmDialog } from './ConfirmDialog'
import { Icon } from './Icon'
import { EmptyState, ErrorState, LoadingState } from './PageStates'
import { toast } from '../stores/toasts'
import './ExtensionsSettings.css'

type ExtensionTab = 'skills' | 'mcp'

export default function ExtensionsSettings({ initialTab = 'skills' }: { initialTab?: ExtensionTab }): React.JSX.Element {
  const [tab, setTab] = useState<ExtensionTab>(initialTab)
  const [showAdd, setShowAdd] = useState(false)
  const [showImporter, setShowImporter] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<
    | { kind: 'skill'; name: string; scope: 'user' | 'project'; enabled: boolean }
    | { kind: 'mcp'; name: string }
    | null
  >(null)
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: ['extensions'],
    queryFn: listExtensions,
    refetchInterval: 5000,
    retry: false,
  })

  const refresh = (): void => {
    void queryClient.invalidateQueries({ queryKey: ['extensions'] })
  }
  const skillMutation = useMutation({
    mutationFn: installSkill,
    onSuccess: (skill) => {
      toast.success(`技能 ${skill.name} 已安装`)
      setShowAdd(false)
      refresh()
    },
  })
  const mcpMutation = useMutation({
    mutationFn: addMCPServer,
    onSuccess: (result) => {
      toast.success(`MCP ${result.server.name} 已写入配置${result.server.host ? '，请在服务列表核对并确认本机启动' : ''}`)
      setShowAdd(false)
      refresh()
    },
  })
  const skillControlMutation = useMutation({
    mutationFn: async (action: { name: string; scope: 'user' | 'project'; enabled: boolean; delete?: boolean }): Promise<void> => {
      if (action.delete) await deleteSkill(action.name, action.scope, action.enabled)
      else await setSkillEnabled(action.name, action.scope, !action.enabled)
    },
    onSuccess: (_result, action) => {
      toast.info(action.delete ? `技能 ${action.name} 已删除` : `技能 ${action.name} 已${action.enabled ? '停用' : '启用'}`)
      setDeleteTarget(null)
      refresh()
    },
    onError: (error: unknown) => toast.error(error instanceof Error ? error.message : String(error)),
  })
  const mcpControlMutation = useMutation({
    mutationFn: async (action: { name: string; enabled?: boolean; delete?: boolean }): Promise<void> => {
      if (action.delete) await deleteMCPServer(action.name)
      else await setMCPServerEnabled(action.name, !action.enabled)
    },
    onSuccess: (_result, action) => {
      toast.info(action.delete ? `MCP ${action.name} 已从配置删除，重启后生效` : `MCP ${action.name} 已${action.enabled ? '停用' : '启用'}，重启后生效`)
      setDeleteTarget(null)
      refresh()
    },
    onError: (error: unknown) => toast.error(error instanceof Error ? error.message : String(error)),
  })

  return (
    <div className="extensions-settings">
      <header className="extensions-header">
        <div>
          <h2>扩展能力</h2>
          <p>管理可复用的技能和 MCP 外部工具。</p>
        </div>
        <div className="extensions-header__actions">
          <button className="btn" onClick={() => { setShowImporter((value) => !value); setShowAdd(false) }}>
            {showImporter ? '收起导入' : '统一导入'}
          </button>
          <button className="btn btn-primary" onClick={() => { setShowAdd((value) => !value); setShowImporter(false) }}>
            {showAdd ? '收起' : tab === 'skills' ? '手动添加技能' : '手动添加 MCP'}
          </button>
        </div>
      </header>

      <div className="extensions-tabs" role="group" aria-label="扩展类型">
        <button aria-pressed={tab === 'skills'} className={tab === 'skills' ? 'active' : ''} onClick={() => { setTab('skills'); setShowAdd(false) }}>
          技能 <span>{query.data?.skills.length ?? 0}</span>
        </button>
        <button aria-pressed={tab === 'mcp'} className={tab === 'mcp' ? 'active' : ''} onClick={() => { setTab('mcp'); setShowAdd(false) }}>
          MCP 服务 <span>{query.data?.mcp.servers.length ?? 0}</span>
        </button>
      </div>

      {showImporter ? (
        <UnifiedImportForm
          onInstalled={(result) => {
            const count = result.skills.length + result.mcp_servers.length
            toast.success(`已导入 ${count} 个扩展${result.restart_required ? '，请核对启动权限并重启本地服务' : ''}`)
            if (result.mcp_servers.length) setTab('mcp')
            setShowImporter(false)
            refresh()
          }}
          onCancel={() => setShowImporter(false)}
        />
      ) : null}

      {showAdd && tab === 'skills' ? (
        <SkillInstallForm
          busy={skillMutation.isPending}
          serverError={skillMutation.error}
          onSubmit={(input) => skillMutation.mutateAsync(input)}
          onCancel={() => setShowAdd(false)}
        />
      ) : null}
      {showAdd && tab === 'mcp' ? (
        <MCPInstallForm
          busy={mcpMutation.isPending}
          serverError={mcpMutation.error}
          onSubmit={(input) => mcpMutation.mutate(input)}
          onCancel={() => setShowAdd(false)}
        />
      ) : null}

      {query.isPending ? <LoadingState label="正在读取扩展能力…" />
        : query.isError ? <ErrorState message={String(query.error)} onRetry={() => void query.refetch()} />
          : tab === 'skills' ? (
            <SkillList
              skills={query.data?.skills ?? []}
              diagnostics={query.data?.skill_diagnostics ?? []}
              busy={skillControlMutation.isPending}
              onToggle={(skill) => skillControlMutation.mutate(skill)}
              onDelete={(skill) => setDeleteTarget({ kind: 'skill', ...skill })}
            />
          ) : (
            <MCPList
              servers={query.data?.mcp.servers ?? []}
              configPath={query.data?.mcp.config_path ?? ''}
              configError={query.data?.mcp.error ?? null}
              restartRequired={query.data?.mcp.restart_required ?? false}
              busy={mcpControlMutation.isPending}
              onToggle={(server) => mcpControlMutation.mutate({ name: server.name, enabled: server.enabled })}
              onDelete={(server) => setDeleteTarget({ kind: 'mcp', name: server.name })}
            />
          )}
      <ConfirmDialog
        open={deleteTarget !== null}
        title={deleteTarget?.kind === 'skill' ? `删除技能 ${deleteTarget.name}？` : `删除 MCP ${deleteTarget?.name ?? ''}？`}
        message={deleteTarget?.kind === 'skill' ? '这会永久删除该技能目录及其中的资源文件，无法恢复。' : '将从 mcp.json 删除该服务。重启本地服务后关闭当前连接。'}
        confirmLabel="删除"
        busy={skillControlMutation.isPending || mcpControlMutation.isPending}
        onConfirm={() => {
          if (deleteTarget?.kind === 'skill') skillControlMutation.mutate({ ...deleteTarget, delete: true })
          if (deleteTarget?.kind === 'mcp') mcpControlMutation.mutate({ name: deleteTarget.name, delete: true })
        }}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  )
}

export function UnifiedImportForm({
  onInstalled,
  onCancel,
}: {
  onInstalled: (result: Awaited<ReturnType<typeof applyExtensionImport>>) => void
  onCancel: () => void
}): React.JSX.Element {
  const [rawInput, setRawInput] = useState('')
  const [scope, setScope] = useState<'user' | 'project'>('project')
  const [permission, setPermission] = useState<MCPPermission>('human_approval')
  const previewMutation = useMutation({ mutationFn: previewExtensionImport })
  const applyMutation = useMutation({ mutationFn: applyExtensionImport, onSuccess: onInstalled })
  const plan = previewMutation.data
  const previewedInput = previewMutation.variables
  const blocked = plan?.items.some((item) => item.kind === 'mcp' && !item.preflight?.supported)

  const resetPreview = (): void => {
    previewMutation.reset()
    applyMutation.reset()
  }
  const buildInput = (): ExtensionImportInput => ({
    input: rawInput.trim(),
    skill_scope: scope,
    mcp_permission: permission,
  })
  const preview = (): void => {
    const input = buildInput()
    if (!input.input) return
    previewMutation.mutate(input)
  }
  const install = (): void => {
    if (!plan || !previewedInput || blocked) return
    applyMutation.mutate({
      ...previewedInput,
      fingerprint: plan.fingerprint,
      confirmed: true,
    })
  }
  const error = previewMutation.error ?? applyMutation.error

  return (
    <section className="extension-import">
      <div className="extension-import__intro">
        <div>
          <h3>从外部来源导入</h3>
          <p>粘贴 GitHub URL、owner/repo、<code>npx skills add</code> 命令或外部 <code>mcpServers</code> JSON。</p>
        </div>
        <span className="extension-import__safe"><Icon name="check" size={13} />预览阶段不会联网或执行命令</span>
      </div>

      <div className="extension-import__input">
        <label>
          <span>扩展来源或配置</span>
          <textarea
            rows={9}
            value={rawInput}
            onChange={(event) => { setRawInput(event.target.value); resetPreview() }}
            placeholder={'assafelovic/gpt-researcher\n\n或粘贴 { "mcpServers": { ... } }'}
          />
        </label>
        <div className="extension-import__options">
          <label><span>技能安装范围</span><select value={scope} onChange={(event) => { setScope(event.target.value as 'user' | 'project'); resetPreview() }}><option value="project">当前项目</option><option value="user">用户全局</option></select></label>
          <label><span>MCP 默认权限</span><select value={permission} onChange={(event) => { setPermission(event.target.value as MCPPermission); resetPreview() }}><option value="human_approval">需要审批（推荐）</option><option value="allowed">自动允许</option><option value="forbidden">禁止调用</option></select></label>
          <p>JSON 中指定的 <code>permission</code> 优先，未指定的服务使用默认权限。</p>
        </div>
      </div>

      {plan ? <ImportPlanPreview plan={plan} /> : (
        <div className="extension-import__empty">
          <strong>先生成安全预览</strong>
          <span>TaskMind 会识别技能安装命令与 MCP 服务，并展示实际动作。</span>
        </div>
      )}
      {error ? <div className="error-text extension-form__error">{error instanceof Error ? error.message : String(error)}</div> : null}
      <div className="extension-form__actions">
        {plan && !blocked ? (
          <button className="btn btn-primary" disabled={applyMutation.isPending} onClick={install}>
            {applyMutation.isPending ? '正在导入…' : plan.requires_download ? '确认下载并安装' : '确认写入配置'}
          </button>
        ) : (
          <button className="btn btn-primary" disabled={!rawInput.trim() || previewMutation.isPending} onClick={preview}>
            {previewMutation.isPending ? '正在解析…' : blocked ? '重新预检' : '生成导入预览'}
          </button>
        )}
        <button className="btn" disabled={applyMutation.isPending} onClick={onCancel}>取消</button>
      </div>
    </section>
  )
}

function ImportPlanPreview({ plan }: { plan: ExtensionImportPlan }): React.JSX.Element {
  return (
    <div className="extension-import__preview">
      <div className="extension-import__detected">
        <span>识别结果</span>
        {plan.items.map((item) => (
          <article key={`${item.kind}:${item.name}`}>
            <span className={`extension-import__kind extension-import__kind--${item.kind}`}>{item.kind === 'skill' ? '技能' : 'MCP'}</span>
            <div>
              <strong>{item.name}</strong><p>{item.summary}</p><small>{item.source}</small>
              {item.kind === 'mcp' && <>
                {item.permission && (
                  <div className="mcp-permission" data-override={item.permission_differs_from_default}>
                    <strong>工具权限 · {permissionLabel(item.permission)}</strong>
                    {item.permission_source === 'default' && <span>使用默认权限</span>}
                    {item.permission_source === 'json' && (
                      <span>{item.permission_differs_from_default
                        ? `JSON 指定，覆盖默认权限「${permissionLabel(item.default_permission)}」`
                        : 'JSON 指定，与默认权限一致'}</span>
                    )}
                  </div>
                )}
                {item.preflight && <PolicyReport report={item.preflight} />}
                {item.preflight?.filesystem === 'host' && <HostWarning />}
              </>}
            </div>
          </article>
        ))}
      </div>
      <div className="extension-import__actions-preview">
        <span>确认后执行</span>
        <ol>{plan.actions.map((action, index) => <li key={`${index}:${action}`}>{action}</li>)}</ol>
        {plan.warnings.map((warning) => <p className="extension-import__warning" key={warning}>{warning}</p>)}
        {plan.requires_restart ? <p className="extension-import__restart">MCP 只写入配置，重启 TaskMind Host 后才会启动。</p> : null}
      </div>
    </div>
  )
}

function SkillList({
  skills,
  diagnostics,
  busy,
  onToggle,
  onDelete,
}: {
  skills: Awaited<ReturnType<typeof listExtensions>>['skills']
  diagnostics: Awaited<ReturnType<typeof listExtensions>>['skill_diagnostics']
  busy: boolean
  onToggle: (skill: { name: string; scope: 'user' | 'project'; enabled: boolean }) => void
  onDelete: (skill: { name: string; scope: 'user' | 'project'; enabled: boolean }) => void
}): React.JSX.Element {
  return (
    <div className="extension-list-wrap">
      {skills.length === 0 ? (
        <EmptyState title="尚未安装技能" hint="导入或手动添加技能后，TaskMind 可以在相关任务中使用。" icon="memory" />
      ) : (
        <div className="extension-list">
          {skills.map((skill) => (
            <article className={`extension-row ${skill.enabled ? '' : 'extension-row--disabled'}`} key={`${skill.scope}:${skill.name}`}>
              <span className="extension-row__icon"><Icon name="memory" size={15} /></span>
              <div className="extension-row__main">
                <div><strong>{skill.name}</strong><span className="extension-scope">{skill.scope === 'project' ? '当前项目' : '用户全局'}</span>{!skill.enabled ? <span className="extension-scope">已停用</span> : null}</div>
                <p>{skill.description}</p>
              </div>
              <span className="extension-row__path mono" title={skill.location}>{skill.location}</span>
              <div className="extension-row__actions">
                <button className="btn btn-sm" disabled={busy} onClick={() => onToggle(skill)}>{skill.enabled ? '停用' : '启用'}</button>
                <button className="btn btn-sm btn-danger" disabled={busy} onClick={() => onDelete(skill)}>删除</button>
              </div>
            </article>
          ))}
        </div>
      )}
      {diagnostics.length > 0 ? (
        <details className="extension-diagnostics">
          <summary>{diagnostics.length} 个技能未能加载</summary>
          {diagnostics.map((item) => <p key={`${item.scope}:${item.location}`}><strong>{item.name}</strong> · {item.reason}</p>)}
        </details>
      ) : null}
    </div>
  )
}

const fileModes: Record<MCPSandboxFilesystem, string> = {
  none: '不读取工作区文件',
  read_only: '只读临时副本',
  workspace_write: '可写临时副本',
  host: '本机用户权限',
}
const networkModes: Record<MCPSandboxNetwork, string> = {
  denied: '禁止联网',
  unrestricted: '允许联网',
}

function HostWarning(): React.JSX.Element {
  return (
    <aside className="extension-import__warning">
      <strong>危险 · 在本机用户权限下执行</strong>
      <br />程序可访问当前用户的文件并联网。启动先于工具审批，保存后请在服务列表单独确认启动。
    </aside>
  )
}

function PolicyReport({ report }: { report: MCPPreflight }): React.JSX.Element {
  return (
    <section className="mcp-policy" aria-live="polite">
      <strong className={report.supported ? '' : 'error-text'}>
        {report.supported ? '静态预检通过' : '静态预检未通过'}
      </strong>
      <span>预计后端 {report.backend}</span>
      <span>请求 {fileModes[report.filesystem]} · {networkModes[report.network]}</span>
      {!!report.input_files.length && <>
        <span>工作区 · {report.workspace}</span>
        <span>输入文件 · {report.input_files.join('、')}</span>
      </>}
      {report.filesystem === 'workspace_write' && <span>修改限于临时副本，MCP 不自动回写。</span>}
      {!!report.supported_filesystems.length && (
        <span>
          支持 {report.supported_filesystems.map((mode) => fileModes[mode]).join('、')}
          {' · '}{report.supported_networks.map((mode) => networkModes[mode]).join('、')}
        </span>
      )}
      {report.reasons.map((reason) => <span className="error-text" key={reason}>{reason}</span>)}
      {report.suggestions.map((suggestion) => <span key={suggestion}>{suggestion}</span>)}
    </section>
  )
}

function runtimeResult(result: boolean | null, pending: string): string {
  return result == null ? pending : result ? '成功' : '失败'
}

function MCPList({
  servers,
  configPath,
  configError,
  restartRequired,
  busy,
  onToggle,
  onDelete,
}: {
  servers: ManagedMCPServer[]
  configPath: string
  configError: string | null
  restartRequired: boolean
  busy: boolean
  onToggle: (server: ManagedMCPServer) => void
  onDelete: (server: ManagedMCPServer) => void
}): React.JSX.Element {
  // 弹窗保留点击时看到的程序签名，后台轮询不能替用户接受新版本。
  const [target, setTarget] = useState<ManagedMCPServer | null>(null)
  const queryClient = useQueryClient()
  const policyMutation = useMutation({
    mutationFn: async (server: ManagedMCPServer) => {
      if (server.host) await confirmMCPHost(server.name, server.host.signature)
      else if (server.offline_revision) await setMCPServerOffline(server.name, server.offline_revision)
    },
    onSuccess: (_result, server) => {
      toast.success(`${server.name} 已${server.host ? '确认本机启动' : '改为禁止联网'}，请重启 TaskMind Host。`)
    },
    onError: (error) => toast.error(error.message),
    onSettled: () => {
      setTarget(null)
      void queryClient.invalidateQueries({ queryKey: ['extensions'] })
    },
  })
  return (
    <div className="extension-list-wrap">
      <div className="mcp-config-note">
        <div><strong>配置文件</strong><span className="mono">{configPath || '尚未创建'}</span></div>
        <p>{restartRequired ? '配置已有变更等待应用，请重启 TaskMind Host。' : '保存后重启 TaskMind Host 以连接服务并注册工具。'}</p>
      </div>
      {restartRequired ? <div className="extension-restart-notice">MCP 配置与当前运行进程不同步，重启本地服务 前旧连接与工具仍可能继续存在。</div> : null}
      {configError ? <div className="error-text extension-error">{configError}</div> : null}
      {servers.length === 0 ? (
        <EmptyState title="尚未添加 MCP 服务" hint="通过 stdio 连接可信的本地 MCP 服务。" icon="computer" />
      ) : (
        <div className="extension-list">
          {servers.map((server) => (
            <article className="extension-row extension-row--mcp" key={server.name}>
              <span className={`mcp-state mcp-state--${server.state}`} aria-hidden="true" />
              <div className="extension-row__main">
                <div><strong>{server.name}</strong><span className="extension-scope">{server.enabled ? mcpStateLabel(server.state) : '已停用'}</span></div>
                <p className="mono" title={server.command}>{server.command}</p>
                <PolicyReport report={server.preflight} />
                <small>
                  握手 {runtimeResult(server.handshake_ok, '未握手')} · 最近调用 {runtimeResult(server.last_call_ok, '未调用')}
                  {server.sandbox_backend && ` · 实际后端 ${server.sandbox_backend}`}
                </small>
                {server.sandbox.filesystem === 'host' && (
                  <aside className="extension-import__warning">
                    <strong>危险 · 在本机用户权限下执行</strong>
                    {server.host?.confirmed ? ' · 已确认启动' : ' · 未确认启动'}
                  </aside>
                )}
                {server.host && !server.host.confirmed && (
                  <button className="btn btn-sm btn-danger" disabled={busy} onClick={() => setTarget(server)}>核对本机启动</button>
                )}
                {server.offline_revision && (
                  <button className="btn btn-sm" disabled={busy} onClick={() => setTarget(server)}>改为禁止联网</button>
                )}
                {server.error ? <small className="error-text">{server.error}</small> : null}
              </div>
              <div className="mcp-row__meta">
                <span>{permissionLabel(server.permission)}</span>
                {server.sandboxed && <span>沙箱已启用</span>}
                <span>{server.tool_names.length} 个工具</span>
                {server.env_names.length ? <span>{server.env_names.length} 个环境变量</span> : null}
              </div>
              <div className="extension-row__actions">
                <button className="btn btn-sm" disabled={busy || (!server.enabled && !server.preflight.supported)} onClick={() => onToggle(server)}>{server.enabled ? '停用' : '启用'}</button>
                <button className="btn btn-sm btn-danger" disabled={busy} onClick={() => onDelete(server)}>删除</button>
              </div>
            </article>
          ))}
        </div>
      )}
      {target && (
        <ConfirmDialog
          open
          title={target.host ? `允许 ${target.name} 在本机启动？` : `将 ${target.name} 改为禁止联网？`}
          tone={target.host ? 'danger' : 'primary'}
          message={target.host ? (
            <section className="mcp-confirm">
              <strong>程序将在本机用户权限下执行，可读写用户文件并联网。</strong>
              <span>重启后将在工具审批前启动。程序或配置变化后需重新确认。</span>
              <span>程序 · {target.host.program}</span>
              <span>工作目录 · {target.host.working_directory}</span>
              <span>工作区 · {target.host.workspace}</span>
              <span>工具权限 · {permissionLabel(target.permission)}</span>
              <span>参数 {target.argument_count} 个，环境变量 {target.env_names.length} 个。请在 {configPath} 核对原值。</span>
              <code>程序 SHA-256 · {target.host.program_sha256}</code>
              <code>启动签名 · {target.host.signature}</code>
            </section>
          ) : (
            <section className="mcp-confirm">
              <span>网络权限 · {networkModes[target.sandbox.network]} → 禁止联网</span>
              {!!target.sandbox.allowed_domains.length && <span>清空允许域名 · {target.sandbox.allowed_domains.join('、')}</span>}
              <span>文件权限保持为{fileModes[target.sandbox.filesystem]}，重启后生效。</span>
            </section>
          )}
          confirmLabel={target.host ? '确认以本机权限启动' : '确认禁止联网'}
          cancelLabel="取消"
          busy={policyMutation.isPending}
          onConfirm={() => policyMutation.mutate(target)}
          onCancel={() => setTarget(null)}
        />
      )}
    </div>
  )
}

export function SkillInstallForm({
  busy,
  serverError,
  onSubmit,
  onCancel,
}: {
  busy: boolean
  serverError: unknown
  onSubmit: (input: InstallSkillInput) => Promise<unknown>
  onCancel: () => void
}): React.JSX.Element {
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [instructions, setInstructions] = useState('')
  const [scope, setScope] = useState<'user' | 'project'>('project')
  const [error, setError] = useState<string | null>(null)

  const preview = useMemo(() => `---\nname: ${name || 'my-skill'}\ndescription: ${description || '这项技能适合解决什么任务'}\n---\n\n${instructions || '# 操作方法\n\n1. 描述执行步骤。'}`, [description, instructions, name])
  const submit = async (): Promise<void> => {
    setError(null)
    if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(name) || name.length > 64) {
      setError('名称只能使用小写字母、数字和单连字符，最长 64 个字符。')
      return
    }
    if (!description.trim() || !instructions.trim()) {
      setError('请填写用途说明和完整指令。')
      return
    }
    await onSubmit({ name, description: description.trim(), instructions: instructions.trim(), scope })
  }

  return (
    <section className="extension-form">
      <div className="extension-form__fields">
        <div className="extension-form__heading"><strong>添加技能</strong><span>本地服务会生成并校验 SKILL.md</span></div>
        <label><span>名称</span><input value={name} onChange={(event) => setName(event.target.value)} placeholder="例如 release-check" /></label>
        <label><span>用途说明</span><input value={description} onChange={(event) => setDescription(event.target.value)} placeholder="说明什么情况下应该使用这项技能" /></label>
        <label><span>安装范围</span><select value={scope} onChange={(event) => setScope(event.target.value as 'user' | 'project')}><option value="project">当前项目</option><option value="user">用户全局</option></select></label>
        <label><span>执行指令（Markdown）</span><textarea rows={9} value={instructions} onChange={(event) => setInstructions(event.target.value)} placeholder="# 操作方法&#10;&#10;1. 先确认输入…&#10;2. 执行…&#10;3. 验证结果…" /></label>
      </div>
      <div className="extension-form__preview"><span>文件预览</span><pre>{preview}</pre></div>
      {(error || serverError) ? <div className="error-text extension-form__error">{error ?? String(serverError)}</div> : null}
      <div className="extension-form__actions"><button className="btn btn-primary" disabled={busy} onClick={() => void submit()}>{busy ? '正在安装…' : '安装技能'}</button><button className="btn" onClick={onCancel}>取消</button></div>
    </section>
  )
}

export function MCPInstallForm({
  busy,
  serverError,
  onSubmit,
  onCancel,
}: {
  busy: boolean
  serverError: unknown
  onSubmit: (input: AddMCPServerInput) => void
  onCancel: () => void
}): React.JSX.Element {
  const [name, setName] = useState('')
  const [command, setCommand] = useState('')
  const [argsText, setArgsText] = useState('')
  const [envText, setEnvText] = useState('')
  const [cwd, setCwd] = useState('')
  const [permission, setPermission] = useState<MCPPermission>('human_approval')
  const [filesystem, setFilesystem] = useState<MCPSandboxFilesystem>('none')
  const [network, setNetwork] = useState<MCPSandboxNetwork>('denied')
  const [filesText, setFilesText] = useState('')
  const [checking, setChecking] = useState(false)
  const [checked, setChecked] = useState<{ input: AddMCPServerInput; report: MCPPreflight } | null>(null)
  const [error, setError] = useState<string | null>(null)

  const host = filesystem === 'host'
  const files = lines(filesText)
  const envResult = parseEnv(envText)
  const input: AddMCPServerInput = {
    name: name.trim(),
    transport: 'stdio',
    command: command.trim(),
    args: lines(argsText),
    ...(cwd.trim() ? { cwd: cwd.trim() } : {}),
    env: envResult.env,
    enabled: true,
    permission,
    sandbox: { filesystem, network, input_files: host ? [] : files },
  }
  const preview = {
    ...input,
    env: Object.fromEntries(Object.keys(input.env).map((key) => [key, '••••'])),
  }

  const changeFiles = (value: string): void => {
    setFilesText(value)
    if (!lines(value).length) setFilesystem('none')
    else if (filesystem === 'none') setFilesystem('read_only')
  }
  const changeMode = (mode: MCPSandboxFilesystem): void => {
    setFilesystem(mode)
    if (mode === 'host') setNetwork('unrestricted')
    else if (host) setNetwork('denied')
  }
  const check = async (): Promise<void> => {
    setChecked(null)
    setError(null)
    if (!/^[a-zA-Z0-9_]+$/.test(input.name)) {
      setError('服务名称只能包含字母、数字和下划线。')
      return
    }
    if (!input.command || envResult.error) {
      setError(envResult.error ?? '启动命令不能为空。')
      return
    }
    setChecking(true)
    try {
      const report = await preflightMCPServer(input)
      setChecked({ input, report })
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setChecking(false)
    }
  }
  const canSave = checked?.report.supported && !checking && !busy

  return (
    <section className="extension-form">
      <fieldset className="extension-form__fields mcp-fields" disabled={busy || checking}
        onChange={() => { setChecked(null); setError(null) }}>
        <div className="extension-form__heading">
          <strong>添加 MCP 服务</strong>
          <span>Windows 隔离模式支持自包含原生 .exe，禁止联网。请直接指定程序，避免 npx、uvx、Python 等启动器。</span>
        </div>
        <label><span>服务名称</span><input value={name} onChange={(event) => setName(event.target.value)} placeholder="例如 ping" /></label>
        <label><span>启动命令</span><input value={command} onChange={(event) => setCommand(event.target.value)} placeholder="C:\Tools\ping-mcp.exe" /></label>
        <label><span>参数（每行一个）</span><textarea rows={3} value={argsText} onChange={(event) => setArgsText(event.target.value)} placeholder="--stdio" /></label>
        <label><span>工作目录（可选）</span><input value={cwd} onChange={(event) => setCwd(event.target.value)} placeholder="留空使用工作区根目录" /></label>
        <label>
          <span>工具权限</span>
          <select value={permission} onChange={(event) => setPermission(event.target.value as MCPPermission)}>
            <option value="human_approval">按规则审批（推荐）</option>
            <option value="allowed">自动允许</option>
            <option value="forbidden">禁止调用</option>
          </select>
        </label>
        <label>
          <span>文件权限</span>
          <select value={filesystem} onChange={(event) => changeMode(event.target.value as MCPSandboxFilesystem)}>
            <option value="none" disabled={files.length > 0}>不读取工作区文件</option>
            <option value="read_only">只读临时副本</option>
            <option value="workspace_write">可写临时副本</option>
            <option value="host">在本机用户权限下执行（危险）</option>
          </select>
          {filesystem === 'workspace_write' && <small>修改限于临时副本，MCP 不自动回写。</small>}
        </label>
        {host ? <HostWarning /> : (
          <label>
            <span>输入文件（工作区相对路径，每行一个）</span>
            <textarea rows={3} value={filesText} onChange={(event) => changeFiles(event.target.value)} placeholder={'docs/report.txt\ndata/sample.csv'} />
            <small>发现工具时不传文件。调用时复制列出的文件，默认只读，最多 32 个、合计 8 MiB。</small>
          </label>
        )}
        <label>
          <span>网络权限</span>
          <select value={network} disabled={host} onChange={(event) => setNetwork(event.target.value as MCPSandboxNetwork)}>
            <option value="denied">禁止联网</option>
            <option value="unrestricted">允许联网</option>
          </select>
        </label>
        <label>
          <span>环境变量（每行 KEY=VALUE）</span>
          <textarea rows={2} value={envText} onChange={(event) => setEnvText(event.target.value)} placeholder={host ? 'API_KEY=${API_KEY}' : '请留空'} />
          <small>{host ? '建议使用 ${ENV_NAME} 引用，预览隐藏变量值。' : 'Windows 隔离模式不支持自定义环境变量。'}</small>
        </label>
      </fieldset>
      <div className="extension-form__preview mcp-preview">
        <span>mcp.json 预览</span>
        <pre>{JSON.stringify({ servers: [preview] }, null, 2)}</pre>
        {checked && <PolicyReport report={checked.report} />}
      </div>
      {(error || serverError) ? <div className="error-text extension-form__error" role="alert">{error ?? String(serverError)}</div> : null}
      <div className="extension-form__notice">静态预检和保存均不启动程序。重启 TaskMind Host 后在服务列表查看握手及工具调用结果。</div>
      <div className="extension-form__actions">
        <button className="btn" disabled={busy || checking} onClick={() => void check()}>{checking ? '正在预检…' : '静态预检'}</button>
        <button className="btn btn-primary" disabled={!canSave} onClick={() => { if (canSave && checked) onSubmit(checked.input) }}>
          {busy ? '正在保存…' : '保存 MCP 配置'}
        </button>
        <button className="btn" disabled={busy} onClick={onCancel}>取消</button>
      </div>
    </section>
  )
}

function lines(value: string): string[] {
  return value.split('\n').map((item) => item.trim()).filter(Boolean)
}

export function parseEnv(value: string): { env: Record<string, string>; error: string | null } {
  const env: Record<string, string> = {}
  for (const line of lines(value)) {
    const separator = line.indexOf('=')
    if (separator <= 0) return { env: {}, error: '环境变量格式错误，请逐行填写 KEY=VALUE。' }
    const key = line.slice(0, separator).trim()
    const envValue = line.slice(separator + 1).trim()
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key) || !envValue) return { env: {}, error: '环境变量格式错误，请检查变量名和空值。' }
    env[key] = envValue
  }
  return { env, error: null }
}

function mcpStateLabel(state: ManagedMCPServer['state']): string {
  if (state === 'running') return '已连接'
  if (state === 'failed') return '启动失败'
  if (state === 'starting') return '正在启动'
  if (state === 'restart_required') return '等待重启'
  return '已停止'
}

function permissionLabel(permission: MCPPermission): string {
  if (permission === 'allowed') return '自动允许'
  if (permission === 'forbidden') return '禁止调用'
  return '需要审批'
}

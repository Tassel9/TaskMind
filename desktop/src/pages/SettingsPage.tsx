import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { version as clientVersion } from '../../package.json'
import { getComputerStatus } from '../api/computer'
import { getSystemInfo } from '../api/system'
import ComputerStatusView from '../components/ComputerStatusView'
import ConnectionsSettings from '../components/ConnectionsSettings'
import ContextBudgetSettings from '../components/ContextBudgetSettings'
import { CollaborationSettings } from '../components/Collaboration'
import ExtensionsSettings from '../components/ExtensionsSettings'
import { Icon } from '../components/Icon'
import ModelSettingsPanel from '../components/ModelSettingsPanel'
import { ErrorState } from '../components/PageStates'
import { PageShell } from '../components/PageShell'
import { useBusyEnter } from '../stores/busyEnter'

export type SettingsSection = 'general' | 'models' | 'connections' | 'extensions' | 'advanced' | 'mcp'

const releaseUrl = 'https://github.com/Tassel9/TaskMind/releases/latest'

function ClientVersion(): React.JSX.Element {
  const [failed, setFailed] = useState(false)
  const openRelease = async (): Promise<void> => {
    setFailed(false)
    try {
      if (window.taskmind) {
        setFailed(!await window.taskmind.openExternal(releaseUrl))
      } else {
        window.open(releaseUrl, '_blank', 'noopener,noreferrer')
      }
    } catch {
      setFailed(true)
    }
  }
  return (
    <section className="settings-group">
      <header className="settings-group__header">
        <div><h3>客户端版本</h3><p>v{clientVersion}</p></div>
        <button type="button" className="btn btn-ghost btn-sm" onClick={() => void openRelease()}>
          查看新版本 <Icon name="external" size={14} />
        </button>
      </header>
      {failed && <p role="alert">无法打开浏览器，请手动访问 {releaseUrl}</p>}
    </section>
  )
}

export default function SettingsPage({ initialSection = 'general' }: { initialSection?: SettingsSection }): React.JSX.Element {
  const [section, setSection] = useState<SettingsSection>(initialSection === 'mcp' ? 'extensions' : initialSection)

  const infoQuery = useQuery({
    queryKey: ['system-info'],
    queryFn: () => getSystemInfo(),
    refetchInterval: 5000,
    retry: false,
  })

  const computerQuery = useQuery({
    queryKey: ['computer-status'],
    enabled: section === 'advanced',
    queryFn: () => getComputerStatus(),
    refetchInterval: 5000,
    retry: false,
  })

  const desktop = window.taskmind
  const busyEnter = useBusyEnter()

  return (
    <PageShell
      title="设置"
      subtitle="管理模型、个人连接与扩展能力。"
    >
      <div className="settings-layout">
        <div className="settings-sections" role="group" aria-label="设置分类">
          {([['general', '通用'], ['models', '模型'], ['connections', '连接'], ['extensions', '扩展能力'], ['advanced', '高级']] as const).map(([id, label]) => (
            <button key={id} type="button" aria-pressed={section === id} onClick={() => setSection(id)}>
              {label}
            </button>
          ))}
        </div>

        <main className="settings-content">
          {section === 'advanced' && (
            <div className="settings-general advanced-options">
              <details><summary>协作方式</summary><CollaborationSettings /></details>
              <details><summary>上下文</summary><ContextBudgetSettings /></details>
              <details><summary>本机运行信息</summary>
                <dl className="settings-info-list">
                  <InfoRow label="服务版本" value={infoQuery.data?.version ?? '—'} />
                  <InfoRow label="数据库" value={infoQuery.data?.database ?? '—'} mono />
                  <InfoRow label="平台" value={desktop?.platform === 'win32' ? 'Windows' : desktop?.platform ?? '浏览器'} />
                  <InfoRow label="Electron" value={desktop?.versions.electron ?? '—'} />
                </dl>
                <ComputerStatusView status={computerQuery.data ?? null} loading={computerQuery.isLoading} />
              </details>
            </div>
          )}
          {section === 'connections' ? <ConnectionsSettings /> : null}
          {section === 'extensions' ? <ExtensionsSettings initialTab={initialSection === 'mcp' ? 'mcp' : 'skills'} /> : null}
          {section === 'models' ? <ModelSettingsPanel /> : null}
          {section === 'general' ? (
            <div className="settings-general">
              {desktop && <section className="settings-group">
                <header className="settings-group__header busy-enter">
                  <div>
                    <h3>运行时的发送方式</h3>
                    <p>Enter 和发送按钮使用所选方式，{desktop.platform === 'darwin' ? '⌘' : 'Ctrl'}+Enter 使用另一种。</p>
                  </div>
                  <div className="segmented-control" role="group" aria-label="运行时的发送方式">
                    {(['followup', 'steer'] as const).map(value => (
                      <button key={value} type="button" aria-pressed={busyEnter.primary === value}
                        className={busyEnter.primary === value ? 'active' : ''} onClick={() => busyEnter.select(value)}>
                        {value === 'followup' ? '排队发送' : '插话发送'}
                      </button>
                    ))}
                  </div>
                </header>
              </section>}
              <section className="settings-group">
                <header className="settings-group__header">
                  <div><h3>本地服务</h3><p>当前用于对话的模型</p></div>
                  {!infoQuery.isLoading && !infoQuery.isError ? <span className="settings-status"><i />已连接</span> : null}
                </header>
                {infoQuery.isLoading ? (
                  <div className="settings-loading"><span className="spinner" />正在检查本地服务…</div>
                ) : infoQuery.isError ? (
                  <ErrorState
                    message="无法连接 TaskMind Host"
                    hint="请在 backend 目录运行 python -m app.server，然后重试。"
                    onRetry={() => void infoQuery.refetch()}
                  />
                ) : (
                  <dl className="settings-info-list">
                    <InfoRow label="模型提供商" value={infoQuery.data?.provider ?? '—'} />
                    <InfoRow label="当前模型" value={infoQuery.data?.model ?? '—'} />
                  </dl>
                )}
              </section>
              <ClientVersion />
            </div>
          ) : null}
        </main>
      </div>
    </PageShell>
  )
}

function InfoRow({
  label,
  value,
  mono = false,
}: {
  label: string
  value: string
  mono?: boolean
}): React.JSX.Element {
  return <div><dt>{label}</dt><dd className={mono ? 'mono' : undefined}>{value}</dd></div>
}

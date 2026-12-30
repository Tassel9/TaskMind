import { useQuery } from '@tanstack/react-query'
import { useState } from 'react'

import { getComputerStatus } from '../api/computer'
import { getSystemInfo } from '../api/system'
import ComputerStatusView from '../components/ComputerStatusView'
import ConnectionsSettings from '../components/ConnectionsSettings'
import ExtensionsSettings from '../components/ExtensionsSettings'
import ModelSettingsPanel from '../components/ModelSettingsPanel'
import { ErrorState } from '../components/PageStates'
import { PageShell } from '../components/PageShell'

export default function SettingsPage(): React.JSX.Element {
  const [section, setSection] = useState<'general' | 'models' | 'connections' | 'extensions'>('general')

  const infoQuery = useQuery({
    queryKey: ['system-info'],
    queryFn: () => getSystemInfo(),
    refetchInterval: 5000,
    retry: false,
  })

  const computerQuery = useQuery({
    queryKey: ['computer-status'],
    queryFn: () => getComputerStatus(),
    refetchInterval: 5000,
    retry: false,
  })

  const desktop = window.taskmind

  return (
    <PageShell
      title="设置"
      subtitle="管理运行环境、模型、个人连接与扩展能力。"
    >
      <div className="settings-layout">
        <div className="settings-sections" role="group" aria-label="设置分类">
          {([['general', '通用'], ['models', '模型'], ['connections', '连接'], ['extensions', '扩展能力']] as const).map(([id, label]) => (
            <button key={id} type="button" aria-pressed={section === id} onClick={() => setSection(id)}>
              {label}
            </button>
          ))}
        </div>

        <main className="settings-content">
          {section === 'connections' ? <ConnectionsSettings /> : null}
          {section === 'extensions' ? <ExtensionsSettings /> : null}
          {section === 'models' ? <ModelSettingsPanel /> : null}
          {section === 'general' ? (
            <div className="settings-general">
              <section className="settings-group">
                <header className="settings-group__header">
                  <div><h3>TaskMind Host</h3><p>模型服务与本地数据运行状态</p></div>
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
                    <InfoRow label="服务版本" value={infoQuery.data?.version ?? '—'} />
                    <InfoRow label="数据库" value={infoQuery.data?.database ?? '—'} mono />
                  </dl>
                )}
              </section>

              <section className="settings-group">
                <header className="settings-group__header">
                  <div><h3>电脑操作</h3><p>Windows 本地运行时</p></div>
                </header>
                <ComputerStatusView
                  status={computerQuery.data ?? null}
                  loading={computerQuery.isLoading}
                />
              </section>

              <section className="settings-group">
                <header className="settings-group__header">
                  <div><h3>桌面客户端</h3><p>当前应用与运行环境版本</p></div>
                </header>
                <dl className="settings-info-list">
                  <InfoRow label="应用版本" value="0.1.0" />
                  <InfoRow label="平台" value={desktop?.platform === 'win32' ? 'Windows' : desktop?.platform ?? '浏览器'} />
                  <InfoRow label="Electron" value={desktop?.versions.electron ?? '—'} />
                  <InfoRow label="Chrome / Node" value={`${desktop?.versions.chrome ?? '—'} / ${desktop?.versions.node ?? '—'}`} />
                </dl>
              </section>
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

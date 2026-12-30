import { useEffect, useState } from 'react'

import {
  changePreference, listPreferences,
  type PreferenceChange, type PreferenceItem, type PreferenceSnapshot,
} from '../api/preferences'
import { ConfirmDialog } from './ConfirmDialog'
import { Badge, Button } from './ui'
import './PreferenceSettings.css'

const notices = {
  enable: '已开启偏好学习',
  disable: '已关闭偏好学习，记录仍保留在本机',
  stop: '已清除这项记录并停止学习',
  forget: '已忘记这项偏好',
  resume: '已允许从新的选择和纠正中重新学习',
  auto_on: '已开启主动使用',
  auto_off: '已切换为仅观察',
  pause_auto: '已暂停使用这项习惯，学习记录会保留',
  allow_auto: '已允许在主动使用模式下参考这项习惯',
}

function status(item: PreferenceItem, settings: PreferenceSnapshot): string {
  if (item.state === 'disabled') return '已停止学习'
  if (!settings.enabled) return '已关闭'
  if (item.auto_paused) return '已暂停使用'
  if (item.state === 'paused') return '已暂停'
  if (item.state === 'observing') return '观察中'
  return item.source === 'declared' || settings.auto_apply ? '按需使用' : '多次一致 · 暂未使用'
}

function basis(item: PreferenceItem): string {
  if (item.state === 'disabled') return '恢复后会从新记录开始学习。'
  if (item.source === 'declared') return '你明确表达的偏好'
  if (!item.support) return '暂无有效的选择或纠正记录。'
  const counts = []
  if (item.choices) counts.push(`选择 ${item.choices} 次`)
  if (item.corrections) counts.push(`纠正 ${item.corrections} 次`)
  return [`来自 ${item.support} 个独立任务`, ...counts].join(' · ')
}

type Confirmation = { action: 'forget' | 'stop'; item: PreferenceItem }

export default function PreferenceSettings(): React.JSX.Element {
  // 仅在打开本页时读取，离开时释放，避免个人偏好留在共享的查询、变更缓存中。
  const [data, setData] = useState<PreferenceSnapshot>()
  const [reload, setReload] = useState(0)
  const [busy, setBusy] = useState(false)
  const [confirmation, setConfirmation] = useState<Confirmation>()
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  useEffect(() => {
    let active = true
    void listPreferences().then(
      snapshot => { if (active) setData(snapshot) },
      () => { if (active) setError('无法读取偏好，请在 Windows 桌面主窗口重试。') },
    )
    return () => { active = false }
  }, [reload])

  async function apply(change: PreferenceChange): Promise<void> {
    if (!data || busy || error) return
    setBusy(true)
    setNotice('')
    try {
      setData(await changePreference(change, data.revision))
      setNotice(notices[change.action])
    } catch {
      setData(undefined)
      setError('无法确认更改，偏好可能已更新。请重新加载后核对。')
    } finally {
      setBusy(false)
      setConfirmation(undefined)
    }
  }

  if (error) return (
    <div className="preference-actions">
      <span role="alert">{error}</span>
      <Button onClick={() => { setError(''); setReload(n => n + 1) }}>重新加载</Button>
    </div>
  )
  if (!data) return <p role="status">正在读取日常偏好…</p>
  const stopping = confirmation?.action === 'stop'

  return (
    <section aria-label="日常偏好" className="preference-settings">
      <div className="section-heading">
        <div>
          <h2>从日常对话中学习</h2>
          <p>开启后，TaskMind 会用当前配置的模型分析普通对话中的选择、纠正和相关回复。个人资料的本机填入不参与学习。</p>
          <p>你明确表达的偏好会用于相似任务。关闭后暂停学习和使用，保留已有记录。</p>
        </div>
        <Button disabled={busy} variant={data.enabled ? 'default' : 'primary'}
          onClick={() => void apply({ action: data.enabled ? 'disable' : 'enable' })}>
          {data.enabled ? '关闭学习' : '开启学习'}
        </Button>
      </div>
      {data.enabled && (
        <div className="section-heading preference-mode">
          <div>
            <h3>从选择和纠正中推测的习惯 <Badge tone={data.auto_apply ? 'success' : 'default'}>
              {data.auto_apply ? '主动使用' : '仅观察'}
            </Badge></h3>
            <p>{data.auto_apply
              ? '遇到类似任务时，可以用多次一致的习惯调整低风险建议或文字草稿。你这次的要求优先。'
              : '仅观察时，推测出的习惯不会改变回复。开启主动使用后，多次一致的习惯可用于低风险建议和文字草稿。'}</p>
            <p>在输入框按 Ctrl + K，选择“本次不用日常偏好”，可以单次跳过学习和使用。</p>
          </div>
          <Button disabled={busy} variant={data.auto_apply ? 'default' : 'primary'}
            onClick={() => void apply({ action: data.auto_apply ? 'auto_off' : 'auto_on' })}>
            {data.auto_apply ? '切换为仅观察' : '开启主动使用'}
          </Button>
        </div>
      )}
      {notice && <p role="status">{notice}</p>}
      {data.items.length === 0 ? (
        <p className="memory-empty-hint">{data.enabled ? '暂无日常偏好。像平时一样对话即可，新的记录会显示在这里。' : '偏好学习已关闭。'}</p>
      ) : (
        <ul className="preference-list">
          {data.items.map(item => {
            const disabled = item.state === 'disabled'
            const label = `${item.scope} · ${item.field}`
            return (
              <li key={item.id}>
                <div className="preference-summary">
                  <div>
                    <span>{label}</span>
                    <Badge tone={data.enabled && (item.source === 'declared' || data.auto_apply) && !item.auto_paused && item.state === 'active' ? 'success' : 'default'}>
                      {status(item, data)}
                    </Badge>
                  </div>
                  {!disabled && item.value && <strong>{item.value}</strong>}
                  <small>{basis(item)}</small>
                </div>
                <div className="preference-actions" role="group" aria-label={label}>
                  {disabled ? (
                    <Button size="sm" disabled={busy} onClick={() => void apply({ action: 'resume', item_id: item.id })}>允许重新学习</Button>
                  ) : <>
                    {data.enabled && item.source === 'inferred' && (
                      <Button size="sm" disabled={busy} onClick={() => void apply({
                        action: item.auto_paused ? 'allow_auto' : 'pause_auto', item_id: item.id,
                      })}>{item.auto_paused ? '允许使用' : '暂停使用'}</Button>
                    )}
                    <Button size="sm" disabled={busy} onClick={() => setConfirmation({ action: 'stop', item })}>停止学习</Button>
                    <Button size="sm" variant="ghost" disabled={busy} onClick={() => setConfirmation({ action: 'forget', item })}>忘记</Button>
                  </>}
                </div>
              </li>
            )
          })}
        </ul>
      )}
      {confirmation && <ConfirmDialog open busy={busy}
        title={stopping ? '停止学习这一项？' : '忘记这一项？'}
        message={<>将清除“{confirmation.item.scope} · {confirmation.item.field}”的偏好和学习记录，保留原对话。
          {stopping ? '只有你主动恢复后，才会重新学习。' : '今后遇到新的选择和纠正，仍可重新学习。'}</>}
        confirmLabel={stopping ? '清除并停止' : '确认忘记'}
        onCancel={() => setConfirmation(undefined)}
        onConfirm={() => void apply({ action: confirmation.action, item_id: confirmation.item.id })} />}
    </section>
  )
}

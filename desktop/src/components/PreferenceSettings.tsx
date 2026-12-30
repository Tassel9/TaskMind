import { useEffect, useState } from 'react'

import {
  changePreference, listPreferences, preferenceEvidence,
  type PreferenceChange, type PreferenceEvidence, type PreferenceHistory,
  type PreferenceItem, type PreferenceSnapshot,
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
  withdraw: '已撤回这条学习记录，原对话保留',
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
  | { action: 'withdraw'; item: PreferenceItem; event: PreferenceEvidence }

function describeEvent(event: PreferenceEvidence): string {
  const time = new Date(event.at * 1000).toLocaleString('zh-CN', { hour12: false })
  const kind = event.kind === 'correct' ? '纠正' : event.selected
    ? '选择第 ' + event.selected + ' 项（共 ' + event.option_count + ' 项）' : '选择'
  return [time, kind, event.value].join(' · ')
}

export default function PreferenceSettings(): React.JSX.Element {
  // 仅在打开本页时读取，离开时释放，避免个人偏好留在共享的查询、变更缓存中。
  const [data, setData] = useState<PreferenceSnapshot>()
  const [reload, setReload] = useState(0)
  const [busy, setBusy] = useState(false)
  const [confirmation, setConfirmation] = useState<Confirmation>()
  const [history, setHistory] = useState<PreferenceHistory>()
  const [managing, setManaging] = useState<string>()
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

  async function toggleHistory(id: string): Promise<void> {
    if (!data || busy || error) return
    setHistory(undefined)
    if (history?.item_id === id) return
    setBusy(true)
    setNotice('')
    try {
      const result = await preferenceEvidence(id, data.revision)
      if (result.revision !== data.revision || result.item_id !== id) throw new Error()
      setHistory(result)
    } catch {
      setData(undefined)
      setError('学习记录可能已更新，请重新加载后核对。')
    } finally {
      setBusy(false)
    }
  }

  async function apply(change: PreferenceChange): Promise<void> {
    if (!data || busy || error) return
    setBusy(true)
    setHistory(undefined)
    setNotice('')
    try {
      setData(await changePreference(change, data.revision))
      if (change.action !== 'pause_auto' && change.action !== 'allow_auto' && change.action !== 'withdraw') {
        setManaging(undefined)
      }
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
      <Button onClick={() => { setError(''); setManaging(undefined); setReload(n => n + 1) }}>重新加载</Button>
    </div>
  )
  if (!data) return <p role="status">正在读取日常偏好…</p>
  const stopping = confirmation?.action === 'stop'

  return (
    <section aria-label="日常偏好" className="preference-settings">
      <div className="section-heading">
        <div>
          <h2>从日常对话中学习</h2>
          <p>开启后，助手会采用你明确交代的长期偏好，并用当前模型分析日常选择和纠正。</p>
          {data.enabled && <p>关闭后暂停学习和使用，已有记录保留在本机。</p>}
        </div>
        <Button disabled={busy} variant={data.enabled ? 'default' : 'primary'}
          onClick={() => void apply({ action: data.enabled ? 'disable' : 'enable' })}>
          {data.enabled ? '关闭学习' : '开启学习'}
        </Button>
      </div>
      {data.enabled && (
        <div className="section-heading preference-mode">
          <div>
            <h3>推测的习惯 <Badge tone={data.auto_apply ? 'success' : 'default'}>
              {data.auto_apply ? '主动使用' : '仅观察'}
            </Badge></h3>
            <p>{data.auto_apply
              ? '建议和草稿会参考多次一致的选择，本次要求优先。'
              : '目前只记录选择和纠正。开启主动使用后，建议和草稿可以参考这些习惯。'}</p>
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
            const expanded = history?.item_id === item.id
            const open = managing === item.id
            const label = `${item.scope} · ${item.field}`
            return (
              <li key={item.id}>
                <div className="preference-row" role="group" aria-label={label}>
                  <div className="preference-summary">
                    <div>
                      <span>{label}</span>
                      <Badge tone={data.enabled && (item.source === 'declared' || data.auto_apply) && !item.auto_paused && item.state === 'active' ? 'success' : 'default'}>
                        {status(item, data)}
                      </Badge>
                    </div>
                    {!disabled && item.value && <strong>{item.value}</strong>}
                  </div>
                  <Button size="sm" variant="ghost" disabled={busy} aria-expanded={open}
                    aria-controls={open ? 'manage-' + item.id : undefined}
                    onClick={() => {
                      setHistory(undefined)
                      setManaging(open ? undefined : item.id)
                    }}>{open ? '收起' : '管理'}</Button>
                  {open && (
                    <div className="preference-actions" id={'manage-' + item.id}>
                      <small>{basis(item)}</small>
                      {disabled ? (
                        <Button size="sm" disabled={busy} onClick={() => void apply({ action: 'resume', item_id: item.id })}>允许重新学习</Button>
                      ) : <>
                        {item.source === 'inferred' && item.support > 0 && (
                          <Button size="sm" disabled={busy} aria-expanded={expanded}
                            onClick={() => void toggleHistory(item.id)}>
                            {expanded ? '收起记录' : '查看学习记录'}
                          </Button>
                        )}
                        {data.enabled && item.source === 'inferred' && (item.auto_paused || data.auto_apply && item.state === 'active') && (
                          <Button size="sm" disabled={busy} onClick={() => void apply({
                            action: item.auto_paused ? 'allow_auto' : 'pause_auto', item_id: item.id,
                          })}>{item.auto_paused ? '允许使用' : '暂停使用'}</Button>
                        )}
                        <Button size="sm" disabled={busy} onClick={() => setConfirmation({ action: 'stop', item })}>停止学习</Button>
                        <Button size="sm" variant="ghost" disabled={busy} onClick={() => setConfirmation({ action: 'forget', item })}>忘记</Button>
                      </>}
                    </div>
                  )}
                </div>
                {open && expanded && history && (
                  <div className="preference-history" role="region" aria-label="学习记录">
                    <p>最近四个独立决定参与判断。撤回误记后，系统会重新计算支持次数。</p>
                    {history.events.map(event => (
                      <div key={event.position}>
                        <span>{describeEvent(event)}</span>
                        <small>{event.supporting ? '支持当前取值' : event.position > 4 ? '较早记录' : '不同取值'}</small>
                        <Button size="sm" variant="ghost" disabled={busy}
                          onClick={() => setConfirmation({ action: 'withdraw', item, event })}>
                          撤回这条
                        </Button>
                      </div>
                    ))}
                  </div>
                )}
              </li>
            )
          })}
        </ul>
      )}
      {confirmation?.action === 'withdraw' ? (
        <ConfirmDialog open busy={busy} title="撤回这条学习记录？"
          message={<>将从“{confirmation.item.scope} · {confirmation.item.field}”中移除这次记录，保留原对话。
            <p>{describeEvent(confirmation.event)}</p></>}
          confirmLabel="确认撤回"
          onCancel={() => setConfirmation(undefined)}
          onConfirm={() => void apply({
            action: 'withdraw', item_id: confirmation.item.id, evidence_position: confirmation.event.position,
          })} />
      ) : confirmation && <ConfirmDialog open busy={busy}
        title={stopping ? '停止学习这一项？' : '忘记这一项？'}
        message={<>将清除“{confirmation.item.scope} · {confirmation.item.field}”的偏好和学习记录，保留原对话。
          {stopping ? '只有你主动恢复后，才会重新学习。' : '今后遇到新的选择和纠正，仍可重新学习。'}</>}
        confirmLabel={stopping ? '清除并停止' : '确认忘记'}
        onCancel={() => setConfirmation(undefined)}
        onConfirm={() => void apply({ action: confirmation.action, item_id: confirmation.item.id })} />}
    </section>
  )
}

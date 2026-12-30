import { useState } from 'react'

import { changePreference, type PreferenceUsage } from '../api/preferences'
import './PreferenceReceipt.css'

/** 附在最新一份非资料回复下方。查看、暂停和单次跳过均不重发原请求。 */
export default function PreferenceReceipt({ items, onSkip }: {
  items: PreferenceUsage[]
  onSkip?: () => void
}): React.JSX.Element {
  const [state, setState] = useState<'ready' | 'busy' | 'paused' | 'stale'>('ready')

  async function pause(item: PreferenceUsage): Promise<void> {
    if (state !== 'ready') return
    setState('busy')
    try {
      await changePreference({ action: 'pause_auto', item_id: item.id }, item.revision)
      setState('paused')
    } catch {
      setState('stale')
    }
  }

  if (state === 'paused') return <p className="preference-receipt" role="status">已暂停使用这项习惯。可在日常偏好中恢复。</p>
  if (state === 'stale') return <p className="preference-receipt" role="alert">无法确认更改，请在日常偏好中核对。</p>
  return (
    <details className="preference-receipt">
      <summary>{items.length === 1 ? `参考了你对${items[0].field}的偏好` : `参考了你的 ${items.length} 项习惯`} · 查看依据</summary>
      {items.map(item => (
        <div key={item.id} className="preference-usage">
          <span>{item.scope} · {item.field} · {item.value}</span>
          <span>来自 {item.support} 个独立任务</span>
          <button type="button" disabled={state === 'busy'} onClick={() => void pause(item)}>暂停使用</button>
        </div>
      ))}
      {onSkip && <button type="button" disabled={state === 'busy'} onClick={onSkip}>下条消息不用日常偏好</button>}
    </details>
  )
}

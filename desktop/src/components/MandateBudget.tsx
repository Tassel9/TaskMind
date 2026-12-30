import type { Budget, BudgetInput, Quota, SharedUsage } from '../api/mandates'

const priorities = ['低', '普通', '高']
const labels = { checks: '核对', rechecks: '重查', notifications: '提醒' }
const keys = Object.keys(labels) as (keyof Quota)[]
const defaults: BudgetInput = { priority: 1, checks: 64, rechecks: 16, notifications: 64 }

export function BudgetFields({ value, onChange, count = 1 }: {
  value?: BudgetInput; onChange: (next: BudgetInput) => void; count?: number
}): React.JSX.Element {
  const current = value ?? defaults
  return <details className="follow-details">
    <summary>优先级与累计上限 · {priorities[current.priority]}优先级 · 本次安排最多提醒 {Math.min(count, current.notifications)} 次</summary>
    <div className="follow-fields">
      <label>优先级<select value={current.priority}
        onChange={e => onChange({ ...current, priority: Number(e.target.value) })}>
        {priorities.map((name, index) => <option key={name} value={index}>{name}</option>)}
      </select></label>
      {keys.map(key => <label key={key}>{labels[key]}上限（次）
        <input required type="number" min={key === 'checks' ? 1 : 0} max={1000} value={current[key]}
          onChange={e => onChange({ ...current, [key]: Number(e.target.value) })} />
      </label>)}
    </div>
    <p>各次核对共用这些额度，改约和重启都保留已用次数。临近补查截止的事项优先。</p>
    {current.checks < count && <p role="status">核对额度少于约定次数，后续时点可能无法执行。</p>}
    {!current.notifications && <p role="status">提醒上限为 0，结果只记入跟进记录。</p>}
  </details>
}

export function Usage({ budget }: { budget?: Budget }): React.JSX.Element | null {
  if (!budget) return null
  const shared = budget.blocked?.startsWith('shared_')
  const key = budget.blocked?.replace(/^shared_/, '') as keyof Quota
  return <div>
    <p>{priorities[budget.priority]}优先级 · {keys.map(k =>
      labels[k] + ' ' + budget.used[k] + '/' + budget.limits[k]).join(' · ')}</p>
    {budget.blocked && <p role="status">{shared
      ? '本机共享' + labels[key] + '额度暂不可用，补查截止前仍可尝试。'
      : '本委托的' + labels[key] + '额度已用尽。'}</p>}
  </div>
}

export function SharedBudget({ data }: { data: SharedUsage }): React.JSX.Element {
  return <details className="follow-details">
    <summary>本机今日共享额度</summary>
      <p>按 UTC 日期 {data.day} 统计。剩余时间不超过 {data.urgent_seconds} 秒的委托可使用预留额度。</p>
      <div className="follow-fields">
        {keys.map(k => <div key={k}>
          <strong>{labels[k]} {data.used[k]} / {data.limits[k]}</strong>
          <p>其中临期预留 {data.reserved[k]} 次</p>
        </div>)}
      </div>
      <p>条件跟进不调用模型，本日模型调用 {data.used.model_calls} 次。</p>
  </details>
}

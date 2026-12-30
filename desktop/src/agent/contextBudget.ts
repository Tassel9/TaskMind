import type { AgentEvent } from '../api/types'

export const policies = {
  watermark: ['高低水位', '连续读文件时，尽量保留完整结果。超过高水位后回到基础额度。'],
  base: ['基础额度', '工具结果始终使用基础额度，优先整理较早的读取记录。'],
  dynamic: ['按需分配', '根据此次输入的剩余空间，在两个水位之间按需增加额度。'],
  ema: ['移动平均校准', '利用模型返回的实际用量，逐步校准新增内容的估算值。'],
  fixed: ['固定高水位', '符合连续读取条件时使用高水位，超出后按高水位裁剪。'],
  usage: ['上轮用量校准', '结合上次实际输入和本次新增内容判断剩余空间。'],
  growth: ['预留增长空间', '按最近三步中最大的输入增量预留空间。'],
  shared: ['共享空余额度', '将额外用量限制在记忆和技能尚未使用的额度内。'],
} as const

export type BudgetMode = keyof typeof policies

export interface BudgetSettings {
  mode: BudgetMode
  revision: number
  source: 'desktop' | 'environment' | 'default'
  trace: boolean
}

interface Allocation {
  mode: BudgetMode
  base: number
  effective: number
  reason: string
}

const reasons: Record<string, string> = {
  base: '按基础额度处理',
  no_signal: '未满足连续读取条件，沿用基础额度',
  headroom: '本轮剩余额度不足，沿用基础额度',
  field_preview: '在基础额度内保留指定字段',
  hard_limit: '接近上下文上限',
  above_high: '已超过高水位，回到基础额度',
  soft_limit: '已达到工作预算触发值',
  shared_limit: '记忆和技能的空余额度不足',
  within_base: '基础额度够用',
}

function allocation(value: unknown): value is Allocation {
  if (!value || typeof value !== 'object') return false
  const raw = value as Partial<Allocation>
  return typeof raw.mode === 'string' && Object.hasOwn(policies, raw.mode)
    && typeof raw.reason === 'string' && Number.isFinite(raw.base) && Number.isFinite(raw.effective)
}

/** Read the execution trace. The current settings may have changed since this run. */
export function budgetDetails(events: AgentEvent[], step: number) {
  const start = events.find(event => event.type === 'model_started' && event.step === step)
  const data = start?.tool_budget_allocation
  if (!start || !allocation(data)) return undefined
  const before = start.tool_result_tokens_before
  const after = start.tool_result_tokens_after
  const extra = before != null && before > data.base && before <= data.effective
  const reduced = before != null && after != null && before > after
  return {
    label: policies[data.mode][0],
    base: data.base,
    effective: data.effective,
    effect: extra ? '已使用额外额度' : (reasons[data.reason] ?? '未使用额外额度'),
    reduced: reduced ? before - after : 0,
  }
}

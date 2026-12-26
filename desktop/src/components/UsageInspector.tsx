/** Usage Inspector：展示 主模型 与 Post-Run 的完整 Provider 用量。 */

import type { ModelUsage, RunUsageSummary } from '../api/types'
import { formatTokens } from '../agent/turnPresentation'
import { EmptyState } from './ui'

function budgetLabel(state: string): string {
  const labels: Record<string, string> = {
    not_configured: '未设置', active: '正常', warning: '已预警', finalizing: '生成最终答复', exceeded: '已达上限', disabled: '未开启',
  }
  return labels[state] ?? state
}

const BUDGET_REASON: Record<string, string> = {
  tokens: 'Token 用量',
  model_calls: '模型调用次数',
  parent_reserve: '上级任务预留用量',
}

function optionalTokens(value: number | null | undefined): string {
  return value === null || value === undefined ? '暂无数据' : formatTokens(value)
}

function hasUsage(usage: ModelUsage): boolean {
  return usage.total_tokens > 0 || (usage.model_calls ?? 0) > 0
}

function PostRunRow({
  label,
  usage,
  status,
}: {
  label: string
  usage: ModelUsage
  status?: string
}): React.JSX.Element {
  return (
    <div className="usage-post-row">
      <span>{label}</span>
      <strong className="mono">{formatTokens(usage.total_tokens)}</strong>
      <small>{status ?? `${usage.model_calls ?? 0} 次调用`}</small>
    </div>
  )
}

export default function UsageInspector({
  summary,
}: {
  summary: RunUsageSummary | null | undefined
}): React.JSX.Element {
  if (!summary) {
    return <EmptyState title="暂无用量数据" hint="加载执行记录后可查看完整模型用量。" />
  }
  const main = summary.main_agent
  const budget = summary.execution_budget
  const unknown = budget?.unknown_requests ?? summary.run_budget_unknown_requests
  const cacheKnown = main.cached_input_tokens !== null
    && main.cached_input_tokens !== undefined

  return (
    <section className="usage-inspector">
      <div className="usage-heading">
        <div><h3>主模型</h3><span>{main.model_calls ?? 0} 次调用</span></div>
        <strong className="mono">输入 {formatTokens(main.input_tokens)}</strong>
      </div>
      <dl className="usage-main-grid">
        <div><dt>缓存命中</dt><dd>{optionalTokens(main.cached_input_tokens)}</dd></div>
        <div><dt>未命中</dt><dd>{optionalTokens(main.uncached_input_tokens)}</dd></div>
        <div><dt>输出</dt><dd>{formatTokens(main.output_tokens)}</dd></div>
        <div><dt>读取缓存</dt><dd>{optionalTokens(main.cache_read_input_tokens)}</dd></div>
        <div><dt>写入缓存</dt><dd>{optionalTokens(main.cache_write_input_tokens)}</dd></div>
        <div><dt>工具定义</dt><dd>≈{formatTokens(summary.tool_schema_tokens_estimated)}</dd></div>
      </dl>
      {!cacheKnown ? (
        <p className="usage-note">模型服务未返回缓存明细，未知值显示为「暂无数据」。</p>
      ) : null}
      <div className="usage-budget">
        <div className="usage-heading">
          <div><h3>{budget ? '执行链预算' : '本轮预算'}</h3><span>{budgetLabel(summary.run_budget_status)}</span></div>
          <strong className="mono">
            {formatTokens(budget?.chargeable_tokens ?? summary.main_agent_chargeable_tokens)} 计入预算
          </strong>
        </div>
        {budget ? (
          <p className="usage-note">
            执行链已占用 {budget.model_calls} 次调用，含摘要、委派和恢复。本轮用量单独统计。
          </p>
        ) : null}
        {unknown ? (
          <p className="usage-note">{unknown} 次请求的 Token 用量待确认，预算中已保留调用次数。</p>
        ) : null}
        <p className="usage-note">
          预警、收尾、上限<br />
          Token {summary.run_budget_warning_tokens === null ? '—' : formatTokens(summary.run_budget_warning_tokens)}
          {' → '}{summary.run_budget_finalization_tokens === null ? '—' : formatTokens(summary.run_budget_finalization_tokens)}
          {' → '}{summary.run_budget_hard_tokens === null ? '—' : formatTokens(summary.run_budget_hard_tokens)}
          <br />调用次数 {summary.run_budget_warning_model_calls ?? '—'}
          {' → '}{summary.run_budget_finalization_model_calls ?? '—'}
          {' → '}{summary.run_budget_hard_model_calls ?? '—'}
          {summary.run_budget_reason ? ` · 触发条件 ${BUDGET_REASON[summary.run_budget_reason] ?? summary.run_budget_reason}` : ''}
        </p>
      </div>
      <div className="usage-post-run">
        {summary.unattributed && hasUsage(summary.unattributed) ? (
          <PostRunRow label="来源待核实" usage={summary.unattributed} />
        ) : null}
        <PostRunRow
          label="上下文摘要"
          usage={summary.context_summary}
          status={
            summary.context_summary_status === 'unknown'
              ? '未确认'
              : summary.context_summary_status === 'not_run'
                ? '未执行'
                : `${summary.context_summary_provider ?? '—'} / ${summary.context_summary_model ?? '默认模型'} · ${Math.round(summary.context_summary_duration_ms)} ms`
          }
        />
        <PostRunRow
          label="记忆整理"
          usage={summary.memory_reflection}
          status={
            summary.memory_reflection_status === 'skipped'
              ? `已跳过 · ${summary.memory_reflection_skip_reason ?? '策略判断'}`
              : undefined
          }
        />
        <PostRunRow label="记忆维护" usage={summary.memory_maintenance} />
      </div>
      <div className="usage-total">
        <div><span>本轮模型总用量</span><small>{summary.provider_total.model_calls ?? 0} 次调用</small></div>
        <strong className="mono">{formatTokens(summary.provider_total.total_tokens)}</strong>
      </div>
      {!unknown && !(summary.unattributed && hasUsage(summary.unattributed))
        && !hasUsage(summary.context_summary) && !hasUsage(summary.memory_reflection) && !hasUsage(summary.memory_maintenance) ? (
        <p className="usage-note">本轮没有摘要和后台记忆开销。</p>
      ) : null}
    </section>
  )
}

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'

import { policies, type BudgetMode, type BudgetSettings } from '../agent/contextBudget'
import { rpcClient } from '../rpc'
import './ContextBudgetSettings.css'

const key = ['context-budget']
const source = { desktop: '本机设置', environment: '启动环境', default: '桌面默认' }

export default function ContextBudgetSettings() {
  const client = useQueryClient()
  const [draft, setDraft] = useState<{ mode: BudgetMode; revision: number }>()
  const query = useQuery({
    queryKey: key,
    queryFn: () => rpcClient.call<BudgetSettings>('contextBudget.get', {}),
    retry: false,
    gcTime: 0,
  })
  const save = useMutation({
    mutationFn: (input: { mode: BudgetMode; revision: number }) =>
      rpcClient.call<BudgetSettings>('contextBudget.update', {
        mode: input.mode, expected_revision: input.revision,
      }),
    onSuccess: result => {
      client.setQueryData(key, result)
      setDraft(undefined)
    },
    onError: () => {
      setDraft(undefined)
      void query.refetch()
    },
  })
  const current = query.data
  if (query.isError) {
    return <p role="alert">请在已连接的桌面主窗口打开上下文设置。 <button className="btn" onClick={() => void query.refetch()}>重试</button></p>
  }
  if (!current) return <p className="settings-loading" role="status">正在读取上下文设置…</p>
  const locked = current.source === 'environment'
  const mode = draft?.revision === current.revision ? draft.mode : current.mode
  function option(item: BudgetMode) {
    return <option key={item} value={item}>
      {policies[item][0]}{item === 'watermark' ? '（推荐）' : ''} · {item}
    </option>
  }

  return (
    <section className="settings-group context-budget-settings">
      <header className="settings-group__header">
        <div>
          <h3>工具结果预算</h3>
          <p>连续读取多份文件时，保留更早的内容有助于减少重复读取，也可能增加单次输入用量。</p>
        </div>
      </header>
      <dl className="settings-info-list">
        <div><dt>当前策略</dt><dd>{policies[current.mode][0]} · {current.mode}</dd></div>
        <div><dt>设置来源</dt><dd>{source[current.source]}</dd></div>
        <div><dt>分配记录</dt><dd>{current.trace ? '在运行详情的「上下文」中查看每步额度和裁剪量' : '启动环境已关闭分配记录'}</dd></div>
      </dl>
      <div className="context-budget-controls">
        <label htmlFor="context-budget-mode">分配策略</label>
        <select id="context-budget-mode" value={mode} disabled={locked || save.isPending}
          aria-describedby="context-budget-description" onChange={event => {
            setDraft({ mode: event.target.value as BudgetMode, revision: current.revision })
            save.reset()
          }}>
          <optgroup label="常用">
            {option('watermark')}{option('base')}{option('dynamic')}{option('ema')}
          </optgroup>
          <optgroup label="高级">
            {option('fixed')}{option('usage')}{option('growth')}{option('shared')}
          </optgroup>
        </select>
        <button type="button" className="btn" disabled={locked || mode === current.mode || save.isPending || query.isFetching}
          onClick={() => save.mutate({ mode, revision: current.revision })}>
          {save.isPending ? '正在保存…' : '保存策略'}
        </button>
      </div>
      <p id="context-budget-description">{policies[mode][1]}</p>
      {locked ? (
        <p>启动环境指定了 <code>CONTEXT_BUDGET_MODE</code>。移除该设置并重启 Host 后可在此更改。</p>
      ) : (
        <p role="status">{save.isSuccess && save.data.revision === current.revision ? '已保存。' : '保存后'}从下一次运行生效。进行中的任务沿用启动时的策略。</p>
      )}
      {save.isError && <p role="alert">保存失败，请核对最新策略后重试。</p>}
    </section>
  )
}

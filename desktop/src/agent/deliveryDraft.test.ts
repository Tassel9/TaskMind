import { describe, expect, it } from 'vitest'

import { prepareDelivery, suggestDelivery } from './deliveryDraft'

const goal = '请汇总sales.csv的amount列，按“合计=整数”格式在根目录新建report.md，不发布。'

describe('发送前核验草稿', () => {
  it.each([
    '请汇总 sales.csv 的 amount 列，生成 report.md，请勿发布。',
    '请汇总 sales.csv 的 amount 列，不发布，只生成 report.md。',
    '请汇总 sales.csv 的 amount 列，生成 report.md，禁止发布。',
    '请汇总 sales.csv 的 amount 列，生成 report.md，不对外发布。',
    '请汇总 sales.csv 的 amount 列，不要自动发布，只生成 report.md。',
    '请勿发布，只汇总 sales.csv 的 amount 列，生成 report.md。',
    'Sum column amount in sales.csv, create report.md and never publish it.',
  ])('预填明确禁止发布的要求 %s', (text) => {
    const { draft, prompt } = suggestDelivery(text)
    expect(prompt).toBe(true)
    expect(draft.publication).toBe('private')
    expect(prepareDelivery(draft)).toMatchObject({ path: 'report.md', publish: false })
  })

  it.each([
    '不发布，只生成 report.md。',
    '请勿发布，只生成 report.md。',
    '不对外发布，只生成 report.md。',
    '生成 report.md，不要自动发布。',
    '生成 report.md，不对外发布。',
  ])('单文件请求保留原文并预填不发布 %s', (text) => {
    const { draft, prompt } = suggestDelivery(text)
    expect(prompt).toBe(false)
    expect(prepareDelivery(draft)).toMatchObject({ path: 'report.md', publish: false })
  })

  it('不从文件名推断发布意图', () => {
    const { draft } = suggestDelivery('汇总 发布.csv 的金额列，生成 发布.md。')
    expect(draft.publication).toBe('any')
  })

  it('连写的输入和列名、禁止发布与新建都能预填', () => {
    const { draft, prompt } = suggestDelivery(goal)
    expect(prompt).toBe(true)
    expect(prepareDelivery(draft)).toEqual({
      path: 'report.md', create: true, require_write: true,
      publish: false, match_final: true, content_uncertain: false,
      csv_sum: { path: 'sales.csv', column: 'amount' },
    })
  })

  it('保留路径中的动词，开放式内容默认需要人工核实', () => {
    const { draft } = suggestDelivery('请汇总 数据/汇总明细.csv 中的销售情况，生成 “本期汇总报告.md”。')
    expect(draft.input).toBe('数据/汇总明细.csv')
    expect(prepareDelivery(draft)).toMatchObject({
      path: '本期汇总报告.md', publish: null, content_uncertain: true,
    })
    expect(prepareDelivery(draft)).not.toHaveProperty('csv_sum')
  })

  it('指定文本不带入 CSV 读取授权，保留空格及末尾换行', () => {
    const draft = suggestDelivery(goal).draft
    const request = prepareDelivery({ ...draft, check: 'exact', text: '  正文\n' })
    expect(request).toHaveProperty('exact_content', '  正文\n')
    expect(request).not.toHaveProperty('csv_sum')
  })

  it.each(['../s.csv', '/s.csv', 'C:\\s.csv', 'dir/.SSH/key.csv', '.aws/key.csv', '.venv/s.csv',
    '.env/s.csv', 'report.md', '.git/s.csv', 'dir/aux.csv', '.taskmind/s.csv'])('拦截无效或受保护输入 %s', (input) => {
    const draft = suggestDelivery(goal).draft
    expect(typeof prepareDelivery({ ...draft, input })).toBe('string')
  })

  it.each([' ', ' x', 'x ', '\t', 'a\nb', 'a'.repeat(129)])('拦截无效列名 %s', (column) => {
    const draft = suggestDelivery(goal).draft
    expect(typeof prepareDelivery({ ...draft, column })).toBe('string')
  })
})

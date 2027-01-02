import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import type { Artifact } from '../api/artifacts'
import type { AgentEvent, VerificationReport } from '../api/types'
import DeliveryEvidence from './DeliveryEvidence'
import LiveAgentTurn from './LiveAgentTurn'
import RunBadge from './RunBadge'
import RunStatusBar from './RunStatusBar'
import { buildActivityEntries } from './RunActivity'

const report: VerificationReport = {
  status: 'unsatisfied',
  path: 'reports/report.md',
  checks: [{ name: 'publication', status: 'unsatisfied', detail: '发布来源与要求不符' }],
  artifact_id: 'wrong-source',
  sha256: 'a'.repeat(64),
}

describe('交付核验', () => {
  it('旧运行没有核验报告时标注未启用核验', () => {
    const html = renderToStaticMarkup(<RunBadge status="completed" />)
    expect(html).toContain('未启用核验')
    expect(html).not.toContain('交付已核实')
  })

  it('文件和桌面核验分别展示，不可读控件保持待核实', () => {
    const html = renderToStaticMarkup(<DeliveryEvidence report={{
      ...report,
      status: 'unknown',
      checks: [
        { name: 'file', status: 'satisfied', detail: '已回读工作区文件' },
        { name: 'computer_type', status: 'unknown', detail: '无法确认目标控件身份' },
        { name: 'scope', status: 'unknown', detail: '其他内容需复核' },
      ],
    }} />)
    expect(html).toContain('输出文件')
    expect(html).toContain('已满足')
    expect(html).toContain('桌面输入')
    expect(html).toContain('人工复核')
    expect(html).toContain('交付待核实')
    expect(html).not.toContain('/artifacts/')
  })

  it('仅将符合要求的最终副本标为可下载，另报额外副本', () => {
    const html = renderToStaticMarkup(<DeliveryEvidence report={{
      ...report,
      status: 'satisfied',
      checks: [{ name: 'publication', status: 'satisfied', detail: '已核对来源' }],
      artifact_id: 'final-copy',
      extra_artifact_ids: ['wrong-source'],
    }} />)
    expect(html).toContain('交付已核实')
    expect(html).toContain('预览 reports/report.md')
    expect(html).toContain('保存已核实副本到工作区')
    expect(html).not.toContain('wrong-source')
    expect(html).toContain('另有 1 个')
    expect(html).toContain(report.sha256)
    expect(renderToStaticMarkup(<DeliveryEvidence />)).toBe('')
  })

  it('最终文件满足要求时，先前的任务凭证失效仍在卡片中展开', () => {
    const html = renderToStaticMarkup(<DeliveryEvidence report={{
      status: 'satisfied', path: 'report.md', checks: [], invalidated_task_ids: ['prior'],
    }} />)
    expect(html).toContain('<details open="">')
    expect(html).toContain('先前的任务核验已失效')
    expect(html).not.toContain('保存已核实副本')
  })

  it('按关联 ID 合并副本入口，其他同名记录单独显示，待核验的主副本不提供下载', () => {
    const artifacts = ['right', 'other'].map((id) => ({
      id, kind: 'file', title: '任务报告', filename: 'report.md', size_bytes: 32,
    } as Artifact))
    const full = renderToStaticMarkup(<DeliveryEvidence report={{
      ...report, status: 'satisfied', artifact_id: 'right',
    }} artifacts={artifacts} />)
    expect(full.match(/保存已核实副本到工作区/g)).toHaveLength(1)
    expect(full.match(/保存到工作区/g)).toHaveLength(1)
    expect(full).not.toContain('/artifacts/')
    const pending = renderToStaticMarkup(<DeliveryEvidence report={{
      ...report, status: 'unknown', artifact_id: 'right',
    }} artifacts={artifacts} />)
    expect(pending).not.toContain('保存已核实副本')
    expect(pending).not.toContain('预览 reports/report.md')
    expect(pending.match(/保存到工作区/g)).toHaveLength(1)
  })

  it('终态显示报告、核验回复和具体缺项，覆盖过期增量', () => {
    const event = {
      type: 'agent_completed', verification: report,
      message: { role: 'assistant', content: '未找到对应文件。' },
    } as AgentEvent
    const html = renderToStaticMarkup(
      <>
        <RunStatusBar title="结果" conversationSidebarOpen onToggleConversationSidebar={() => {}}
          runStatus="completed" activityOpen={false} onToggleActivity={() => {}} />
        <RunBadge status="completed" verification={report} />
        <LiveAgentTurn runId="run" step={1} events={[event]} streamText="任务已完成" />
        <DeliveryEvidence report={report} />
      </>,
    )
    expect(html).toContain('交付要求未满足')
    expect(html).toContain('未找到对应文件。')
    expect(html).toContain('发布来源与要求不符')
    expect(html).not.toContain('已完成')
    expect(html).not.toContain('/artifacts/')
    expect(buildActivityEntries([event])[0].state).toBe('failed')
  })

  it('达到步数上限时保留宿主确认的交付结果', () => {
    const event = {
      type: 'agent_failed', stop_reason: 'max_steps', verification: report,
      message: { role: 'assistant', content: '文件已写入，未找到对应的托管副本。' },
    } as AgentEvent
    const html = renderToStaticMarkup(
      <LiveAgentTurn runId="run" step={3} events={[event]} streamText="已经发布" />,
    )
    expect(html).toContain('本轮执行已暂停')
    expect(html).toContain('文件已写入，未找到对应的托管副本。')
    expect(html).not.toContain('已经发布')
  })
})

/** ResultCard：文件保留在桌面端，网页链接单独打开。 */

import { describe, expect, it } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'

import type { Artifact } from '../api/artifacts'
import ResultCard from './ResultCard'

const base: Artifact = {
  id: 'a'.repeat(32),
  kind: 'file',
  title: 'Market Report',
  description: 'Final result',
  filename: 'report.md',
  mime_type: 'text/markdown',
  size_bytes: 2048,
  sha256: 'hash',
  run_id: 'run-1',
  conversation_id: 'conv-1',
  task_id: null,
  source_url: null,
  created_at: '2026-08-20T00:00:00+00:00',
}

describe('ResultCard', () => {
  it('文件可预览或保存到工作区，不提供网页下载地址', () => {
    const html = renderToStaticMarkup(<ResultCard artifact={base} />)
    expect(html).toContain('Market Report')
    expect(html).toContain('report.md')
    expect(html).toContain('text/markdown')
    expect(html).toContain('保存到工作区')
    expect(html).toContain('预览 report.md')
    expect(html).not.toContain('href=')
    expect(html).not.toContain('storage_path')
    expect(html).not.toContain('打开链接')
  })

  it('url artifact：打开链接使用受控点击，不把 URL 复制成原生锚点', () => {
    const artifact: Artifact = {
      ...base,
      kind: 'url',
      filename: null,
      mime_type: null,
      source_url: 'https://example.com/result',
      size_bytes: 0,
    }
    const html = renderToStaticMarkup(<ResultCard artifact={artifact} />)
    expect(html).toContain('打开链接')
    expect(html).toContain('https://example.com/result')
    expect(html).not.toContain('target="_blank"')
    expect(html).not.toContain('保存到工作区')
  })
})

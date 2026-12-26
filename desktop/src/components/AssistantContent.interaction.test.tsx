// @vitest-environment happy-dom
import { cleanup, render, waitFor } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { AssistantContent } from './AssistantContent'

afterEach(cleanup)

it('流式代码先以纯文本呈现，终答再按语言加载高亮', async () => {
  const content = '```python\nprint("TaskMind")\n```'
  const view = render(<AssistantContent content={content} streaming />)
  expect(view.container.querySelector('.assistant-code')?.textContent).toContain('TaskMind')
  expect(view.container.querySelector('.shiki')).toBeNull()
  view.rerender(<AssistantContent content={content} streaming={false} />)
  await waitFor(() => expect(view.container.querySelector('.shiki')?.textContent).toContain('TaskMind'), { timeout: 4000 })
  view.rerender(<AssistantContent content="下一条回复" streaming />)
  expect(view.container.querySelector('.shiki')).toBeNull()
})

/**
 * Assistant 正文渲染：react-markdown + remark-gfm + Shiki。
 *  - react-markdown 默认转义原始 HTML（安全渲染），remark-gfm 提供表格 / 任务列表 / 删除线。
 *  - Shiki 使用 TextMate grammar，视觉接近 VS Code；走纯 JS 正则引擎，Electron/Vite 无需 WASM。
 *  - 同步渲染 + 客户端异步高亮：SSR / 测试环境代码块回退为纯文本 <pre><code>。
 */

import { Children, isValidElement, memo, useEffect, useState } from 'react'
import type { ReactElement, ReactNode } from 'react'
import ReactMarkdown from 'react-markdown'
import type { Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'
import type { HighlighterCore, LanguageRegistration } from 'shiki/core'

const THEME = 'github-light'

/** 支持高亮的语言子路径 bundle（shiki 按需加载 grammar），含常用别名。 */
const LANG_BUNDLES: Record<string, () => Promise<{ default: LanguageRegistration[] }>> = {
  typescript: () => import('@shikijs/langs/typescript'),
  ts: () => import('@shikijs/langs/typescript'),
  javascript: () => import('@shikijs/langs/javascript'),
  js: () => import('@shikijs/langs/javascript'),
  jsx: () => import('@shikijs/langs/jsx'),
  tsx: () => import('@shikijs/langs/tsx'),
  python: () => import('@shikijs/langs/python'),
  py: () => import('@shikijs/langs/python'),
  bash: () => import('@shikijs/langs/bash'),
  shell: () => import('@shikijs/langs/shellscript'),
  sh: () => import('@shikijs/langs/shellscript'),
  shellscript: () => import('@shikijs/langs/shellscript'),
  json: () => import('@shikijs/langs/json'),
  markdown: () => import('@shikijs/langs/markdown'),
  md: () => import('@shikijs/langs/markdown'),
  css: () => import('@shikijs/langs/css'),
  html: () => import('@shikijs/langs/html'),
  yaml: () => import('@shikijs/langs/yaml'),
  sql: () => import('@shikijs/langs/sql'),
  rust: () => import('@shikijs/langs/rust'),
  go: () => import('@shikijs/langs/go'),
}

let highlighterPromise: Promise<HighlighterCore> | null = null

function getHighlighter(): Promise<HighlighterCore> {
  if (!highlighterPromise) {
    highlighterPromise = Promise.all([
      import('shiki/core'),
      import('@shikijs/engine-javascript'),
      import('@shikijs/themes/github-light'),
    ]).then(([{ createHighlighterCore }, { createJavaScriptRegexEngine }, theme]) =>
      createHighlighterCore({ themes: [theme.default], engine: createJavaScriptRegexEngine() }),
    )
  }
  return highlighterPromise
}

/** Shiki 代码块：先渲染纯文本，挂载后异步替换为高亮 HTML。
streaming=true（正文仍在流式增长）时跳过高亮，只显示纯文本 <pre><code>；
完成后由父组件以 streaming=false 重新渲染，再走 debounce 高亮。 */
function CodeBlock({
  code,
  lang,
  streaming,
}: {
  code: string
  lang: string
  streaming: boolean
}): ReactElement {
  const [html, setHtml] = useState<string | null>(null)

  useEffect(() => {
    setHtml(null)
    if (streaming) return
    let cancelled = false
    const timer = window.setTimeout(async () => {
      try {
        const [highlighter, grammar] = await Promise.all([getHighlighter(), LANG_BUNDLES[lang]()])
        if (cancelled) return
        await highlighter.loadLanguage(grammar.default)
        if (!cancelled) setHtml(highlighter.codeToHtml(code, { lang, theme: THEME }))
      } catch {
        // 保留纯文本代码块。
      }
    }, 120)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [code, lang, streaming])

  if (html !== null) {
    return (
      <div
        className="assistant-code"
        dangerouslySetInnerHTML={{ __html: html }}
      />
    )
  }
  return (
    <pre className="assistant-code">
      <code>{code}</code>
    </pre>
  )
}

const createComponents = (streaming: boolean): Components => ({
  // 块级代码由 pre 检测 language-* 后交给 Shiki；无语言的块级代码保留默认 <pre>。
  pre({ children }) {
    const child = Children.toArray(children)[0]
    if (isValidElement<{ className?: string; children?: ReactNode }>(child)) {
      const match = /language-(\w+)/.exec(child.props.className ?? '')
      if (match && match[1]) {
        const lang = match[1]
        const text = String(child.props.children ?? '').replace(/\n$/, '')
        if (Object.hasOwn(LANG_BUNDLES, lang)) {
          return <CodeBlock code={text} lang={lang} streaming={streaming} />
        }
        return (
          <pre className="assistant-code">
            <code>{text}</code>
          </pre>
        )
      }
    }
    return <pre>{children}</pre>
  },
  code({ className, children }) {
    return <code className={className}>{children}</code>
  },
  a({ href, children }) {
    const external = href?.startsWith('http://') || href?.startsWith('https://')
    return (
      <a
        href={href}
        {...(external ? { target: '_blank', rel: 'noreferrer' } : {})}
      >
        {children}
      </a>
    )
  },
})

/** Assistant 消息正文。memo：content 引用未变时跳过整块 markdown 解析，
避免父组件因流式事件频繁重渲染导致正文每秒几十次全量解析。
streaming=true 时不执行 Shiki 代码高亮。 */
export const AssistantContent = memo(function AssistantContent({
  content,
  streaming = false,
}: {
  content: string
  streaming?: boolean
}): React.JSX.Element {
  return (
    <div className="message-assistant__body">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={createComponents(streaming)}
      >
        {content}
      </ReactMarkdown>
    </div>
  )
})

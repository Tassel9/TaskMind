import { useQuery } from '@tanstack/react-query'
import { FileText, X } from 'lucide-react'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { previewArtifact, type ArtifactPreview } from '../api/artifacts'

function Content({ data, source, name }: { data: ArtifactPreview; source: boolean; name: string }) {
  const [broken, setBroken] = useState(false)
  if (data.kind === 'too_large') {
    return <p className="artifact-note">文件超过 8 MiB，请保存到工作区后查看。</p>
  }
  if (data.kind === 'image' && !broken) {
    return <img className="artifact-image" alt={name} onError={() => setBroken(true)}
      src={'data:image/' + data.format + ';base64,' + data.data} />
  }
  if (!('text' in data)) {
    return <p className="artifact-note">暂时无法预览此文件，请保存到工作区后查看。</p>
  }
  if (!data.text) return <p className="artifact-note">文件为空</p>
  return <>
    {data.kind === 'markdown' && !source
      ? <article className="message-assistant__body">
        <ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml components={{
          // 文件中的图片和相对链接不能自行访问网络或导航主窗口。
          img: ({ alt }) => <span>{alt ? '[图片 · ' + alt + ']' : '[图片]'}</span>,
          a: ({ href, children }) => href && /^https?:\/\//i.test(href)
            ? <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>
            : <span>{children}</span>,
        }}>{data.text}</ReactMarkdown>
      </article>
      : <pre className="artifact-text">{data.text}</pre>}
    {data.truncated && <p className="artifact-note">已截取开头 16 万字，保存后可查看全文。</p>}
  </>
}

export function ArtifactPreviewPane({ id, name, root, onClose, saveButton }: {
  id: string
  name: string
  root: string
  onClose: () => void
  saveButton: ReactNode
}) {
  const [source, setSource] = useState(false)
  const closeButton = useRef<HTMLButtonElement>(null)
  const { data, error, isPending, refetch } = useQuery({
    queryKey: ['artifact-preview', root, id],
    queryFn: () => previewArtifact(id, root),
    retry: false,
    gcTime: 0,
    staleTime: Infinity,
  })
  useEffect(() => { closeButton.current?.focus({ preventScroll: true }) }, [])
  useEffect(() => {
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented ||
        document.querySelector('dialog[open], .command-palette-layer, [role=listbox]')) return
      event.preventDefault()
      onClose()
    }
    window.addEventListener('keydown', escape)
    return () => window.removeEventListener('keydown', escape)
  }, [onClose])

  return (
    <aside className="artifact-pane" aria-label="文件预览">
      <header>
        <button type="button" ref={closeButton} onClick={onClose} title="关闭预览 (Esc)" aria-label="关闭预览">
          <X size={17} aria-hidden />
        </button>
        <FileText size={16} aria-hidden />
        <strong title={name}>{name}</strong>
      </header>
      <div className="artifact-toolbar">
        {data?.kind === 'markdown' ? (
          <div role="group" aria-label="查看方式">
            <button type="button" aria-pressed={!source} onClick={() => setSource(false)}>预览</button>
            <button type="button" aria-pressed={source} onClick={() => setSource(true)}>源码</button>
          </div>
        ) : <span>{data?.kind === 'extracted' ? '提取的文字' : '文件预览'}</span>}
        {saveButton}
      </div>
      <div className="artifact-reader" tabIndex={0} key={String(source)}>
        {isPending ? <p className="artifact-note" role="status">正在加载预览…</p>
          : error ? <div role="alert" className="artifact-note">
            <p>{error.message}</p>
            <button type="button" className="btn btn-sm" onClick={() => void refetch()}>重试</button>
          </div> : <Content data={data} source={source} name={name} />}
      </div>
    </aside>
  )
}

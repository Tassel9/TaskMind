/** 统一 Artifact 交付卡片：Chat 结果区与 ArtifactsPage 可复用。 */

import type { ReactElement } from 'react'
import { PanelRightOpen } from 'lucide-react'
import type { Artifact } from '../api/artifacts'
import { SaveArtifact, useArtifactFiles } from './ArtifactLayout'
import { Icon } from './Icon'
import './ConversationTurn.css'

function formatBytes(bytes: number): string {
  if (!bytes) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

export interface ResultCardProps {
  artifact: Artifact
}

export default function ResultCard({ artifact }: ResultCardProps): ReactElement {
  const isFile = artifact.kind === 'file'
  const files = useArtifactFiles()
  const name = artifact.filename || artifact.title || '文件'

  const openUrl = (): void => {
    if (!artifact.source_url) return
    if (window.taskmind) {
      void window.taskmind.openExternal(artifact.source_url)
      return
    }
    window.open(artifact.source_url, '_blank', 'noopener,noreferrer')
  }

  const content = (
    <>
      <span className="result-card__heading">
        <span className="result-card__icon"><Icon name="file" size={18} /></span>
        <span>
          <span className="result-card__title">
            {artifact.title || artifact.filename || '交付物'}
          </span>
          <span className="result-card__filename mono">
            {artifact.filename || artifact.source_url || (isFile ? '文件' : '链接')}
          </span>
        </span>
      </span>
      {artifact.description && <span className="result-card__desc">{artifact.description}</span>}
      {isFile && <span className="result-card__meta">
        <span className="mono">{artifact.mime_type || '文件'}</span>
        <span>{formatBytes(artifact.size_bytes)}</span>
        <span className="result-card__preview"><PanelRightOpen size={13} aria-hidden />预览</span>
      </span>}
    </>
  )
  return (
    <div className="result-card" data-testid="result-card">
      {isFile ? (
        <button type="button" className="result-card__content" aria-label={'预览 ' + name}
          aria-expanded={files?.activeId === artifact.id}
          onClick={event => files?.open({ id: artifact.id, name }, event.currentTarget)}>
          {content}
        </button>
      ) : <div className="result-card__content">{content}</div>}
      <div className="result-card__actions">
        {isFile ? (
          <SaveArtifact id={artifact.id} />
        ) : (
          <button type="button" className="btn btn-ghost btn-sm" onClick={openUrl}>
            <Icon name="external" size={13} /> 打开链接
          </button>
        )}
      </div>
    </div>
  )
}

/** 二次确认对话框（危险 / 重要操作，如 cancel run、删除 automation）。 */

import { useEffect, useRef, type ReactElement, type ReactNode } from 'react'

import { Button } from './ui'

export interface ConfirmDialogProps {
  open: boolean
  title: string
  message?: ReactNode
  confirmLabel?: string
  cancelLabel?: string
  tone?: 'danger' | 'primary'
  busy?: boolean
  onConfirm: () => void
  onCancel: () => void
}

export function ConfirmDialog({
  open,
  title,
  message,
  confirmLabel = '确认',
  cancelLabel = '取消',
  tone = 'danger',
  busy = false,
  onConfirm,
  onCancel,
}: ConfirmDialogProps): ReactElement | null {
  const dialog = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const element = dialog.current
    if (!open || !element) return
    element.showModal()
    return () => element.close()
  }, [open])
  if (!open) return null
  return (
    <dialog className="dialog-overlay" ref={dialog} aria-label={title}
      onCancel={(event) => { event.preventDefault(); if (!busy) onCancel() }}>
      <div className="dialog">
        <h3 className="dialog__title">{title}</h3>
        {message ? <div className="dialog__message">{message}</div> : null}
        <div className="dialog__actions">
          <Button variant="ghost" size="sm" disabled={busy} onClick={onCancel}>
            {cancelLabel}
          </Button>
          <Button
            variant={tone === 'danger' ? 'danger' : 'primary'}
            size="sm"
            disabled={busy}
            onClick={onConfirm}
          >
            {confirmLabel}
          </Button>
        </div>
      </div>
    </dialog>
  )
}

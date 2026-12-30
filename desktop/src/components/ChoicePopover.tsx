import { useLayoutEffect, useRef, type ReactNode, type RefObject } from 'react'
import { createPortal } from 'react-dom'

import './Choices.css'

/** Anchor above the bottom composer or below the title bar, outside scroll clipping. */
export function ChoicePopover({ anchor, label, close, children, wide = false }: {
  anchor: RefObject<HTMLButtonElement>
  label: string
  close: () => void
  children: ReactNode
  wide?: boolean
}) {
  const panel = useRef<HTMLDivElement>(null)
  const dismiss = useRef(close)
  dismiss.current = close
  useLayoutEffect(() => {
    const element = panel.current
    const button = anchor.current
    if (!element || !button) return
    function position() {
      if (!element || !button) return
      const rect = button.getBoundingClientRect()
      const below = window.innerHeight - rect.bottom
      const flip = rect.top > below && below < element.scrollHeight + 18
      element.style.maxHeight = Math.max(80, (flip ? rect.top : below) - 18) + 'px'
      element.style.left = Math.max(10, Math.min(rect.left, window.innerWidth - element.offsetWidth - 10)) + 'px'
      element.style.top = flip ? 'auto' : rect.bottom + 6 + 'px'
      element.style.bottom = flip ? window.innerHeight - rect.top + 6 + 'px' : 'auto'
    }
    function outside(event: Event) {
      const node = event.target as Node
      if (!element?.contains(node) && !button?.contains(node)) dismiss.current()
    }
    function escape(event: KeyboardEvent) {
      if (event.key !== 'Escape') return
      event.preventDefault()
      event.stopPropagation()
      dismiss.current()
      button?.focus()
    }
    position()
    element.focus({ preventScroll: true })
    document.addEventListener('pointerdown', outside, true)
    document.addEventListener('focusin', outside, true)
    document.addEventListener('keydown', escape, true)
    window.addEventListener('resize', position)
    window.addEventListener('scroll', position, true)
    return () => {
      document.removeEventListener('pointerdown', outside, true)
      document.removeEventListener('focusin', outside, true)
      document.removeEventListener('keydown', escape, true)
      window.removeEventListener('resize', position)
      window.removeEventListener('scroll', position, true)
    }
  }, [anchor])
  return createPortal(
    <div className="tm-choices" data-wide={wide} ref={panel} tabIndex={-1} role="dialog" aria-label={label}>
      {children}
    </div>, document.body,
  )
}

import type { BrowserWindow, Input } from 'electron'

type EditInput = Pick<Input, 'type' | 'control' | 'meta' | 'alt' | 'shift' | 'isComposing' | 'key'>
const shortcuts = { a: 'selectAll', x: 'cut', c: 'copy', v: 'paste', z: 'undo', y: 'redo' } as const

/** 无菜单窗口仍支持标准编辑操作。输入法、Ctrl+Enter 及应用快捷键交给页面。 */
export function editingAction(input: EditInput) {
  if (input.type !== 'keyDown' || !input.control || input.meta || input.alt || input.isComposing) return
  const key = input.key.toLowerCase()
  if (input.shift) return key === 'z' ? 'redo' : key === 'v' ? 'pasteAndMatchStyle' : undefined
  if (Object.hasOwn(shortcuts, key)) return shortcuts[key as keyof typeof shortcuts]
}

export function attachEditingShortcuts(win: BrowserWindow): void {
  win.webContents.on('before-input-event', (event, input) => {
    const action = editingAction(input)
    if (action) {
      event.preventDefault()
      win.webContents[action]()
    }
  })
}

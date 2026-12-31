/// <reference types="vite/client" />

interface TaskMindDesktopApi {
  serverUrl?: string
  platform: string
  versions: {
    electron: string
    node: string
    chrome: string
  }
  openExternal: (url: string) => Promise<boolean>
  pickWorkspaceDirectory: () => Promise<string | null>
  openWorkspaceDirectory: (path: string) => Promise<boolean>
  pickWorkspaceFile?: (root: string) => Promise<string | null>
  showReminder?: (link: import('./api/mandates').ReminderLink) => Promise<boolean>
  onReminderClick?: (open: (link: import('./api/mandates').ReminderLink) => void) => () => void
  notify: (notification: {
    title: string
    body: string
    kind: 'approval' | 'run' | 'artifact'
  }) => void
  /** 独立浮动审批小窗的显隐（只有 Electron Main 能 show/hide 窗口）。 */
  setApprovalVisible: (visible: boolean) => void
  /** 独立浮动审批小窗的内容高度（Main 据此 resize 窗口）。 */
  setApprovalSize: (height: number) => void
}

interface Window {
  taskmind?: TaskMindDesktopApi
}

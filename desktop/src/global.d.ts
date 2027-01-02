/// <reference types="vite/client" />

interface TaskMindDesktopApi {
  governed?: {
    url: string
    login(url: string, username: string, password: string): Promise<{
      user_id: string
      username: string
      workspace_id: string
      is_admin: boolean
    }>
    logout(): Promise<void>
    rpc(method: string, params: Record<string, unknown>, workspace?: string): Promise<unknown>
    download(id: string, workspace?: string): Promise<boolean>
  }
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

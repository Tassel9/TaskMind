import { contextBridge, ipcRenderer } from 'electron'

export type DesktopNotificationKind = 'approval' | 'run' | 'artifact'

export interface DesktopNotification {
  title: string
  body: string
  kind: DesktopNotificationKind
}

// preload 只暴露真正需要的最小 Desktop API；业务 RPC 不经过 Electron Main。
// Renderer 通过 WS /rpc 与 localhost TaskMind Host 通信，媒体使用只读 HTTP transport。
const desktopApi = {
  platform: process.platform,
  versions: {
    electron: process.versions.electron,
    node: process.versions.node,
    chrome: process.versions.chrome,
  },
  openExternal: (url: string): Promise<boolean> =>
    ipcRenderer.invoke('taskmind:open-external', url) as Promise<boolean>,
  pickWorkspaceFile: (root: string): Promise<string | null> =>
    ipcRenderer.invoke('taskmind:pick-workspace-file', root) as Promise<string | null>,
  showReminder: (title: string, body: string): Promise<boolean> =>
    ipcRenderer.invoke('taskmind:show-reminder', title, body) as Promise<boolean>,
  notify: (notification: DesktopNotification): void => {
    ipcRenderer.send('taskmind:notify', notification)
  },
  setApprovalVisible: (visible: boolean): void => {
    ipcRenderer.send('taskmind:approval-set-visible', visible)
  },
  setApprovalSize: (height: number): void => {
    ipcRenderer.send('taskmind:approval-set-size', height)
  },
} as const

contextBridge.exposeInMainWorld('taskmind', desktopApi)

export type DesktopApi = typeof desktopApi

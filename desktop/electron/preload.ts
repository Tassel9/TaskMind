import { contextBridge, ipcRenderer } from 'electron'
import type { ReminderLink } from './reminder'

// Clicking a notification can recreate the main window before React is mounted.
let openReminder: ((link: ReminderLink) => void) | null = null
let pending: ReminderLink | null = null
ipcRenderer.on('taskmind:reminder-click', (_event, target: ReminderLink) => {
  if (openReminder) openReminder(target)
  else pending = target
})

export type DesktopNotificationKind = 'approval' | 'run' | 'artifact'

export interface DesktopNotification {
  title: string
  body: string
  kind: DesktopNotificationKind
}

// preload 只暴露真正需要的最小 Desktop API；业务 RPC 不经过 Electron Main。
// Renderer 通过 WS /rpc 与 localhost TaskMind Host 通信，媒体使用只读 HTTP transport。
const hostPort = process.argv.find(arg => /^--taskmind-host-port=\d{1,5}$/.test(arg))?.split('=')[1]
const desktopApi = {
  serverUrl: hostPort ? 'http://127.0.0.1:' + hostPort : undefined,
  platform: process.platform,
  versions: {
    electron: process.versions.electron,
    node: process.versions.node,
    chrome: process.versions.chrome,
  },
  openExternal: (url: string): Promise<boolean> =>
    ipcRenderer.invoke('taskmind:open-external', url) as Promise<boolean>,
  pickWorkspaceDirectory: (): Promise<string | null> =>
    ipcRenderer.invoke('taskmind:pick-workspace-directory') as Promise<string | null>,
  openWorkspaceDirectory: (directory: string): Promise<boolean> =>
    ipcRenderer.invoke('taskmind:open-workspace-directory', directory) as Promise<boolean>,
  pickWorkspaceFile: (root: string): Promise<string | null> =>
    ipcRenderer.invoke('taskmind:pick-workspace-file', root) as Promise<string | null>,
  showReminder: (link: ReminderLink): Promise<boolean> =>
    ipcRenderer.invoke('taskmind:show-reminder', link) as Promise<boolean>,
  onReminderClick: (open: (link: ReminderLink) => void) => {
    openReminder = open
    if (pending) {
      const link = pending
      pending = null
      open(link)
    }
    return () => { if (openReminder === open) openReminder = null }
  },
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

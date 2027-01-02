import { contextBridge, ipcRenderer } from 'electron'

// Sandboxed server windows receive no local workspace or approval controls.
async function invoke(action: string, ...args: unknown[]) {
  const response = await ipcRenderer.invoke('taskmind:governed', action, ...args)
  if (!response.ok) throw new Error(response.message)
  return response.value
}

const prefix = '--taskmind-server-url='
contextBridge.exposeInMainWorld('taskmind', {
  platform: process.platform,
  governed: {
    url: process.argv.find(arg => arg.startsWith(prefix))?.slice(prefix.length) ?? '',
    login: (url: string, username: string, password: string) =>
      invoke('login', url, username, password),
    logout: () => invoke('logout'),
    rpc: (method: string, params: Record<string, unknown>, workspace?: string) => invoke('rpc', method, params, workspace),
    download: (id: string, workspace?: string) => invoke('download', id, workspace),
  },
})

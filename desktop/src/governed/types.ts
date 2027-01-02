export type Bridge = NonNullable<TaskMindDesktopApi['governed']>
export type Account = Awaited<ReturnType<Bridge['login']>> & { origin: string }

export const statusText = {
  queued: '已排队',
  reserving: '确认设备授权中',
  waiting_device: '等待设备',
  running: '执行中',
  pending: '待审批',
  publishing: '已批准，发布中',
  completed: '已交付',
  denied: '已拒绝',
  failed: '执行失败',
  cancelled: '已取消',
  expired: '已过期',
  review: '待核实',
}

export interface Job {
  id: string
  title: string
  description: string
  status: keyof typeof statusText
  run_at: number
  created_at: number
  filename: string | null
  grant_id: string | null
  version: string
  draft: string | null
  artifact_id: string | null
  error: string | null
  expires_at: number | null
}

export interface Grant {
  grant_id: string
  device_name: string
  label: string
  expires_at: number
  state: string
}

export interface Draft {
  title: string
  description: string
  schedule: string
  file?: { filename: string; content: string }
  consent: boolean
  grantId: string
  // Keep this key for a manual retry if the server's reply was lost.
  submittedKey?: string
}

export const emptyDraft: Draft = {
  title: '', description: '', schedule: '', grantId: '', consent: false,
}

export function dateLabel(seconds: number): string {
  return new Date(seconds * 1000).toLocaleString('zh-CN', {
    month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
  })
}

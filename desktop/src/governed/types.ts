export type Bridge = NonNullable<TaskMindDesktopApi['governed']>
export type Account = Awaited<ReturnType<Bridge['login']>> & { origin: string }

export const statusText = {
  queued: '已排队',
  ready: '等待执行节点',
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
  user_id?: string
  worker_managed?: boolean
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
  operation?: 'read' | 'save'
  mode?: 'once' | 'until'
  version?: string
  artifact_id?: string | null
  job_id?: string | null
  deadline?: number | null
  denial?: string | null
  receipt?: { request_id: string; received_at: number; sha256: string; version: string } | null
}

export const roles = {
  owner: '所有者', admin: '管理员', runner: '执行者', approver: '审批人', viewer: '查看者',
}
export type Role = keyof typeof roles

export interface Team {
  workspace_id: string
  name: string
  organization_id: string
  organization: string
  role: Role
  quota: number
  used: number
}

export interface Member {
  user_id: string
  username: string
  role: Role
  expires_at?: number | null
  is_service: boolean
  disabled: boolean
}

export interface TeamLog {
  usage: { user_id: string; username: string; status: Job['status']; jobs: number; tokens: number }[]
  events: { created_at: number; action: string; actor: string; target: string; detail: string }[]
  quota: number
  used: number
}

export interface Cluster {
  workers: {
    id: string
    version: string
    state: 'online' | 'offline' | 'draining' | 'disabled'
    last_seen: number
    running: number
    capacity: number
  }[]
  external: boolean
  storage: string
  queued: number
  running: number
  review: number
  completed: number
}

export type Write = (method: string, params: Record<string, unknown>) => Promise<unknown>
export type Panel = 'tasks' | 'devices' | 'teams' | 'cluster'

export function grantsFor(grants: Grant[], operation: 'read' | 'save') {
  return grants.filter(g => g.state === 'available' && (g.operation ?? 'read') === operation)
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

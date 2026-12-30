import { rpcClient } from '../rpc'
import type { Observation, ProviderId } from './connections'
import type { TaskRef } from './dependencies'

export interface Review {
  role: 'owner' | 'attendee'
  review_at: string
  review_minutes: number
  draft_minutes: number
  request_cutoff: string | null
  request_minutes: number
  notice_minutes: number
}
export interface Schedule {
  timezone: string
  until: string
  due_at?: string
  review?: Review
}
export interface DeliveryPreview {
  target: TaskRef
  scope_id: string
  dependents: Array<TaskRef & { path: string }>
  items: Array<TaskRef & {
    path: string
    input_path: string | null
    input_version: string | null
    version: string
  }>
}

export type ReminderChannel = 'foreground' | 'system'
export interface ReminderLink {
  mandate_id: string
  version: number
}
export interface Mandate {
  id: string
  goal_id?: string | null
  budget?: Budget
  version: number
  grant_id: string
  provider: ProviderId | 'delivery'
  target?: TaskRef | null
  path?: string | null
  affected_task_ids?: string[] | null
  changed_task_ids?: string[] | null
  affected?: Array<{ task_id: string; path: string; input_path: string | null }> | null
  opened_at?: string | null
  handled_at?: string | null
  channel?: ReminderChannel | null
  acknowledged_at?: string | null
  dispatched_at?: string | null
  state: 'scheduled' | 'checking' | 'pending' | 'finished'
  delivery: 'none' | 'pending' | 'acknowledged' | 'unknown' | 'cancelled'
  due_at: string
  until: string
  timezone: string
  late: boolean
  observed_at: string | null
  status: Observation['status'] | null
  reason: string | null
  stop_reason: string | null
  timing: (Review & { source_due: string; decision_at: string; revision: number }) | null
}
export interface Reminder extends ReminderLink {
  notification_id: string
  title: string
  body: string
}
export const mandateKey = ['mandates'] as const
export interface Quota {
  checks: number
  rechecks: number
  notifications: number
}
export interface BudgetInput extends Quota { priority: number }
interface Counters extends Quota { model_calls: number }
export interface Budget {
  priority: number
  limits: Counters
  used: Counters
  blocked: string | null
}
export interface Goal {
  id: string
  grant_id: string
  label: string
  state: 'active' | 'finished'
  stop_reason: string | null
  stopped_at: string | null
  checks: Mandate[]
  history: Array<{ mandate_id: string; checked_at: string; status: Observation['status'] }>
  budget: Budget
}
export interface GoalInput {
  grant_id: string
  label: string
  timezone: string
  windows: { due_at: string; until: string }[]
  budget?: BudgetInput
}
export function createGoal(goal: GoalInput): Promise<{ goal: Goal }> {
  return rpcClient.call('mandate.createGoal', { ...goal, confirmed: true })
}
export function updateGoal(id: string, action: 'handled' | 'stop'): Promise<{ goal: Goal }> {
  return rpcClient.call('mandate.updateGoal', { goal_id: id, action, confirmed: true })
}
export interface SharedUsage {
  day: string; limits: Counters; used: Counters; reserved: Counters; urgent_seconds: number
}
export function listMandates(): Promise<{
  mandates: Mandate[]; goals?: Goal[]; budget?: SharedUsage; delivery_enabled: boolean
}> {
  return rpcClient.call('mandate.list', {})
}
export function createMandate(grant: string, schedule: Schedule, budget?: BudgetInput): Promise<{ mandate: Mandate }> {
  return rpcClient.call('mandate.create', { grant_id: grant, schedule, confirmed: true, ...(budget && { budget }) })
}
export function previewDelivery(target: TaskRef): Promise<{ preview: DeliveryPreview }> {
  return rpcClient.call('mandate.previewDelivery', { target })
}
export function createDelivery(preview: DeliveryPreview, approved: string[], schedule: Schedule, budget?: BudgetInput):
Promise<{ mandate: Mandate }> {
  return rpcClient.call('mandate.createDelivery', {
    target: preview.target, scope_id: preview.scope_id, approved_task_ids: approved,
    allow_mark: true, confirmed: true, schedule, ...(budget && { budget }),
  })
}
export function openMandate(link: ReminderLink): Promise<{ target: TaskRef | null }> {
  return rpcClient.call('mandate.open', { mandate_id: link.mandate_id, version: link.version })
}
export function updateMandate(row: Mandate, action: 'reschedule' | 'stop' | 'handled' | 'revoke', schedule?: Schedule):
Promise<{ mandate: Mandate }> {
  return rpcClient.call('mandate.update', {
    mandate_id: row.id, version: row.version, action, confirmed: true,
    ...(schedule ? { schedule } : {}),
  })
}
export async function pullReminders(): Promise<Reminder[]> {
  const data = await rpcClient.call<{ notifications: Reminder[] }>('mandate.pull', {})
  return data.notifications
}
export function acknowledgeReminder(id: string, channel?: ReminderChannel): Promise<{ ok: true }> {
  return rpcClient.call('mandate.ack', { notification_id: id, ...(channel ? { channel } : {}) })
}

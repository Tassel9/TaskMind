import { rpcClient } from '../rpc'
import type { Observation, ProviderId } from './connections'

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
export interface Mandate {
  id: string
  version: number
  grant_id: string
  provider: ProviderId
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
export interface Reminder {
  notification_id: string
  mandate_id: string
  title: string
  body: string
}
export const mandateKey = ['mandates'] as const
export async function listMandates(): Promise<Mandate[]> {
  const data = await rpcClient.call<{ mandates: Mandate[] }>('mandate.list', {})
  return data.mandates
}
export function createMandate(grant: string, schedule: Schedule): Promise<{ mandate: Mandate }> {
  return rpcClient.call('mandate.create', { grant_id: grant, schedule, confirmed: true })
}
export function updateMandate(row: Mandate, action: 'reschedule' | 'stop' | 'handled', schedule?: Schedule):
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
export function acknowledgeReminder(id: string): Promise<{ ok: true }> {
  return rpcClient.call('mandate.ack', { notification_id: id })
}

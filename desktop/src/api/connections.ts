/** 仅由设置页的显式操作调用。邮箱候选在选择器内短暂持有。 */
import { rpcClient } from '../rpc'

export type ProviderId = 'workspace' | 'gmail'

export interface ConnectionProvider {
  id: ProviderId
  name: string
  unavailable_reason: string | null
}

export interface Observation {
  status: 'satisfied' | 'unsatisfied' | 'unknown'
  reason: string
  observed_at: string
  source_at: string | null
  size_bytes: number | null
}

export interface Grant {
  id: string
  label: string
  expires_at: string
  background: boolean
  latest: Observation | null
}

export interface Connection {
  id: string
  provider: ProviderId
  account: string
  workspace_root?: string
  status: 'connected' | 'reauth' | 'cleanup_required' | 'unavailable'
  created_at: string
  last_checked_at: string | null
  grants: Grant[]
}

export interface ConnectionsOverview {
  providers: ConnectionProvider[]
  connections: Connection[]
}

export interface MailCandidate {
  selection_id: string
  title: string
  sender: string
  received_at: string
}

export type GrantInput = {
  connection_id: string
  expires_at: string
  background: boolean
} & ({ path: string; selection_id?: never } | { selection_id: string; path?: never })

export function listConnections(): Promise<ConnectionsOverview> {
  return rpcClient.call('connections.list', {})
}

export function startConnection(provider: ProviderId): Promise<{ connection_id: string }> {
  const params = { provider, confirmed: true }
  return provider === 'gmail'
    ? rpcClient.call('connections.start', params, { timeoutMs: 200_000 })
    : rpcClient.call('connections.start', params)
}

export function disconnectConnection(connectionId: string): Promise<{ ok: true }> {
  return rpcClient.call('connections.disconnect', { connection_id: connectionId, confirmed: true })
}

export function recentMail(connectionId: string): Promise<{ candidates: MailCandidate[] }> {
  return rpcClient.call('resources.recent', { connection_id: connectionId, confirmed: true })
}

export function clearRecentMail(connectionId: string): Promise<void> {
  return rpcClient.call('resources.clear', { connection_id: connectionId })
}

export function createGrant(input: GrantInput): Promise<{ grant_id: string }> {
  return rpcClient.call('grants.create', { ...input, confirmed: true })
}

export function revokeGrant(grantId: string): Promise<{ ok: true }> {
  return rpcClient.call('grants.revoke', { grant_id: grantId })
}

export function observeResource(grantId: string): Promise<Observation> {
  return rpcClient.call('resources.observe', { grant_id: grantId })
}

import { rpcClient } from '../rpc'

export type TeamMode = 'write' | 'compare'
export interface AgentJob {
  job_id: string
  parent_run_id: string
  session_id: string
  task: string
  status: 'queued' | 'running' | 'completed' | 'cancelled' | 'failed'
  background: boolean
  mode?: TeamMode
  role?: 'draft' | 'review'
  output: string | null
  error: string | null
}

export interface AgentSnapshot {
  enabled: boolean
  full: boolean
  source: 'desktop' | 'environment' | 'default'
  jobs: AgentJob[]
}

export function getAgents(id?: string, runId?: string): Promise<AgentSnapshot> {
  return rpcClient.call('subagent.list', id ? { conversation_id: id, parent_run_id: runId } : {})
}
export function configureAgents(enabled: boolean, full: boolean): Promise<AgentSnapshot> {
  return rpcClient.call('subagent.configure', { enabled, full })
}
export function cancelAgent(id: string, job: string): Promise<AgentSnapshot> {
  return rpcClient.call('subagent.cancel', { conversation_id: id, job_id: job })
}

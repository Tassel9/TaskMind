import { rpcClient } from '../rpc'
import { RpcMethods } from '../rpc/methods'

export interface PreferenceItem {
  id: string
  scope: string
  field: string
  value: string
  source: 'declared' | 'inferred'
  state: 'active' | 'observing' | 'paused' | 'disabled'
  support: number
  choices: number
  corrections: number
  revision: number
  auto_paused?: boolean
}

export type PreferenceUsage = Pick<PreferenceItem, 'id' | 'scope' | 'field' | 'value' | 'support' | 'revision'>

export interface PreferenceSnapshot {
  enabled: boolean
  revision: number
  auto_apply?: boolean
  items: PreferenceItem[]
}

export type PreferenceChange =
  | { action: 'enable' | 'disable' | 'auto_on' | 'auto_off' }
  | { action: 'forget' | 'stop' | 'resume' | 'pause_auto' | 'allow_auto'; item_id: string }

export function listPreferences(): Promise<PreferenceSnapshot> {
  return rpcClient.call(RpcMethods.preferenceList, {})
}

export function changePreference(change: PreferenceChange, expectedRevision: number): Promise<PreferenceSnapshot> {
  return rpcClient.call(RpcMethods.preferenceChange, { ...change, expected_revision: expectedRevision })
}

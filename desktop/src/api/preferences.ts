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

export interface PreferenceEvidence {
  position: number
  kind: 'choose' | 'correct'
  at: number
  value: string
  supporting: boolean
  selected?: number
  option_count?: number
}

export interface PreferenceHistory {
  item_id: string
  revision: number
  events: PreferenceEvidence[]
}

export type PreferenceChange =
  | { action: 'enable' | 'disable' | 'auto_on' | 'auto_off' }
  | { action: 'forget' | 'stop' | 'resume' | 'pause_auto' | 'allow_auto'; item_id: string }
  | { action: 'withdraw'; item_id: string; evidence_position: number }

export function preferenceEvidence(item: string, revision: number): Promise<PreferenceHistory> {
  return rpcClient.call(RpcMethods.preferenceEvidence, { item_id: item, expected_revision: revision })
}

export function listPreferences(): Promise<PreferenceSnapshot> {
  return rpcClient.call(RpcMethods.preferenceList, {})
}

export function changePreference(change: PreferenceChange, expectedRevision: number): Promise<PreferenceSnapshot> {
  return rpcClient.call(RpcMethods.preferenceChange, { ...change, expected_revision: expectedRevision })
}

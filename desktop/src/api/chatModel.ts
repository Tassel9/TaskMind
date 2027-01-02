import { rpcClient } from '../rpc'
import { RpcMethods } from '../rpc/methods'

export interface ChatModel {
  provider: string
  model: string
  reasoning_effort?: string
}

export interface ModelOption extends ChatModel {
  efforts: string[]
  local_state?: 'loaded' | 'stopped'
}

export interface ModelChoices {
  default: ChatModel
  options: ModelOption[]
  custom?: ModelOption
}

export function availableModels(selection?: ChatModel): Promise<ModelChoices> {
  return rpcClient.call(RpcMethods.modelSettingsOptions, selection
    ? { model: selection.model, provider: selection.provider } : {})
}

export function activateLocalModel(provider: string): Promise<ModelChoices> {
  return rpcClient.call(RpcMethods.modelSettingsActivateLocal, { provider }, { timeoutMs: 0 })
}

export const sameModel = (a: ChatModel, b: ChatModel) => a.model === b.model && a.provider === b.provider

// Keep provider credentials and endpoints in the Host. A new conversation
// inherits the explicit choice made on the new-task screen for this workspace.
export function modelKey(id: string | null, root: string): string {
  return 'taskmind.chat-model.' + (id || 'home.' + root)
}
export function readModel(key: string): ChatModel | undefined {
  try {
    const data = JSON.parse(localStorage.getItem(key) ?? 'null')
    if (typeof data?.provider !== 'string' || typeof data.model !== 'string') return
    return {
      provider: data.provider, model: data.model,
      ...(typeof data.reasoning_effort === 'string' ? { reasoning_effort: data.reasoning_effort } : {}),
    }
  } catch { return }
}
export function rememberModel(key: string, selection?: ChatModel) {
  try {
    if (selection) localStorage.setItem(key, JSON.stringify(selection))
    else localStorage.removeItem(key)
  } catch { /* Private storage can be unavailable. The in-memory choice still works. */ }
}

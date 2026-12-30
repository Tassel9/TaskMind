/** Run API：全部走共享 JSON-RPC WebSocket。 */

import { rpcClient } from '../rpc'
import { RpcMethods } from '../rpc/methods'
import type { ChatModel } from './chatModel'
import type {
  AgentEvent,
  AgentRunTrace,
  AgentResult,
  Run,
  RunUsageSummary,
} from './types'

export interface RunListQuery {
  conversationId?: string
  status?: string
  limit?: number
}

export async function listRuns(query: RunListQuery = {}): Promise<Run[]> {
  const params: Record<string, unknown> = {}
  if (query.conversationId) params.conversation_id = query.conversationId
  if (query.status) params.status = query.status
  params.limit = query.limit ?? 50
  const data = await rpcClient.call<{ runs: Run[] }>(RpcMethods.runList, params)
  return data.runs
}

export async function getRun(runId: string): Promise<Run> {
  const data = await rpcClient.call<{ run: Run }>(RpcMethods.runGet, {
    run_id: runId,
  })
  return data.run
}

export async function cancelRun(runId: string): Promise<Run> {
  const data = await rpcClient.call<{ run: Run }>(RpcMethods.runCancel, {
    run_id: runId,
  })
  return data.run
}

/** 暂停（中断）Run：保留 Checkpoint，可从断点恢复。 */
export async function interruptRun(runId: string): Promise<Run> {
  const data = await rpcClient.call<{ run: Run }>(RpcMethods.runInterrupt, {
    run_id: runId,
  })
  return data.run
}

export async function recoverRun(
  runId: string,
  selection?: ChatModel,
): Promise<{ recovered_from_run_id: string; run: Run; result: AgentResult | null }> {
  // Host 会等待后继运行完成并写回会话。与发送消息一样，长任务和审批等待不设固定超时。
  return rpcClient.call(RpcMethods.runRecover, {
    run_id: runId,
    ...(selection ? { model_selection: selection } : {}),
  }, { timeoutMs: 0 })
}

export async function getRunTrace(
  runId: string,
): Promise<{ run: AgentRunTrace; events: AgentEvent[]; usage: RunUsageSummary }> {
  return rpcClient.call(RpcMethods.traceGet, { run_id: runId })
}

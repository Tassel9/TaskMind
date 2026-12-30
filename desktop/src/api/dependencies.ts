import { rpcClient } from '../rpc'
import type { Task } from './types'

export type DependencyAction =
  | { op: 'grant'; source: Task }
  | { op: 'revoke'; grantId: string }
  | { op: 'review' }
  | { op: 'revise'; publish: boolean; path: string; exact?: string; observed?: string }

interface Response {
  task: Task
  observed_input_version?: string | null
}

export function taskRef(task: Task) {
  return {
    task_id: task.id,
    conversation_id: task.owner_conversation_id,
    expected_revision: task.revision,
  }
}

export type TaskRef = ReturnType<typeof taskRef>

export function changeDependency(task: Task, action: DependencyAction): Promise<Response> {
  const target = taskRef(task)
  const confirmed = true
  switch (action.op) {
    case 'grant':
      return rpcClient.call('task.dependencies.grant', {
        confirmed, consumer: target, producer: taskRef(action.source),
      })
    case 'revoke':
      return rpcClient.call('task.dependencies.revoke', {
        confirmed, consumer: target, grant_id: action.grantId,
      })
    case 'review':
      return rpcClient.call('task.dependencies.review', { confirmed, target })
    case 'revise':
      return rpcClient.call('task.dependencies.revise', {
        confirmed, target, path: action.path, publish: action.publish,
        ...(action.observed ? { expected_input_version: action.observed } : { exact_content: action.exact }),
      })
  }
}

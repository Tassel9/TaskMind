/** Artifact API：durable 用户交付物，业务查询全部走共享 JSON-RPC。 */

import { rpcClient } from '../rpc'
import { RpcMethods } from '../rpc/methods'

export type ArtifactKind = 'file' | 'url'

export interface Artifact {
  id: string
  kind: ArtifactKind
  title: string
  description: string | null
  filename: string | null
  mime_type: string | null
  size_bytes: number
  sha256: string | null
  run_id: string | null
  conversation_id: string | null
  task_id: string | null
  source_url: string | null
  created_at: string
}

export interface ArtifactListQuery {
  runId?: string
  conversationId?: string
  limit?: number
}

export async function listArtifacts(
  query: ArtifactListQuery = {},
): Promise<Artifact[]> {
  const params: Record<string, unknown> = { limit: query.limit ?? 50 }
  if (query.runId) params.run_id = query.runId
  if (query.conversationId) params.conversation_id = query.conversationId
  const data = await rpcClient.call<{ artifacts: Artifact[] }>(
    RpcMethods.artifactList,
    params,
  )
  return data.artifacts
}

export async function getArtifact(id: string): Promise<Artifact> {
  const data = await rpcClient.call<{ artifact: Artifact }>(
    RpcMethods.artifactGet,
    { id },
  )
  return data.artifact
}

export type ArtifactPreview =
  | { kind: 'markdown' | 'text' | 'extracted'; text: string; truncated: boolean }
  | { kind: 'image'; format: 'jpeg' | 'png' | 'gif' | 'webp' | 'bmp'; data: string }
  | { kind: 'too_large' | 'unsupported' }

export function previewArtifact(id: string, root: string): Promise<ArtifactPreview> {
  return rpcClient.call(RpcMethods.artifactPreview, { id, workspace_root: root })
}

export function saveArtifact(id: string, root: string): Promise<{ path: string; created: boolean }> {
  return rpcClient.call(RpcMethods.artifactSave, { id, workspace_root: root })
}

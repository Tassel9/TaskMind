import { createContext, useContext, useState, type Dispatch, type SetStateAction } from 'react'
import type { Drafts } from '../pages/useChatSubmission'

export interface Workspace {
  root: string
  default: string
  recent: string[]
  switchable: boolean
  live_switch?: boolean
  background?: string[]
}

export interface Scope {
  current: Workspace
  select: (path: string) => Promise<void>
}

// Keep context identities stable when the desktop refreshes a component module.
export const WorkspaceContext = createContext<Scope | null>(null)
export const useWorkspace = () => useContext(WorkspaceContext)
export type DraftState = [Drafts, Dispatch<SetStateAction<Drafts>>]
export const DraftContext = createContext<DraftState | null>(null)
export type ChatState = [string | null, Dispatch<SetStateAction<string | null>>]
export const ChatContext = createContext<ChatState | null>(null)

export function useWorkspaceDrafts(): DraftState {
  const fallback = useState<Drafts>({})
  return useContext(DraftContext) ?? fallback
}

export function useWorkspaceChat(): ChatState {
  const fallback = useState<string | null>(null)
  return useContext(ChatContext) ?? fallback
}

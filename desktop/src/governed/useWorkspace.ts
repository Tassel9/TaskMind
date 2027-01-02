import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import type { Action } from './JobDetail'
import { emptyDraft, type Account, type Bridge, type Draft, type Grant, type Job, type Team } from './types'

export interface Props {
  account: Account
  bridge: Bridge
  initialTeam?: Team
  notice: string
  switchSpace: (team?: Team, notice?: string) => void
  endSession: (expired: boolean) => void
  draft: Draft
  setDraft: (draft: Draft) => void
}

interface Page {
  events: { seq: number; job_id: string; created_at: number; status: string }[]
  cursor: number
  more: boolean
}

// Older private servers only have snapshots. Never downgrade a rejected team request.
async function optional<T>(request: Promise<unknown>): Promise<T | undefined> {
  try { return await request as T }
  catch (error) {
    if (!String(error).includes('服务器不支持此功能')) throw error
  }
}

// Retain no event payloads. Bound work per refresh so long histories cannot starve the UI.
async function catchUp(bridge: Bridge, cursor: number, current: () => boolean) {
  for (let n = 0; n < 5 && current(); n++) {
    const page = await optional<Page>(bridge.rpc('job.events', { after: cursor, limit: 200 }))
    if (!page) return { cursor, more: false }
    if (!Number.isSafeInteger(page.cursor) || page.cursor < cursor ||
        (page.more && page.cursor === cursor) || !Array.isArray(page.events)) throw new Error()
    cursor = page.cursor
    if (!page.more) return { cursor, more: false }
  }
  return { cursor, more: true }
}

type Connection = 'loading' | 'online' | 'offline'

export function useWorkspace({ bridge: client, initialTeam, switchSpace, endSession, setDraft, notice }: Props) {
  const [team, setTeam] = useState(initialTeam)
  const [teams, setTeams] = useState<Team[]>()
  const workspace = initialTeam?.workspace_id
  // Bind the header to the individual call. A late response cannot be retargeted.
  const bridge = useMemo<Bridge>(() => !workspace ? client : ({
    ...client,
    rpc: (method, params) => client.rpc(method, params, workspace),
    download: id => client.download(id, workspace),
  }), [client, workspace])
  const cursor = useRef(0)
  const backlog = useRef(false)
  const mounted = useRef(false)
  const [snapshot, setSnapshot] = useState(0)
  const [connection, setConnection] = useState<Connection>('loading')
  const [jobs, setJobs] = useState<Job[]>([])
  const [grants, setGrants] = useState<Grant[]>([])
  const [writer, setWriter] = useState<string>()
  const [selected, setSelected] = useState<string>()
  const [detail, setDetail] = useState<Job>()
  const [message, setMessage] = useState(notice)
  const [busy, setBusy] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const ending = useRef(endSession)
  ending.current = endSession
  const revision = useRef(0)
  const writing = useRef(false)
  const reading = useRef(false)
  const choice = useRef<string>()
  const decisions = useRef(new Map<string, string>())

  const expired = useCallback((error: unknown) => {
    if (!mounted.current) return true
    if (workspace && String(error).includes('团队访问已失效')) {
      ++revision.current
      switchSpace(undefined, '团队访问已失效，已返回私有工作区。')
      return true
    }
    if (!/登录已失效|会话已过期/.test(String(error))) return false
    ++revision.current
    ending.current(true)
    return true
  }, [workspace, switchSpace])

  const refresh = useCallback(async () => {
    if (writing.current || !mounted.current) return
    const turn = ++revision.current
    const id = choice.current
    reading.current = true
    setRefreshing(true)
    try {
      const [page, directory] = await Promise.all([
        catchUp(bridge, cursor.current, () => turn === revision.current),
        optional<{ teams: Team[] }>(client.rpc('team.list', {})),
      ])
      if (turn !== revision.current) return
      const active = directory?.teams.find(t => t.workspace_id === workspace)
      if (workspace && !active) {
        expired('团队访问已失效')
        return
      }
      setTeams(directory?.teams)
      setTeam(active)
      const [list, agents, devices, current] = await Promise.all([
        bridge.rpc('job.list', {}) as Promise<{ jobs: Job[] }>,
        bridge.rpc('agent.list', {}) as Promise<{ agents: { id: string; version: string }[] }>,
        workspace ? undefined : bridge.rpc('device.list', {}) as Promise<{ grants: Grant[] }>,
        id ? bridge.rpc('job.get', { job_id: id }) as Promise<{ job: Job }> : undefined,
      ])
      if (turn !== revision.current) return
      setWriter(agents.agents.find(a => a.id === 'writer')?.version)
      setGrants(devices?.grants ?? [])
      setJobs(list.jobs)
      setDetail(current?.job)
      // Commit only when the authoritative snapshots also succeeded.
      cursor.current = page.cursor
      backlog.current = page.more
      setSnapshot(n => n + 1)
      setConnection('online')
    } catch (error) {
      if (turn === revision.current && !expired(error)) setConnection('offline')
    } finally {
      if (turn === revision.current) {
        reading.current = false
        setRefreshing(false)
      }
    }
  }, [bridge, client, workspace, expired])

  useEffect(() => {
    mounted.current = true
    void refresh()
    const resume = () => {
      if (!reading.current && !document.hidden) void refresh()
    }
    const poll = window.setInterval(resume, 8000)
    window.addEventListener('online', resume)
    window.addEventListener('focus', resume)
    document.addEventListener('visibilitychange', resume)
    return () => {
      mounted.current = false
      ++revision.current
      window.clearInterval(poll)
      window.removeEventListener('online', resume)
      window.removeEventListener('focus', resume)
      document.removeEventListener('visibilitychange', resume)
    }
  }, [refresh])

  useEffect(() => {
    if (!backlog.current) return
    const timer = window.setTimeout(() => {
      if (!reading.current && !document.hidden) void refresh()
    }, 500)
    return () => window.clearTimeout(timer)
  }, [snapshot, refresh])

  function open(id?: string) {
    if (writing.current) return
    setSelected(id)
    choice.current = id
    setDetail(undefined)
    setMessage('')
    void refresh()
  }

  async function write(method: string, params: Record<string, unknown>) {
    if (writing.current || connection !== 'online') return
    const turn = ++revision.current
    writing.current = true
    setRefreshing(false)
    setBusy(true)
    setMessage('')
    try {
      if (method === 'download') {
        const saved = await bridge.download(String(params.id))
        if (turn === revision.current && saved) setMessage('交付物已保存。')
        return
      }
      const reply = await bridge.rpc(method, params)
      if (turn !== revision.current) return
      if (!method.startsWith('job.')) {
        setMessage(method === 'device.save' ? '已请求设备保存，请在设备授权中核对回执。'
          : method === 'team.transfer_job' ? '已移交任务。' : '操作已完成。')
        return reply
      }
      const { job } = reply as { job: Job }
      if (method === 'job.submit') setDraft(emptyDraft)
      choice.current = job.id
      setSelected(job.id)
      setDetail(job)
      setJobs(previous => [job, ...previous.filter(item => item.id !== job.id)])
    } catch (error) {
      if (turn !== revision.current || expired(error)) return
      const refused = String(error).includes('服务器拒绝了操作')
      if (method === 'download' && String(error).includes('保存失败')) {
        setMessage('保存失败，请选择可写目录中的新文件名。')
        return
      }
      if (!refused) setConnection('offline')
      setMessage(refused ? '服务器拒绝了操作，请刷新并核对权限、额度和当前状态。'
        : method === 'team.service_create'
        ? '无法确认服务身份是否创建。重新连接后请核对列表，撤销未能保存令牌的服务身份。'
        : '操作结果未确认。请重新连接并核对记录，系统不会自动重试。')
    } finally {
      if (turn === revision.current) {
        writing.current = false
        reading.current = false
        setBusy(false)
        void refresh()
      }
    }
  }

  function act(action: Action) {
    if (!detail) return
    const job_id = detail.id
    if (action === 'download' && detail.artifact_id) {
      return write('download', { id: detail.artifact_id })
    }
    if (action === 'cancel') return write('job.cancel', { job_id })
    const key = job_id + ':' + action
    if (!decisions.current.has(key)) decisions.current.set(key, crypto.randomUUID())
    return write('job.decide', { job_id, request_key: decisions.current.get(key), decision: action })
  }

  return {
    bridge, expired, connection, jobs, selected, detail, grants, writer, team, teams, snapshot,
    busy, refreshing, message, open, refresh, write, act,
  }
}

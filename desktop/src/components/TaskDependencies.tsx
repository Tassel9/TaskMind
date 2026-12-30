import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'

import { listConversations } from '../api/conversations'
import { changeDependency, taskRef, type DependencyAction, type TaskRef } from '../api/dependencies'
import { listMandates, mandateKey } from '../api/mandates'
import { getTask, listTasks } from '../api/tasks'
import type { Conversation, Task } from '../api/types'
import { toast } from '../stores/toasts'
import { DeliveryFollowup } from './ScheduleEditor'
import { Button } from './ui'
import './FollowUp.css'

const local = { networkMode: 'always', retry: false, gcTime: 0 } as const
const selectable = (t: Task) => t.status !== 'cancelled' && t.status !== 'failed'
const eligible = (t: Task) => t.status === 'completed' && !!t.verified_version && !t.review_required
const short = (id: string): string => id.slice(0, 10)

function FollowupButton({ task, busy }: { task: Task; busy: boolean }): React.JSX.Element | null {
  const [editing, setEditing] = useState(false)
  const list = useQuery({ ...local, queryKey: mandateKey, queryFn: listMandates })
  if (!list.data?.delivery_enabled || list.isError) return null
  return editing ? <DeliveryFollowup target={taskRef(task)} close={() => setEditing(false)} />
    : <div className="follow-actions">
        <Button size="sm" disabled={busy} onClick={() => setEditing(true)}>设置到点交付复核</Button>
        <span>到时检查这份交付和它引用的版本。</span>
      </div>
}

function Picker({ label, chats, conversation, setConversation, selected, setTask, tasks }: {
  label: string
  chats: Conversation[]
  conversation: string
  setConversation: (id: string) => void
  selected: string
  setTask: (id: string) => void
  tasks: Task[]
}): React.JSX.Element {
  return <div className="follow-fields">
    <label>{label}会话<select value={conversation} onChange={event => {
      setTask('')
      setConversation(event.target.value)
    }}>
      <option value="">选择会话</option>
      {conversation && !chats.some(c => c.id === conversation) &&
        <option value={conversation}>原会话 · {short(conversation)}</option>}
      {chats.map(c => <option key={c.id} value={c.id}>{c.title} · {short(c.id)}</option>)}
    </select></label>
    <label>{label}任务<select value={selected} onChange={event => setTask(event.target.value)}
      disabled={!conversation || !tasks.length}>
      <option value="">{conversation && !tasks.length ? '暂无可选任务' : '选择任务'}</option>
      {tasks.map(t => <option key={t.id} value={t.id}>{t.title} · 第 {t.revision} 版 · {short(t.id)}</option>)}
    </select></label>
  </div>
}

function Requirements({ task, observed, busy, submit }: {
  task: Task; observed?: string; busy: boolean; submit: (action: DependencyAction) => void
}): React.JSX.Element {
  const req = task.delivery?.requirement
  const [path, setPath] = useState(req?.path ?? '')
  const [text, setText] = useState(req?.exact_content ?? '')
  const [publish, setPublish] = useState(false)
  const csv = req?.csv_sum
  return <details className="follow-card">
    <summary>{csv ? '确认新的源表版本' : req ? '修订交付要求' : '指定交付文件'}</summary>
    <div className="follow-form">
      <label>工作区相对路径<input type="text" value={path} readOnly={!!req}
        onChange={e => setPath(e.target.value)} placeholder="周报/本周小结.md" /></label>
      {csv ? <p>{csv.path} · {csv.column} 列 · {observed ? '本次核对版本 ' + short(observed) : '请先点击上方的复核按钮。'}</p>
        : <label>确认交付的完整文稿<textarea rows={5} value={text} maxLength={100000}
            onChange={e => setText(e.target.value)} /></label>}
      <label className="follow-check"><input type="checkbox" checked={publish}
        disabled={req?.publish === false} onChange={e => setPublish(e.target.checked)} />
        允许本次发布为本机产物{req?.publish === false && '（原要求禁止发布）'}</label>
      <p>确认后将按新要求核验，关联的下游任务需要复核。回到原会话接受计划后，发送“继续”执行。</p>
      <Button variant="primary" disabled={busy || !path.trim() || (csv ? !observed : !text.trim())}
        onClick={() => submit({ op: 'revise', path, publish, ...(csv ? { observed } : { exact: text }) })}>
        确认更新要求
      </Button>
    </div>
  </details>
}

export default function TaskDependencies({ initial }: { initial?: TaskRef }): React.JSX.Element {
  const client = useQueryClient()
  const [targetChat, setTargetChat] = useState(initial?.conversation_id ?? '')
  const [sourceChat, setSourceChat] = useState('')
  const [targetId, setTargetId] = useState(initial?.task_id ?? '')
  const [sourceId, setSourceId] = useState('')
  const [inspection, setInspection] = useState<{ id: string; rev: number; version: string }>()
  const chats = useQuery({ ...local, queryKey: ['dependency-chats'], queryFn: () => listConversations(100) })
  const targets = useTasks(targetChat)
  const sources = useTasks(sourceChat)
  // Older tasks may fall outside the latest 100. Resolve the exact, reauthorized ID.
  const linked = initial && targetChat === initial.conversation_id && targetId === initial.task_id
  const older = useQuery({
    ...local, queryKey: ['dependency-tasks', targetChat, targetId],
    enabled: !!linked && targets.isSuccess && !targets.data.some(t => t.id === targetId),
    queryFn: () => getTask(targetId),
  })
  const available = targets.data?.filter(selectable) ?? []
  if (linked && older.data && older.data.id === targetId && older.data.owner_conversation_id === targetChat &&
      selectable(older.data) && !targets.data?.some(t => t.id === targetId)) available.unshift(older.data)
  const target = available.find(t => t.id === targetId && t.owner_conversation_id === targetChat)
  const source = sources.data?.find(t => t.id === sourceId && t.id !== targetId && eligible(t))
  const observed = inspection?.id === target?.id && inspection?.rev === target?.revision ? inspection?.version : undefined
  const update = useMutation({
    ...local,
    mutationFn: ({ task, action }: { task: Task; action: DependencyAction }) => changeDependency(task, action),
    onSuccess: ({ task, observed_input_version: version }, { action }) => {
      setInspection(version ? { id: task.id, rev: task.revision, version } : undefined)
      if (action.op === 'grant') setSourceId('')
      toast.info(task.review_required ? '任务需要重新核验，请确认最新要求。' :
        ({ grant: '已授权使用这一版结果。', revoke: '已撤销引用。', review: '复核结束。', revise: '已保存新的交付要求。' })[action.op])
    },
    onSettled: async () => {
      await Promise.all(['dependency-tasks', 'tasks', 'task'].map(key =>
        client.invalidateQueries({ queryKey: [key] })))
    },
  })
  const error = chats.error ?? targets.error ?? sources.error ?? older.error ?? update.error
  const submit = (action: DependencyAction) => {
    if (target && !update.isPending) update.mutate({ task: target, action })
  }
  return <div className="follow-up">
    <p>先选择要交付的任务，再指定它依赖的核验结果。授权仅关联所选版本，会话历史保持独立。</p>
    <div className="follow-card">
      <strong>交付任务</strong>
      <Picker label="交付" chats={chats.data ?? []} conversation={targetChat} setConversation={setTargetChat}
        selected={targetId} setTask={setTargetId} tasks={available} />
      {linked && target && target.revision !== initial.expected_revision &&
        <p role="status">原任务已有更新，请按当前版本重新确认。</p>}
      {linked && !target && targets.isSuccess && !older.isFetching && !older.isError &&
        <p role="status">原任务已不可用。</p>}
      {target && <>
        <div className="follow-actions">
          <span>{target.delivery?.requirement.path ?? '尚未指定交付文件'} ·
            {target.review_required ? ' 待复核' : target.verified_version ? ' 已核验 ' + short(target.verified_version) : ' 未核验'}</span>
          {target.delivery && <Button size="sm" disabled={update.isPending} onClick={() => submit({ op: 'review' })}>
            复核输入与交付
          </Button>}
        </div>
        {target.dependencies?.map(edge => <div className="follow-entry" key={edge.grant_id}>
          <div className="follow-actions">
            <span>来源任务 {short(edge.producer_id)} · 版本 {short(edge.version)}</span>
            {edge.revoked ? <span>已撤销</span> : <Button size="sm" disabled={update.isPending}
              onClick={() => submit({ op: 'revoke', grantId: edge.grant_id })}>撤销引用</Button>}
          </div>
        </div>)}
        {target.delivery && eligible(target) &&
          <FollowupButton key={'follow-' + target.id + target.revision} task={target} busy={update.isPending} />}
        <Requirements key={target.id + target.revision} task={target} observed={observed}
          busy={update.isPending} submit={submit} />
      </>}
    </div>
    {target?.delivery && <div className="follow-card">
      <strong>添加已核验的上游结果</strong>
      <Picker label="来源" chats={chats.data ?? []} conversation={sourceChat} setConversation={setSourceChat}
        selected={sourceId} setTask={setSourceId} tasks={sources.data?.filter(t => t.id !== targetId && eligible(t)) ?? []} />
      {source && <>
        <p>将 {source.delivery?.requirement.path} 的版本 {short(source.verified_version!)} 授权给「{target.title}」。
          上游换版或撤权后，受影响的交付将待复核。</p>
        <div><Button variant="primary" disabled={update.isPending}
          onClick={() => submit({ op: 'grant', source })}>确认引用此版本</Button></div>
      </>}
    </div>}
    {error && <p role="alert">{error.message}</p>}
  </div>
}

function useTasks(cid: string) {
  return useQuery({
    ...local, queryKey: ['dependency-tasks', cid], queryFn: () => listTasks(cid, 100), enabled: !!cid,
  })
}

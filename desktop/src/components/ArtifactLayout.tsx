import { useMutation } from '@tanstack/react-query'
import { Download, PanelRightOpen } from 'lucide-react'
import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import { saveArtifact } from '../api/artifacts'
import { toast, useToastsStore } from '../stores/toasts'
import { useWorkspace } from './workspaceContext'
import { ArtifactPreviewPane } from './ArtifactPreviewPane'
import './ArtifactLayout.css'

interface FileTarget {
  id: string
  name: string
}

const FilesContext = createContext<{
  activeId?: string
  saving?: string
  open: (file: FileTarget, trigger: HTMLElement) => void
  close: () => void
  save: (id: string) => void
} | null>(null)

export const useArtifactFiles = () => useContext(FilesContext)

function savedNotice(root: string, path: string, created: boolean) {
  const message = (created ? '已保存到工作区 · ' : '工作区已有相同文件 · ') + path
  const folder = path.split('/').slice(0, -1)
  const separator = root.includes('\\') ? '\\' : '/'
  const directory = [root.replace(/[\\/]$/, ''), ...folder].join(separator)
  useToastsStore.getState().push('success', message, {
    label: '打开文件夹',
    onMount: () => {},
    onClick: async () => {
      try {
        if (await window.taskmind?.openWorkspaceDirectory(directory)) return
      } catch { /* 文件夹可能已移走。 */ }
      toast.error('无法打开文件夹，请在工作区查看。')
    },
  })
}

export function ArtifactLayout({ scope, children }: { scope: string; children: ReactNode }) {
  const root = useWorkspace()?.current.root
  const [file, setFile] = useState<FileTarget>()
  const trigger = useRef<HTMLElement>()
  const save = useMutation({
    mutationFn: (file: { id: string; root: string }) => saveArtifact(file.id, file.root),
    retry: false,
  })
  useEffect(() => setFile(undefined), [scope, root])

  const close = useCallback(() => {
    setFile(undefined)
    trigger.current?.focus({ preventScroll: true })
  }, [])
  const desktopRequired = () => toast.info('请在 TaskMind 桌面主窗口预览或保存文件。')

  return (
    <FilesContext.Provider value={{
      activeId: file?.id,
      saving: save.isPending ? save.variables.id : undefined,
      open: (next, button) => {
        if (!root) return desktopRequired()
        trigger.current = button
        setFile(next)
      },
      close,
      save: id => {
        if (!root) return desktopRequired()
        if (save.isPending) return
        save.mutate({ id, root }, {
          onSuccess: result => savedNotice(root, result.path, result.created),
          onError: error => toast.error('保存失败 · ' + error.message),
        })
      },
    }}>
      <div className="artifact-layout" data-preview={!!file}>
        <div className="workspace-main">{children}</div>
        {file && root && <>
          <button type="button" className="artifact-shade" aria-label="收起预览" onClick={close} />
          <ArtifactPreviewPane key={file.id} id={file.id} name={file.name} root={root}
            onClose={close} saveButton={<SaveArtifact id={file.id} />} />
        </>}
      </div>
    </FilesContext.Provider>
  )
}

export function SaveArtifact({ id, verified }: { id: string; verified?: boolean }) {
  const files = useArtifactFiles()
  return (
    <button type="button" className="btn btn-ghost btn-sm artifact-save"
      title="将发布时的版本保存到当前工作区" disabled={!!files?.saving}
      onClick={() => files?.save(id)}>
      <Download size={15} aria-hidden />
      {files?.saving === id ? '正在保存…' : verified ? '保存已核实副本到工作区' : '保存到工作区'}
    </button>
  )
}

export function ArtifactActions({ id, name, verified }: FileTarget & { verified?: boolean }) {
  const files = useArtifactFiles()
  return <>
    <button type="button" className="btn btn-ghost btn-sm artifact-open"
      aria-expanded={files?.activeId === id} aria-label={'预览 ' + name}
      onClick={event => files?.open({ id, name }, event.currentTarget)}>
      <PanelRightOpen size={15} aria-hidden />预览
    </button>
    <SaveArtifact id={id} verified={verified} />
  </>
}

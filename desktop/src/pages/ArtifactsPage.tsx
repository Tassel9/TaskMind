import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect } from 'react'

import { listArtifacts } from '../api/artifacts'
import { listRuns } from '../api/runs'
import type { Run } from '../api/types'
import ArtifactList from '../components/ArtifactList'
import { EmptyState, ErrorState, LoadingState } from '../components/PageStates'
import { PageShell } from '../components/PageShell'
import { rpcClient } from '../rpc'

/** 最近交付物页面；Artifact 内容不进 Renderer，只展示公开 metadata。 */
export default function ArtifactsPage({ onOpenRun }: { onOpenRun?: (id: string) => void }): React.JSX.Element {
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: ['artifacts'],
    queryFn: () => listArtifacts({ limit: 100 }),
    refetchInterval: 5000,
  })

  // 复用执行历史列表，避免为每个文件单独请求一份轨迹。
  const runs = useQuery({
    queryKey: ['runs'],
    queryFn: () => listRuns({ limit: 100 }),
    enabled: Boolean(query.data?.length),
    refetchInterval: 5000,
  })

  useEffect(
    () => rpcClient.on('artifact.created', () => {
      void queryClient.invalidateQueries({ queryKey: ['artifacts'] })
      void queryClient.invalidateQueries({ queryKey: ['runs'] })
    }),
    [queryClient],
  )

  return (
    <ArtifactsView
      artifacts={query.data ?? []}
      runs={runs.isError ? [] : runs.data}
      onOpenRun={onOpenRun}
      pending={query.isPending}
      error={query.isError ? String(query.error) : null}
      onRetry={() => void query.refetch()}
    />
  )
}

export function ArtifactsView({
  artifacts,
  runs,
  onOpenRun,
  pending = false,
  error = null,
  onRetry,
}: {
  artifacts: Awaited<ReturnType<typeof listArtifacts>>
  runs?: Run[]
  onOpenRun?: (id: string) => void
  pending?: boolean
  error?: string | null
  onRetry?: () => void
}): React.JSX.Element {
  return (
    <PageShell
      title="交付物"
      subtitle="按日期查看已登记的文件与链接，打开对应执行可查阅核验明细。"
    >
      <div className="artifacts-page">
        {error ? (
          <ErrorState message={error} onRetry={onRetry} />
        ) : pending ? (
          <LoadingState label="正在加载交付物…" />
        ) : artifacts.length === 0 ? (
          <EmptyState
            title="暂无交付结果"
            hint="TaskMind 创建的文件和链接会显示在这里。"
            icon="artifacts"
          />
        ) : (
          <ArtifactList artifacts={artifacts} runs={runs} onOpenRun={onOpenRun} />
        )}
      </div>
    </PageShell>
  )
}

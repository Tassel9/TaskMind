import type { Run } from '../api/types'

/** 与 Host 的断点检查一致，后续执行失败或取消时允许再次尝试。 */
export function recoveryLinks(runs: readonly Run[]): Map<string, string> {
  const links = new Map<string, string>()
  for (const run of runs) {
    if (run.recovered_from_run_id && run.status !== 'failed' && run.status !== 'cancelled') {
      links.set(run.recovered_from_run_id, run.id)
    }
  }
  return links
}

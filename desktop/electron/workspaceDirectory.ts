import { realpath, stat } from 'node:fs/promises'
import path from 'node:path'

/** 拒绝 UNC、设备路径、URL、相对路径及 Windows 备用数据流。 */
export function isLocalAbsolute(value: string, windows = process.platform === 'win32'): boolean {
  if (!value || value.includes('\0') || /^[\\/]{2}/.test(value)) return false
  return windows
    ? /^[A-Za-z]:[\\/]/.test(value) && !value.slice(2).includes(':')
    : path.posix.isAbsolute(value)
}

/** 原生对话框和“打开目录”共用检查，解析链接后重新检查目标。 */
export async function workspaceDirectory(value: unknown): Promise<string | null> {
  if (typeof value !== 'string' || !isLocalAbsolute(value)) return null
  try {
    const resolved = await realpath(value)
    return isLocalAbsolute(resolved) && (await stat(resolved)).isDirectory() ? resolved : null
  } catch {
    return null
  }
}

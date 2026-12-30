/** 仅从主窗口显式读取所需字段，明文不进入共享查询缓存。 */
import { rpcClient } from '../rpc'
import { RpcMethods } from '../rpc/methods'

export const PROFILE_FIELDS = ['姓名', '称呼', '手机', '邮箱', '城市', '地址', '邮编', '单位', '职业', '学校'] as const
export type ProfileField = (typeof PROFILE_FIELDS)[number]
export type ProfileIndex = { revision: number; fields: ProfileField[] }
export type ProfileValues = Partial<Record<ProfileField, string>>

const limits: Record<ProfileField, number> = {
  姓名: 100, 称呼: 100, 手机: 40, 邮箱: 254, 城市: 100, 地址: 500, 邮编: 32, 单位: 200, 职业: 200, 学校: 200,
}

export function profileValueError(field: ProfileField, value: string): string | undefined {
  if (!value.trim()) return field + '不能为空。'
  if (/[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/u.test(value)) return field + '不能包含换行或控制字符。'
  if ([...value].length > limits[field]) return field + '最多可填 ' + limits[field] + ' 个字符。'
}

export function listProfile(): Promise<ProfileIndex> {
  return rpcClient.call(RpcMethods.profileList, {})
}

export function readProfile(fields: ProfileField[]): Promise<{ revision: number; values: ProfileValues }> {
  return rpcClient.call(RpcMethods.profileRead, { fields })
}

export function updateProfile(
  changes: Partial<Record<ProfileField, string | null>>,
  expectedRevision: number,
): Promise<ProfileIndex> {
  return rpcClient.call(RpcMethods.profileUpdate, { changes, expected_revision: expectedRevision })
}

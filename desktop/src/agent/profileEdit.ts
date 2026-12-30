import { PROFILE_FIELDS, type ProfileField } from '../api/profile'

export type ProfileEdit = Partial<Record<ProfileField, string | null>>

const aliases: Record<string, ProfileField> = {
  名字: '姓名', 昵称: '称呼', 手机号: '手机', 手机号码: '手机', 电话: '手机',
  联系电话: '手机', 电子邮箱: '邮箱', 邮箱地址: '邮箱', 所在城市: '城市', 常住城市: '城市',
  住址: '地址', 收货地址: '地址', 收件地址: '地址', 通讯地址: '地址',
  邮政编码: '邮编', 公司: '单位', 工作单位: '单位', 职位: '职业', 院校: '学校',
}

function field(raw: string): ProfileField | undefined {
  return PROFILE_FIELDS.find(key => key === raw) ??
    (Object.hasOwn(aliases, raw) ? aliases[raw] : undefined)
}

// A local edit is an explicit, standalone instruction. Ambiguous edits get
// a review prompt, never a silent write or an automatic send to the model.
export function profileEdit(content: string): ProfileEdit | null {
  const raw = content.trim().replace(/[。！!]$/, '').replace(/^(?:请|麻烦)(?:你)?/, '')
  const text = raw.replace(/^((?:我的|我叫|本人的).+?)[，,。]\s*(?:请)?(?:帮我)?记住(?:一下)?$/, '记住$1')
  const remove = /^(?:帮我)?(?:删除|忘掉|忘记|清除|移除)(?:我的|我保存的|本人的)/
  const save = /^(?:帮我)?(?:记住|记下|保存)(?:一下)?[，,：:\s]*/
  const correction = /^(?:把|将)?我的[\u3400-\u9fff]{2,6}\s*(?:改成|改为|更新为|换成)/
  const deleting = remove.test(text)
  if (!deleting && !save.test(text) && !correction.test(text)) return null
  const body = text.replace(remove, '').replace(save, '').replace(/^(?:把|将)我的/, '我的')
    .replace(/^我叫/, '姓名是').replace(/^我(?!的)/, '我的')
  const parts = body.split(deleting ? /[、，,；;\n]|和/ : /[，,；;\n]/)
  const changes: ProfileEdit = {}
  for (const part of parts) {
    const clause = part.trim().replace(/^(?:我的|本人的)/, '')
    const matched = deleting ? null : clause.match(
      /^([\u3400-\u9fff]{2,6}?)\s*(?:改成|改为|更新为|换成|是|为|[:：=])\s*(.+)$/,
    )
    const key = field(matched?.[1] ?? clause)
    if (!key || (!deleting && !matched)) {
      const first = parts[0].trim().replace(/^(?:我的|本人的)/, '')
      const known = [...PROFILE_FIELDS, ...Object.keys(aliases)].some(k => first.startsWith(k))
      return known ? {} : null
    }
    if (key in changes || /密码|口令|验证码|银行卡|身份证|[。！？]/.test(clause)) return {}
    changes[key] = deleting ? null : matched![2].trim()
  }
  return changes
}

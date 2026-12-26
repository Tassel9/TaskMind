import type { DeliveryRequirement } from '../api/types'

/** 只从用户刚输入的文本预填。建议不会自动转为读取授权。 */
export interface DeliveryDraft {
  output: string
  action: 'create' | 'write' | 'reuse'
  publication: 'publish' | 'private' | 'any'
  matchFinal: boolean
  check: 'review' | 'csv' | 'exact' | 'file'
  input: string
  column: string
  text: string
  extraReview: boolean
}

const OUTPUT = /新建|创建|生成|写入|写到|保存为|输出到|发布|\b(?:create|write|save|publish)\b/i
const PRIVATE = /(?:无需|禁止|严禁|勿|别|不(?:要|必|需要?|用|得|能|可|准|允许)?)\s*(?:(?:对外|自动|公开|直接|擅自|自行|立即|再)\s*)*发布|\b(?:do not|don['’]t|without|no|never)\s+publish(?:ing)?\b/i
const QUESTION = /[?？]|如何|怎么|举例|示例|假设|请解释|教程|\b(?:how|example|tutorial)\b/i
const FILE = /(?:^|[\s，。；、,;“‘"'(\x60])([\w\p{Script=Han}./\\-]{1,260}\.[a-zA-Z][a-zA-Z0-9]{0,11})(?!\w)/gu
// 仅拆分句首及目录后的连写动词，保留目录、引号及文件名中的“汇总”等字样。
const ACTION = /(?:^请?|(?<=根目录|工作区|[，,。；;]))(?:新建|创建|生成|写入|写到|保存为|输出到|发布|读取|汇总|分析|计算|合计|统计|求和|将|把)(?=[\w\p{Script=Han}.])/gu

export function suggestDelivery(content: string): { prompt: boolean; draft: DeliveryDraft } {
  const spaced = content.replace(ACTION, '$& ')
  const files = Array.from(new Set(Array.from(spaced.matchAll(FILE), (match) => match[1])))
  const sources = files.filter((name) => /\.csv$/i.test(name))
  const input = sources.length === 1 && files.length > 1 ? sources[0] : ''
  const output = files.length <= 2 ? files.filter((name) => name !== input).at(-1) ?? '' : ''
  const column = /(?:的|[\s“‘"'\x60])([\w\p{Script=Han}-]{1,128})["”’'\x60]?\s*列/u.exec(content)?.[1]
    ?? /\bcolumn\s+["'\x60]?([\w-]{1,128})/i.exec(content)?.[1] ?? ''
  const csv = input && /合计\s*=|求和|\bsum\b/i.test(content)
  const publish = /发布|\bpublish\b/i.test(spaced.replace(FILE, ' '))
  return {
    prompt: files.length >= 2 && OUTPUT.test(content) && !QUESTION.test(content)
      && !/不(?:要|必|用|需)?(?:新建|创建|写入|生成|保存)/.test(content),
    draft: {
      output,
      action: /新建|创建|\bcreate\b/i.test(content) ? 'create'
        : /^(?:请|please\s+)?(?:发布|publish\b)/i.test(content) ? 'reuse' : 'write',
      publication: PRIVATE.test(content) ? 'private' : publish ? 'publish' : 'any',
      matchFinal: true,
      check: csv ? 'csv' : 'review',
      input,
      column,
      text: '',
      extraReview: files.length > 2 || Boolean(csv && !/合计\s*=\s*整数/.test(content)),
    },
  }
}

function relativePath(raw: string): string {
  return raw.replaceAll('\\', '/')
}

function invalidPath(path: string): boolean {
  return !path || path !== path.trim() || /[<>:"|?*]/.test(path) || path.split('/').some((part) =>
    !part || /[. ]$/.test(part) || /^(?:\.git|\.taskmind|\.env(?:\..*)?)$/i.test(part)
    || /^(?:con|nul|aux|prn|com[1-9]|lpt[1-9])(?:\.|$)/i.test(part))
}

export function prepareDelivery(draft: DeliveryDraft): DeliveryRequirement | string {
  const path = relativePath(draft.output)
  if (invalidPath(path)) return '请填写工作区内的输出文件相对路径'
  const publish = draft.publication === 'any' ? null : draft.publication === 'publish'
  const requirement: DeliveryRequirement = {
    path,
    create: draft.action === 'create',
    require_write: draft.action !== 'reuse',
    publish,
    match_final: !publish || draft.matchFinal,
    content_uncertain: draft.check === 'review' ||
      ((draft.check === 'csv' || draft.check === 'exact') && draft.extraReview),
  }
  if (draft.check === 'csv') {
    const input = relativePath(draft.input)
    if (invalidPath(input) || !/[^/]\.csv$/i.test(input)
      || /(?:^|\/)\.(?:ssh|aws|venv)\//i.test(input)) return '请填写工作区内的 CSV 文件相对路径，避开受保护目录'
    if (input.toLowerCase() === path.toLowerCase()) return '输入和输出文件需要使用不同路径'
    if (!draft.column || draft.column !== draft.column.trim()
      || Array.from(draft.column).length > 128 || /[\p{C}\p{Z}]/u.test(draft.column.replaceAll(' ', ''))) {
      return '列名须为 1 至 128 个可打印字符，首尾不能有空格'
    }
    requirement.csv_sum = { path: input, column: draft.column }
  } else if (draft.check === 'exact') {
    requirement.exact_content = draft.text
  }
  return requirement
}

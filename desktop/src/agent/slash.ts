export type Capability = { kind: 'skill' | 'mcp'; name: string }

export function capabilityKey(item: Capability): string {
  return '/' + item.kind + ' ' + item.name
}

/** Keep the original message format through drafts, attachments, retries and the inbox.
 * In a draft the last space commits a name, so partial names are still editable. */
export function splitCapabilities(content: string, draft = false) {
  const items: Capability[] = []
  const prefix = /\s*\/(?:skill[ \t]+([a-z0-9]+(?:-[a-z0-9]+)*)|mcp[ \t]+(mcp__\w+__\w+))(?:\s|$)/y
  let offset = 0
  while (offset < content.length) {
    const match = prefix.exec(content)
    if (!match || (draft && !/\s$/.test(match[0])) || match[1]?.length > 64) break
    items.push(match[1] ? { kind: 'skill', name: match[1] } : { kind: 'mcp', name: match[2] })
    offset = prefix.lastIndex
  }
  return { items, text: content.slice(offset) }
}

export function withCapabilities(items: Capability[], text: string): string {
  return items.length ? items.map(capabilityKey).join(' ') + ' ' + text : text
}

export interface SlashToken {
  start: number
  end: number
  kind?: Capability['kind']
  query: string
}

/** Only the token ending at the caret participates. Leave URLs, ratios and paths alone. */
export function slashAt(text: string, caret: number): SlashToken | undefined {
  const match = /(?:^|[\s，。！？、；：（“「(,!?])(\/(?:(skill|mcp|技能|工具)(?:[ \t]+|[:：]|$))?([\p{L}\p{N}_.-]*))$/iu.exec(text.slice(0, caret))
  if (!match || /[\\/\p{L}\p{N}_.-]/u.test(text[caret] ?? '')) return
  const category = match[2]?.toLowerCase()
  const kind = category === '技能' || category === 'skill' ? 'skill'
    : category === '工具' || category === 'mcp' ? 'mcp' : undefined
  return { start: caret - match[1].length, end: caret, kind, query: match[3].toLowerCase() }
}

export function matchScore(query: string, names: string[], description: string): number {
  if (!query) return 0
  const lower = names.map(name => name.toLowerCase())
  if (lower.includes(query)) return 0
  if (lower.some(name => name.startsWith(query))) return 1
  if (lower.some(name => name.includes(query))) return 2
  return description.toLowerCase().includes(query) ? 3 : Infinity
}

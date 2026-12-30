import { Notification } from 'electron'

export interface ReminderLink {
  mandate_id: string
  version: number
}

/** Use a fixed lock-screen message. The renderer resolves details after a click. */
export function showReminder(value: unknown, open: (link: ReminderLink) => void): Promise<boolean> | false {
  if (!value || typeof value !== 'object') return false
  const { mandate_id, version } = value as Partial<ReminderLink>
  if (typeof mandate_id !== 'string' || !/^[a-f0-9]{32}$/.test(mandate_id) ||
      typeof version !== 'number' || !Number.isSafeInteger(version) || version < 1 ||
      !Notification.isSupported()) return false

  return new Promise<boolean>(resolve => {
    const notification = new Notification({
      title: 'TaskMind 跟进提醒',
      body: '有一项跟进需要查看，点击打开详情。',
    })
    const timer = setTimeout(() => resolve(false), 5000)
    notification.once('show', () => { clearTimeout(timer); resolve(true) })
    notification.once('failed', () => { clearTimeout(timer); resolve(false) })
    notification.once('click', () => open({ mandate_id, version }))
    notification.show()
  })
}

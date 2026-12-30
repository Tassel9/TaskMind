import {
  acknowledgeReminder, pullReminders, type Reminder, type ReminderChannel, type ReminderLink,
} from '../api/mandates'
import { useToastsStore } from '../stores/toasts'

type ShowReminder = (notice: Reminder) => Promise<boolean | ReminderChannel>

/** Reconnect retries receipts only. The Host has already fenced every returned notification. */
export async function deliverReminders(
  show: ShowReminder, outstanding: Set<string>, changed: () => void,
  channels = new Map<string, ReminderChannel>(),
): Promise<void> {
  const reminders = await pullReminders()
  for (const note of reminders) {
    if (outstanding.has(note.notification_id)) continue
    const result = await show(note)
    if (result) {
      outstanding.add(note.notification_id)
      if (result !== true) channels.set(note.notification_id, result)
    }
  }
  if (reminders.length) changed()
  for (const id of outstanding) {
    await acknowledgeReminder(id, channels.get(id))
    outstanding.delete(id)
    channels.delete(id)
    changed()
  }
}

const receipts = new Set<string>()
const channels = new Map<string, ReminderChannel>()
const recent = new Set<string>()
const activeWindow = () => document.visibilityState === 'visible' && document.hasFocus()

function foreground(message: string, onClick: () => void): Promise<boolean> {
  return new Promise(resolve => {
    // Wait for the action to mount in a visible window before issuing a receipt.
    const timer = window.setTimeout(() => resolve(false), 2000)
    useToastsStore.getState().push('info', message, {
      label: '查看跟进', onClick,
      onMount: () => {
        window.clearTimeout(timer)
        resolve(activeWindow())
      },
    })
  })
}

export function startMandateDelivery(changed: () => void, open: (link: ReminderLink) => void): () => void {
  const native = window.taskmind?.showReminder
  if (!native) return () => {}
  let stopped = false
  let timer: number | undefined
  const tick = async (): Promise<void> => {
    try {
      await deliverReminders(async note => {
        if (recent.has(note.notification_id)) return false
        recent.add(note.notification_id)
        if (recent.size > 500) recent.delete(recent.values().next().value!)
        const link = { mandate_id: note.mandate_id, version: note.version }
        if (activeWindow()) {
          return await foreground(note.body, () => open(link)) ? 'foreground' : false
        }
        return await native(link) ? 'system' : false
      }, receipts, changed, channels)
    } catch {
      // A dropped connection leaves the notice unknown. Never play it again here.
    } finally {
      if (!stopped) timer = window.setTimeout(tick, 4000)
    }
  }
  timer = window.setTimeout(tick, 0)
  return () => { stopped = true; window.clearTimeout(timer) }
}

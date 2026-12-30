import { acknowledgeReminder, pullReminders, type Reminder } from '../api/mandates'
import { toast } from '../stores/toasts'

type ShowReminder = (notice: Reminder) => Promise<boolean>

/** Reconnect retries receipts only. The Host has already fenced every returned notification. */
export async function deliverReminders(
  show: ShowReminder, outstanding: Set<string>, changed: () => void,
): Promise<void> {
  const reminders = await pullReminders()
  for (const note of reminders) {
    if (!outstanding.has(note.notification_id) && await show(note)) {
      outstanding.add(note.notification_id)
    }
  }
  if (reminders.length) changed()
  for (const id of outstanding) {
    await acknowledgeReminder(id)
    outstanding.delete(id)
    changed()
  }
}

const receipts = new Set<string>()

export function startMandateDelivery(changed: () => void): () => void {
  const native = window.taskmind?.showReminder
  if (!native) return () => {}
  let stopped = false
  let timer: number | undefined
  const tick = async (): Promise<void> => {
    try {
      await deliverReminders(async note => {
        if (document.visibilityState === 'visible') {
          toast.info(note.body)
          return true
        }
        return native(note.title, note.body)
      }, receipts, changed)
    } catch {
      // A dropped connection leaves the notice unknown. Never play it again here.
    } finally {
      if (!stopped) timer = window.setTimeout(tick, 4000)
    }
  }
  timer = window.setTimeout(tick, 0)
  return () => { stopped = true; window.clearTimeout(timer) }
}

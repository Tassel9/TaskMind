import { create } from 'zustand'
import type { InboxDelivery } from '../api/conversations'

const key = 'taskmind.busyEnter'

function initial(): InboxDelivery {
  try {
    return localStorage.getItem(key) === 'steer' ? 'steer' : 'followup'
  } catch {
    return 'followup'
  }
}

export const useBusyEnter = create<{
  primary: InboxDelivery
  select: (primary: InboxDelivery) => void
}>(set => ({
  primary: initial(),
  select: primary => {
    set({ primary })
    try {
      localStorage.setItem(key, primary)
    } catch {
      // 本地存储不可用时，当前窗口仍保留选择。
    }
  },
}))

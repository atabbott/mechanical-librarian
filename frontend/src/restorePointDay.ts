import { useEffect, useState } from 'react'

import { formatDate } from './dates'
import { timerDelay } from './providerThrottling'

// The day the server deletes the restore point, kept on one line; none once
// it has passed, since the next check deletes it (#2187). Settings' row and
// the upgrade notice say the same day.
export const keptUntil = (deletesAt: number | null, now: Date) =>
  deletesAt === null || deletesAt * 1000 <= now.getTime()
    ? null
    : formatDate(deletesAt, now).replaceAll(' ', ' ')

/** `keptUntil` for now, read again on the day, so a page left open drops a day that has passed. */
export const useKeptUntil = (deletesAt: number | null) => {
  const [deadline, setDeadline] = useState(0)
  useEffect(() => {
    if (deletesAt === null || deletesAt * 1000 <= Date.now()) return
    const timer = window.setTimeout(
      () => setDeadline((value) => value + 1),
      timerDelay(deletesAt * 1000, Date.now()),
    )
    return () => window.clearTimeout(timer)
  }, [deletesAt, deadline])
  return keptUntil(deletesAt, new Date())
}

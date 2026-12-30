import { useCallback, useContext, useEffect, useState } from 'react'
import { needsYou, nextNoticeAt, timerDelay } from '../providerThrottling'
import { usePreparation } from '../router'

import { SourceDetailsContext } from '../sourceDetailsContext'

export function SourceDetailsCue() {
  const { data } = usePreparation()
  const open = useContext(SourceDetailsContext)
  // React detaches the ref before removing the button, while focus is still
  // observable. A stable callback does not hand off focus on ordinary updates.
  const cueRef = useCallback((node: HTMLButtonElement | null) => {
    if (!node) return
    return () => {
      if (document.activeElement !== node) return
      const main = document.getElementById('main-content')
      ;(main?.querySelector<HTMLElement>('[data-route-focus]') ?? main)?.focus({
        preventScroll: true,
      })
    }
  }, [])
  const [clock, setClock] = useState(0)
  const now = new Date().getTime()
  const entries = data?.provider_throttling?.entries ?? []
  const due = nextNoticeAt(entries, now)
  useEffect(() => {
    if (!Number.isFinite(due)) return
    const timer = setTimeout(
      () => setClock((value) => value + 1),
      timerDelay(due, new Date().getTime()),
    )
    return () => clearTimeout(timer)
  }, [due, clock])
  const needing = entries.filter((entry) => needsYou(entry, now))
  if (!needing.length) return null
  const deferred = needing.reduce((sum, entry) => sum + entry.deferred, 0)
  const sources = new Set(needing.map((entry) => entry.adapter)).size
  return (
    <div className="library-source-cue">
      <button type="button" ref={cueRef} onClick={(event) => open(event.currentTarget)}>
        {deferred > 0
          ? `${deferred.toLocaleString('en-US')} ${deferred === 1 ? 'lookup' : 'lookups'} delayed`
          : sources === 1
            ? 'Source needs you'
            : 'Sources need you'}
        <span>View source details</span>
      </button>
    </div>
  )
}

// A read that has never answered goes back to pending when it is read again,
// and its error goes with it. When the page starts that read on its own, the
// failure and its Try again stay on screen until the read answers, so the
// button the owner may be on is not taken away (#2330).
import type { UseQueryResult } from '@tanstack/react-query'
import { useCallback, useState } from 'react'
import type { RefObject } from 'react'

/**
 * The failure to show for `query`, and what to call when the owner asks for
 * the read again: their own Try again shows the read's loading state.
 */
export const useStandingFailure = (
  query: Pick<UseQueryResult, 'error' | 'isPending' | 'errorUpdateCount'>,
) => {
  const [last, setLast] = useState(query.error)
  const [retriedAt, setRetriedAt] = useState(0)
  if (query.error && query.error !== last) setLast(query.error)
  const readAgain = query.isPending && query.errorUpdateCount > retriedAt
  return {
    failure: query.error ?? (readAgain ? last : null),
    retried: () => {
      setRetriedAt(query.errorUpdateCount)
    },
  }
}

/**
 * A ref for the failure's button. If the button goes while it has focus, as
 * when a read the owner did not ask for answers, focus moves to what `place`
 * finds rather than to the page.
 */
export const useRetryButton = (
  buttonRef: RefObject<HTMLButtonElement | null>,
  place: () => HTMLElement | null | undefined,
) => {
  const [find] = useState(() => place)
  return useCallback(
    (node: HTMLButtonElement | null) => {
      buttonRef.current = node
      return () => {
        // The button is still in the page here, so it still has its focus.
        if (node && document.activeElement === node) find()?.focus({ preventScroll: true })
        buttonRef.current = null
      }
    },
    [buttonRef, find],
  )
}

// The owner's press for the new questions that wait (ADR-0120 decision 16),
// in Activity's status and in Attention: what fits what is left goes out,
// once. Focus then moves to the heading the caller names; a failed press says
// so and stays.
import { Link } from '@tanstack/react-router'
import { useState } from 'react'

import { askUntilTheLimit, changeTheLimit, pressFailed, spendingKey } from '../reviewerSpending'
import { useReviewContext } from '../router'

export function AskUntilTheLimit({
  revision,
  focusAfter,
}: {
  revision: number
  focusAfter: () => void
}) {
  const { http, queryClient } = useReviewContext()
  const [pending, setPending] = useState(false)
  const [failure, setFailure] = useState(false)
  const press = () => {
    if (pending) return
    setPending(true)
    setFailure(false)
    http.askUntilTheLimit(revision).then(
      (saved) => {
        queryClient.setQueryData(spendingKey, saved)
        void queryClient.invalidateQueries({ queryKey: spendingKey })
        setPending(false)
        queueMicrotask(focusAfter)
      },
      () => {
        void queryClient.invalidateQueries({ queryKey: spendingKey })
        setPending(false)
        setFailure(true)
      },
    )
  }
  return (
    <>
      <button
        type="button"
        aria-disabled={pending}
        aria-busy={pending || undefined}
        onClick={press}
      >
        {askUntilTheLimit}
      </button>
      <Link to="/settings" search={{ group: 'reviewer' }}>
        {changeTheLimit}
      </Link>
      {failure ? <p role="alert">{pressFailed}</p> : null}
    </>
  )
}

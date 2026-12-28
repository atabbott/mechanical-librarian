// Settings → Reviewer's monthly limit (ADR-0120): the amount, the month's
// figure and, once the limit refused a question, where it stands. The words
// are in reviewerSpending.ts.
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'

import { ApiError } from '../api/http'
import type { ReviewHttp, ReviewerSpendingView } from '../api/http'
import {
  aboutTheFigure,
  amountHint,
  amountLabel,
  invalidAmount,
  keepLimitLabel,
  limitNotSaved,
  monthFigure,
  monthlyLimitHeading,
  monthlyLimitIntro,
  parsedAmount,
  raiseLine,
  reachedHeading,
  reachedParagraph,
  readLine,
  removalConfirmation,
  removeLimitLabel,
  saveLimitLabel,
  spendingKey,
  tooLargeLine,
  unconfirmedLine,
} from '../reviewerSpending'

/** Once the limit refused a question: the read so far, when and why, and the question too large. */
export function SpendingReachedLines({ view, now }: { view: ReviewerSpendingView; now: Date }) {
  const reached = view.reached
  const read = readLine(view)
  return (
    <>
      {read ? <p>{read}</p> : null}
      {reached ? (
        <>
          {reached.at !== null ? <p>{reachedParagraph(view, reached, now)}</p> : null}
          {tooLargeLine(view, reached) ? <p>{tooLargeLine(view, reached)}</p> : null}
        </>
      ) : null}
    </>
  )
}

export function MonthlyLimit({
  http,
  view,
  onDraft,
}: {
  http: ReviewHttp
  view: ReviewerSpendingView
  /** Whether a valid amount is being typed, so a model without a price says so. */
  onDraft: (drafting: boolean) => void
}) {
  const cache = useQueryClient()
  const [typed, setTyped] = useState(view.limit === null ? '' : String(view.limit))
  const [problem, setProblem] = useState<'invalid' | 'failed' | null>(null)
  // Removing the limit while questions wait asks first what it sends.
  const [confirming, setConfirming] = useState(false)
  const removeButton = useRef<HTMLButtonElement | null>(null)
  const amountField = useRef<HTMLInputElement | null>(null)
  // A saved limit is announced with the month's figure it gives.
  const [announced, setAnnounced] = useState('')
  const save = useMutation({
    mutationFn: (limit: number | null) =>
      http.setMonthlyLimit({ limit, expected_revision: view.revision }),
    retry: false,
    onSuccess: (saved) => {
      setProblem(null)
      setTyped(saved.limit === null ? '' : String(saved.limit))
      onDraft(false)
      cache.setQueryData(spendingKey, saved)
      setAnnounced(monthFigure(saved))
      // Remove limit is gone with the limit: the amount field takes focus.
      if (saved.limit === null) queueMicrotask(() => amountField.current?.focus())
    },
    onError: (error) => {
      // A bad amount keeps what was typed; anything else reads the limit again.
      setProblem(
        error instanceof ApiError && error.code === 'spending_invalid' ? 'invalid' : 'failed',
      )
      void cache.invalidateQueries({ queryKey: spendingKey })
    },
  })
  const busy = save.isPending
  const submit = (limit: number | null) => {
    if (!busy) save.mutate(limit)
  }
  const unconfirmed = unconfirmedLine(view)
  const raise = raiseLine(view, parsedAmount(typed))
  const removal = removalConfirmation(view)
  const keep = () => {
    setConfirming(false)
    queueMicrotask(() => removeButton.current?.focus())
  }
  return (
    <section aria-labelledby="reviewer-monthly-limit-heading">
      <h3 id="reviewer-monthly-limit-heading" className="settings-reviewer-heading">
        {monthlyLimitHeading}
      </h3>
      <div className="settings-field-row settings-reviewer-limit">
        <div>
          <p>{monthlyLimitIntro}</p>
          <p>{monthFigure(view)}</p>
          {unconfirmed ? <p>{unconfirmed}</p> : null}
          <p>{aboutTheFigure}</p>
          {view.reached && view.reached.at !== null ? <h4>{reachedHeading}</h4> : null}
          <SpendingReachedLines view={view} now={new Date()} />
        </div>
        <form
          className="settings-field-control"
          noValidate
          onSubmit={(event) => {
            event.preventDefault()
            const amount = parsedAmount(typed)
            if (amount === null) {
              setProblem('invalid')
              return
            }
            submit(amount)
          }}
        >
          <label htmlFor="reviewer-monthly-limit">{amountLabel}</label>
          <input
            ref={amountField}
            id="reviewer-monthly-limit"
            inputMode="numeric"
            autoComplete="off"
            value={typed}
            aria-invalid={problem === 'invalid' || undefined}
            aria-describedby={[
              'reviewer-monthly-limit-hint',
              ...(raise ? ['reviewer-monthly-limit-raise'] : []),
              ...(problem === 'invalid' ? ['reviewer-monthly-limit-error'] : []),
            ].join(' ')}
            onChange={(event) => {
              const value = event.currentTarget.value
              setTyped(value)
              setAnnounced('')
              onDraft(parsedAmount(value) !== null)
            }}
          />
          <small id="reviewer-monthly-limit-hint">{amountHint}</small>
          {raise ? <p id="reviewer-monthly-limit-raise">{raise}</p> : null}
          {problem === 'invalid' ? (
            <p className="settings-field-error" id="reviewer-monthly-limit-error" role="alert">
              {invalidAmount}
            </p>
          ) : null}
          <button type="submit" aria-disabled={busy || undefined} aria-busy={busy || undefined}>
            {saveLimitLabel}
          </button>
          {view.limit !== null && confirming && removal ? (
            <div
              role="group"
              className="settings-reviewer-removal"
              aria-labelledby="reviewer-monthly-limit-removal"
              onKeyDown={(event) => {
                if (event.key === 'Escape') keep()
              }}
            >
              <p id="reviewer-monthly-limit-removal">{removal}</p>
              <button
                type="button"
                autoFocus
                aria-disabled={busy || undefined}
                onClick={() => {
                  setConfirming(false)
                  submit(null)
                }}
              >
                {removeLimitLabel}
              </button>
              <button type="button" onClick={keep}>
                {keepLimitLabel}
              </button>
            </div>
          ) : view.limit !== null ? (
            <button
              ref={removeButton}
              type="button"
              aria-disabled={busy || undefined}
              onClick={() => (removal ? setConfirming(true) : submit(null))}
            >
              {removeLimitLabel}
            </button>
          ) : null}
          {problem === 'failed' ? <p role="alert">{limitNotSaved}</p> : null}
          <p className="sr-only" role="status">
            {announced}
          </p>
        </form>
      </div>
    </section>
  )
}

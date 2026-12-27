// Settings → Reviewer's monthly limit (ADR-0120): the amount, the month's
// figure and, once the limit refused a question, where it stands. The words
// are in reviewerSpending.ts.
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'

import { ApiError } from '../api/http'
import type { ReviewHttp, ReviewerSpendingView } from '../api/http'
import {
  aboutTheFigure,
  amountHint,
  amountLabel,
  invalidAmount,
  limitNotSaved,
  monthFigure,
  monthlyLimitHeading,
  monthlyLimitIntro,
  parsedAmount,
  reachedHeading,
  reachedParagraph,
  readLine,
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
  const save = useMutation({
    mutationFn: (limit: number | null) =>
      http.setMonthlyLimit({ limit, expected_revision: view.revision }),
    retry: false,
    onSuccess: (saved) => {
      setProblem(null)
      setTyped(saved.limit === null ? '' : String(saved.limit))
      onDraft(false)
      cache.setQueryData(spendingKey, saved)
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
            id="reviewer-monthly-limit"
            inputMode="numeric"
            autoComplete="off"
            value={typed}
            aria-invalid={problem === 'invalid' || undefined}
            aria-describedby={[
              'reviewer-monthly-limit-hint',
              ...(problem === 'invalid' ? ['reviewer-monthly-limit-error'] : []),
            ].join(' ')}
            onChange={(event) => {
              const value = event.currentTarget.value
              setTyped(value)
              onDraft(parsedAmount(value) !== null)
            }}
          />
          <small id="reviewer-monthly-limit-hint">{amountHint}</small>
          {problem === 'invalid' ? (
            <p className="settings-field-error" id="reviewer-monthly-limit-error" role="alert">
              {invalidAmount}
            </p>
          ) : null}
          <button type="submit" aria-disabled={busy || undefined} aria-busy={busy || undefined}>
            {saveLimitLabel}
          </button>
          {view.limit !== null ? (
            <button type="button" aria-disabled={busy || undefined} onClick={() => submit(null)}>
              {removeLimitLabel}
            </button>
          ) : null}
          {problem === 'failed' ? <p role="alert">{limitNotSaved}</p> : null}
        </form>
      </div>
    </section>
  )
}

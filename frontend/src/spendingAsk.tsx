// A cover or description model change while a monthly limit is set (ADR-0120
// decision 16, OWNER-2): a change whose estimate fits what is left saves with
// "ask" at once; one with no estimate saves as a read nobody confirmed; one
// that does not fit asks first in SpendingDialog.
import { useEffect, useRef, useState } from 'react'

import type { SpendingAnswer } from './api/http'
import { SpendingDialog } from './components/SpendingDialog'
import { clickFits, dialogBody, estimateFor, useReviewerSpending } from './reviewerSpending'
import type { SpendingEstimate } from './reviewerSpending'
import { useReviewContext } from './router'

type Save = (spending?: SpendingAnswer) => void
interface Asking {
  row: SpendingEstimate
  name: string
  save: Save
  opener: Element | null
}

export const useSpendingAsk = () => {
  const { http } = useReviewContext()
  const view = useReviewerSpending(http).data
  const [asking, setAsking] = useState<Asking | null>(null)
  // Focus goes back once the dialog has closed: while it is modal the page
  // behind is inert and cannot take it.
  const returnTo = useRef<Element | null>(null)
  useEffect(() => {
    if (asking !== null || !(returnTo.current instanceof HTMLElement)) return
    returnTo.current.focus()
    returnTo.current = null
  }, [asking])
  const ask = (
    task: string,
    engine: string,
    model: string,
    name: string,
    save: Save,
    tested: SpendingEstimate | null = null,
  ) => {
    if (task !== 'cover_observation' && task !== 'description_rewrite') return save()
    // A model tested but not yet chosen brings its own estimate.
    const row = estimateFor(view, task, engine, model) ?? tested ?? undefined
    if (view?.limit == null || row?.estimate == null) return save()
    if (clickFits(view, row)) return save('ask')
    setAsking({ row, name, save, opener: document.activeElement })
  }
  const dialog =
    asking === null || view === undefined ? null : (
      <SpendingDialog
        body={dialogBody(view, asking.row, asking.name)}
        onAnswer={(answer) => {
          returnTo.current = asking.opener
          setAsking(null)
          if (answer !== null) asking.save(answer)
        }}
      />
    )
  return { ask, dialog }
}

// Beside a cover or description model while a monthly limit is set: what its
// questions for every work would cost, from the spending view, or from the
// test of a model not yet chosen (ADR-0120 decision 15). It replaces the
// packaged example cost, which it would contradict and which shows without a
// limit.
import type { SpendingEstimate } from '../reviewerSpending'
import {
  estimateFor,
  modelEstimateLine,
  tasteEstimateLine,
  unpriced,
  useReviewerSpending,
} from '../reviewerSpending'
import { useReviewContext } from '../router'

export const ReviewerEstimate = ({
  task,
  engine,
  model,
  tested = null,
}: {
  task: 'cover_observation' | 'description_rewrite'
  engine: string
  model: string
  tested?: SpendingEstimate | null
}) => {
  const { http } = useReviewContext()
  const view = useReviewerSpending(http).data
  if (view?.limit == null) return null
  const row = estimateFor(view, task, engine, model) ?? tested ?? undefined
  // The saved model lists no price: its row says only that (`noPriceModel`).
  if (row?.estimate === null && unpriced(view, task)) return null
  return <p className="settings-reviewer-note">{modelEstimateLine(row)}</p>
}

// Beside the taste profile model, once one is chosen, lab or OpenRouter: one
// profile.
export const TasteEstimate = () => {
  const { http } = useReviewContext()
  const view = useReviewerSpending(http).data
  if (view?.limit == null) return null
  return <p className="settings-reviewer-note">{tasteEstimateLine(view)}</p>
}

// Beside a cover or description model while a monthly limit is set: what its
// questions for every work would cost, from the spending view (ADR-0120
// decision 15). It replaces the packaged example cost, which the estimate
// would contradict.
import {
  estimateFor,
  modelEstimateLine,
  tasteEstimateLines,
  useReviewerSpending,
} from '../reviewerSpending'
import { useReviewContext } from '../router'

export const ReviewerEstimate = ({
  task,
  engine,
  model,
}: {
  task: 'cover_observation' | 'description_rewrite'
  engine: string
  model: string
}) => {
  const { http } = useReviewContext()
  const view = useReviewerSpending(http).data
  if (view?.limit == null) return null
  return <p aria-live="polite">{modelEstimateLine(estimateFor(view, task, engine, model))}</p>
}

// Beside the taste models: one profile, and the suggestions due.
export const TasteEstimate = () => {
  const { http } = useReviewContext()
  const view = useReviewerSpending(http).data
  if (view?.limit == null) return null
  return (
    <>
      {tasteEstimateLines(view).map((line) => (
        <p key={line}>{line}</p>
      ))}
    </>
  )
}

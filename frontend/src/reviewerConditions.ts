// Activity's reviewer conditions in one place, apart from reviewerSpending.ts
// so that the book copy labels.ts reads from there never waits on the pause
// copy, which reads labels.ts.
import type { PreparationView, ReviewHttp } from './api/http'
import { activityLimitCopy, dailyLimitPill, useHoldingLimits } from './reviewerLimits'
import { activityPauseCopy } from './reviewerPauses'
import {
  reachedHeading,
  reachedParagraph,
  reachedPill,
  readLine,
  tooLargeHeading,
  tooLargeLine,
  useReviewerSpending,
} from './reviewerSpending'

/**
 * Activity's reviewer conditions: a paused service (#2279), then its limit
 * condition and pill, a task at its daily limit first (#2773), else the
 * monthly limit once it refused a question; no limit while writes are off,
 * which is the owner's to change.
 */
export const useReviewerConditions = (
  http: ReviewHttp,
  preparation: PreparationView | undefined,
  writesHeld: boolean,
) => {
  const holding = useHoldingLimits(preparation?.reviewer_limits ?? [])
  const spending = useReviewerSpending(http).data
  const now = new Date()
  const pause = activityPauseCopy(preparation?.reviewer_pauses ?? [], now)
  const daily = activityLimitCopy(holding, now)
  const reached = spending?.reached
  if (!writesHeld) return { pause, limit: null, limitPill: dailyLimitPill }
  if (daily !== null) return { pause, limit: daily, limitPill: dailyLimitPill }
  if (spending === undefined || reached === null || reached === undefined)
    return { pause, limit: null, limitPill: dailyLimitPill }
  if (reached.at === null) {
    const tooLarge = tooLargeLine(spending, reached)
    return {
      pause,
      limit: tooLarge === null ? null : { heading: tooLargeHeading, paragraph: tooLarge },
      limitPill: null,
    }
  }
  const paragraph = [
    readLine(spending),
    reachedParagraph(spending, reached, now),
    tooLargeLine(spending, reached),
  ]
    .filter(Boolean)
    .join(' ')
  return { pause, limit: { heading: reachedHeading, paragraph }, limitPill: reachedPill }
}

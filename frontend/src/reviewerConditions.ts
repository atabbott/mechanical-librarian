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
  leftOfLimit,
  readLine,
  shownWaiting,
  suggestionsHeld,
  suggestionsWaitingHeading,
  tooLargeHeading,
  tooLargeLine,
  useReviewerSpending,
  waitingHeading,
  waitingParagraph,
} from './reviewerSpending'

/**
 * Activity's reviewer conditions: a paused service (#2279), then its limit
 * condition and pill, a task at its daily limit first (#2773), else the
 * monthly limit once it refused a question, then the new questions that wait
 * for the owner's press (decision 16), whose `ask` is the revision it answers.
 * A daily limit is not said while writes are off, which is the owner's to
 * change; the monthly limit is, as it holds questions either way.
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
  if (writesHeld && daily !== null) return { pause, limit: daily, limitPill: dailyLimitPill }
  if (spending === undefined) return { pause, limit: null, limitPill: dailyLimitPill }
  const waiting = shownWaiting(spending)
  if (waiting !== null && (reached?.at ?? null) === null) {
    const limit = {
      heading: waitingHeading(waiting),
      paragraph: waitingParagraph(spending, waiting),
      ask: spending.revision,
    }
    // A group that does not fit waits for the owner (ADR-0120 decision 19).
    return { pause, limit, limitPill: 'Action needed' }
  }
  if (waiting === null && suggestionsHeld(spending) && (reached?.at ?? null) === null) {
    const limit = {
      heading: suggestionsWaitingHeading,
      paragraph: leftOfLimit(spending),
      ask: spending.revision,
    }
    return { pause, limit, limitPill: 'Action needed' }
  }
  if (reached === null || reached === undefined)
    return { pause, limit: null, limitPill: dailyLimitPill }
  if (reached.at === null) {
    const tooLarge = tooLargeLine(spending, reached)
    return {
      pause,
      limit:
        tooLarge === null
          ? null
          : { heading: tooLargeHeading, paragraph: tooLarge, settings: true as const },
      // Only the owner's higher limit asks it.
      limitPill: 'Action needed',
    }
  }
  const paragraph = [
    readLine(spending),
    reachedParagraph(spending, reached, now),
    tooLargeLine(spending, reached),
  ]
    .filter(Boolean)
    .join(' ')
  return {
    pause,
    limit: { heading: reachedHeading, paragraph, settings: true as const },
    limitPill: reachedPill,
  }
}

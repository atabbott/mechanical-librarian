// The words for the daily limits on cover comparisons and description
// suggestions (#2773), on each surface that says them: Activity's status and
// pill, and the task's row in Settings → Reviewer. Every string is here, so a
// change of wording is one edit. The cover detail's line is
// `reviewerFailureCopy.daily_limit` in labels.ts, beside the other refusals.
import { useEffect, useState } from 'react'

import type { PreparationView } from './api/http'
import { formatClock, formatDate, formatWhen } from './dates'
import { timerDelay } from './providerThrottling'

export type ReviewerLimit = PreparationView['reviewer_limits'][number]
export type LimitedTask = ReviewerLimit['task']

const count = (limit: number) => limit.toLocaleString('en-GB')

// When the limit was reached: today's clock time, or the day and time, never
// "5 minutes ago", which "at" cannot introduce.
export const reachedTime = (seconds: number, now: Date) => {
  const sameDay = formatDate(seconds, now) === formatDate(now.getTime() / 1000, now)
  return sameDay ? formatClock(seconds) : `${formatDate(seconds, now)}, ${formatClock(seconds)}`
}

// One task's paragraph, said by Activity and by the task's row in Settings.
export const dailyLimitParagraph = (limit: ReviewerLimit, now: Date) => {
  const reached = reachedTime(limit.reached_at, now)
  const resume = formatWhen(limit.resumes_at, now)
  return limit.task === 'cover_observation'
    ? `Mechanical Librarian reached its daily limit of ${count(limit.limit)} cover comparisons at ${reached}. Books are prepared without them until ${resume}. Each comparison left out is then asked for again.`
    : `Mechanical Librarian reached its daily limit of ${count(limit.limit)} description suggestions at ${reached}. Books are prepared without them until ${resume}. Each suggestion left out is then asked for again.`
}

/** The limits that still hold. The view was read earlier, so one whose questions have resumed since is over, and a page left open drops it then. */
export const useHoldingLimits = (limits: readonly ReviewerLimit[]) => {
  const [resumed, setResumed] = useState(0)
  const now = new Date().getTime()
  const holding = limits.filter((limit) => limit.resumes_at * 1000 > now)
  const next = Math.min(...holding.map((limit) => limit.resumes_at * 1000))
  useEffect(() => {
    if (!Number.isFinite(next)) return
    const timer = window.setTimeout(
      () => setResumed((value) => value + 1),
      timerDelay(next, Date.now()),
    )
    return () => window.clearTimeout(timer)
  }, [next, resumed])
  return holding
}

// Activity's status condition, after a reviewer out of credit. It sends the
// owner nowhere: the limit lifts by itself.
export const activityLimitCopy = (limits: readonly ReviewerLimit[], now: Date) => {
  const [only] = limits
  if (only === undefined) return null
  if (limits.length > 1)
    return {
      heading: 'Reviewer questions reached their daily limits',
      paragraph: `Books are prepared without cover comparisons and description suggestions until ${formatWhen(
        Math.max(...limits.map((limit) => limit.resumes_at)),
        now,
      )}. Each one left out is then asked for again.`,
    }
  return {
    heading:
      only.task === 'cover_observation'
        ? 'Cover comparisons reached their daily limit'
        : 'Description suggestions reached their daily limit',
    paragraph: dailyLimitParagraph(only, now),
  }
}
export const dailyLimitPill = 'Daily limit reached'

// The task's row in Settings → Reviewer: its limit, then, while the limit
// holds, `dailyLimitParagraph`.
export const settingsLimitLine = (task: LimitedTask, limit: number) =>
  task === 'cover_observation'
    ? `Mechanical Librarian asks for at most ${count(limit)} cover comparisons a day.`
    : `Mechanical Librarian asks for at most ${count(limit)} description suggestions a day.`

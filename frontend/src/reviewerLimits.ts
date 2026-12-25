// The words for the daily limits on cover comparisons and description
// suggestions (#2773), on each surface that says them: Activity's status and
// pill, and the task's row in Settings → Reviewer. Every string is here, so a
// change of wording is one edit. The cover detail's line is
// `reviewerFailureCopy.daily_limit` in labels.ts, beside the other refusals.
import type { PreparationView } from './api/http'
import { formatClock, formatDate, formatWhen } from './dates'

export type ReviewerLimit = PreparationView['reviewer_limits'][number]
export type LimitedTask = ReviewerLimit['task']

const count = (limit: number) => limit.toLocaleString('en-GB')

// When the limit was reached: today's clock time, or the day and time, never
// "5 minutes ago", which "at" cannot introduce.
const reachedTime = (seconds: number, now: Date) => {
  const sameDay = formatDate(seconds, now) === formatDate(now.getTime() / 1000, now)
  return sameDay ? formatClock(seconds) : `${formatDate(seconds, now)}, ${formatClock(seconds)}`
}

// One task's paragraph, said by Activity and by the task's row in Settings.
export const dailyLimitParagraph = (limit: ReviewerLimit, now: Date) => {
  const reached = reachedTime(limit.reached_at, now)
  const resume = formatWhen(limit.resumes_at, now)
  return limit.task === 'cover_observation'
    ? `Mechanical Librarian reached its limit of ${count(limit.limit)} cover comparisons a day at ${reached}. Books are prepared without them, and the works left out are compared after ${resume}.`
    : `Mechanical Librarian reached its limit of ${count(limit.limit)} description suggestions a day at ${reached}. Books are prepared without them, and the books left out are asked for again after ${resume}.`
}

// Activity's status condition, after a reviewer out of credit. It sends the
// owner nowhere: the limit lifts by itself.
export const activityLimitCopy = (limits: readonly ReviewerLimit[], now: Date) => {
  const [only] = limits
  if (only === undefined) return null
  if (limits.length > 1)
    return {
      heading: 'Reviewer questions reached their daily limits',
      paragraph: `Cover comparisons and description suggestions reached their daily limits today. Books are prepared without them, and what was left out is asked for again after ${formatWhen(
        Math.max(...limits.map((limit) => limit.resumes_at)),
        now,
      )}.`,
    }
  return {
    heading:
      only.task === 'cover_observation'
        ? 'Cover comparisons reached the daily limit'
        : 'Description suggestions reached the daily limit',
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

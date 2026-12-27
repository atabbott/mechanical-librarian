// The words for the reviewer's monthly spending limit (ADR-0120), on each
// surface that says them: Settings → Reviewer's Monthly limit, Activity's
// status and pill, and a book's cover and description. Every string is here,
// so a change of wording is one edit. Amounts arrive in nanodollars; the limit
// in whole dollars.
import { useRequiredQuery as useQuery } from './queryWork'

import type { ReviewHttp, ReviewerSpendingView, ReviewerTask } from './api/http'
import { formatWhen } from './dates'
import { activityLimitCopy, dailyLimitPill, reachedTime, useHoldingLimits } from './reviewerLimits'
import type { ReviewerLimit } from './reviewerLimits'

export type SpendingReached = NonNullable<ReviewerSpendingView['reached']>

export const spendingKey = ['reviewer-spending'] as const

/** The spending view, read only where a surface needs it. */
export const useReviewerSpending = (http: ReviewHttp, enabled = true) =>
  useQuery({
    queryKey: spendingKey,
    queryFn: ({ signal }) => http.getReviewerSpending(signal),
    enabled,
  })

const nanoPerCent = 10_000_000
const count = (value: number) => value.toLocaleString('en-GB')

// Dollars and cents, rounded up (the month's use, an unconfirmed amount, a
// worst case) or down (what is left), so the figure never flatters the limit.
export const cents = (nanodollars: number, round: 'up' | 'down') => {
  const whole =
    round === 'up' ? Math.ceil(nanodollars / nanoPerCent) : Math.floor(nanodollars / nanoPerCent)
  return `$${(whole / 100).toLocaleString('en-GB', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}
const limitDollars = (limit: number) => `$${count(limit)}`

// The UTC month's English name, as the figure belongs to the UTC month.
export const monthName = (month: string) =>
  new Intl.DateTimeFormat('en-GB', { month: 'long', timeZone: 'UTC' }).format(
    new Date(`${month}-01T00:00:00Z`),
  )

export const monthlyLimitHeading = 'Monthly limit'
export const monthlyLimitIntro =
  'Mechanical Librarian stops asking questions, on every task and service together, when their cost this month reaches the limit.'
export const amountLabel = 'Amount in US dollars'
export const amountHint = '1 to 10,000'
export const saveLimitLabel = 'Save limit'
export const removeLimitLabel = 'Remove limit'
export const invalidAmount = 'Enter a whole number of dollars from 1 to 10,000.'
export const limitNotSaved = 'The limit was not saved. Try again.'
export const aboutTheFigure =
  'Mechanical Librarian works this figure out from each answer and its own price list. The service’s bill is what you pay, and includes tax and other use of the key.'
export const noPriceModel =
  'This model lists no price, so it is not asked while you have a monthly limit.'

/** A typed amount the limit accepts, or null. */
export const parsedAmount = (typed: string) => {
  const value = typed.trim()
  if (!/^[0-9]{1,5}$/u.test(value)) return null
  const amount = Number(value)
  return amount >= 1 && amount <= 10_000 ? amount : null
}

// The month's figure, then the note for questions to a model without a price.
export const monthFigure = (view: ReviewerSpendingView) => {
  const used = cents(view.used, 'up')
  const month = monthName(view.month)
  const figure =
    view.limit === null
      ? `No limit. ${used} used in ${month}.`
      : `${used} of ${limitDollars(view.limit)} used in ${month}.`
  return view.unpriced_questions > 0
    ? `${figure} Leaves out questions to a model that lists no price.`
    : figure
}

// The unconfirmed part of the figure, once any question is.
export const unconfirmedLine = (view: ReviewerSpendingView) => {
  const { amount, questions } = view.unconfirmed
  if (questions < 1) return null
  const includes = `Includes ${cents(amount, 'up')} for ${count(questions)}`
  return questions === 1
    ? `${includes} question whose cost the service did not confirm. It is counted at the most it can cost.`
    : `${includes} questions whose cost the service did not confirm. Each is counted at the most it can cost.`
}

/** Under Tasks: the one day the table's lab prices were checked. */
export const pricesCheckedLine = (date: string) =>
  `Claude and GPT prices were checked on ${new Intl.DateTimeFormat('en-GB', {
    day: 'numeric',
    month: 'long',
    year: 'numeric',
    timeZone: 'UTC',
  }).format(new Date(`${date}T00:00:00Z`))}.`

// The read's figure while preparation is busy, said with the limit.
export const readLine = (view: ReviewerSpendingView) =>
  view.read === null || view.read.questions < 1
    ? null
    : `${count(view.read.questions)} reviewer ${view.read.questions === 1 ? 'question' : 'questions'} asked so far, costing ${cents(view.read.cost, 'up')}.`

export const reachedHeading = 'Reviewer questions reached the monthly limit'
export const reachedPill = 'Monthly limit reached'

// Activity's status and Settings' section once the limit refused a question:
// when, what was left and what waits, and when questions resume.
export const reachedParagraph = (
  view: ReviewerSpendingView,
  reached: SpendingReached,
  now: Date,
) => {
  if (reached.at === null || view.limit === null || view.left === null) return null
  return [
    `Mechanical Librarian stopped asking reviewer questions at ${reachedTime(reached.at, now)}.`,
    `The ${cents(view.left, 'down')} left of your ${limitDollars(view.limit)} monthly limit is less than the next question can cost.`,
    leftOutLine(reached.left_out),
    `Questions resume on ${formatWhen(reached.resumes_at, now)}, or sooner if you raise the limit.`,
  ].join(' ')
}

const leftOutLine = (leftOut: number) =>
  leftOut === 0
    ? 'Books are prepared without new questions.'
    : `Books are prepared without the ${count(leftOut)} ${leftOut === 1 ? 'question' : 'questions'} left out.`

export const tooLargeLine = (view: ReviewerSpendingView, reached: SpendingReached) =>
  reached.too_large === null || view.limit === null
    ? null
    : `One question can cost up to ${cents(reached.too_large, 'up')}, more than your ${limitDollars(view.limit)} monthly limit. Raise the limit to ask it.`

// A book's comparison or suggestion left out at the limit, or not asked for
// a model that lists no price.
export const coverSpendingCopy =
  'Mechanical Librarian reached your monthly limit. This comparison waits until it fits a new month or a higher limit.'
export const descriptionSpendingCopy =
  'Mechanical Librarian reached your monthly limit. This suggestion waits until it fits a new month or a higher limit.'
// When a taste profile build that failed as `unavailable` can next be tried:
// while the limit was reached this month, or a question is larger than it,
// Try again would only be refused (C12).
export const tasteLimitResumes = (view: ReviewerSpendingView | undefined) =>
  view?.limit != null && view.reached != null ? view.reached.resumes_at : null
export const tasteAtLimit = (resumes: number, now: Date) =>
  `Mechanical Librarian reached your monthly limit. Try again after ${formatWhen(resumes, now)}, or raise the limit in`

export const unpriced = (view: ReviewerSpendingView | undefined, task: ReviewerTask) =>
  view?.limit != null && view.unpriced_tasks.includes(task)

/**
 * Activity's reviewer limit condition and pill: a task at its daily limit
 * first (#2773), else the monthly limit once it refused a question; neither
 * while writes are off, which is the owner's to change.
 */
export const useReviewerLimitCondition = (
  http: ReviewHttp,
  dailyLimits: readonly ReviewerLimit[],
  writesHeld: boolean,
) => {
  const holding = useHoldingLimits(dailyLimits)
  const spending = useReviewerSpending(http).data
  const now = new Date()
  const daily = activityLimitCopy(holding, now)
  if (!writesHeld) return { copy: null, pill: dailyLimitPill }
  if (daily !== null) return { copy: daily, pill: dailyLimitPill }
  const reached = spending?.reached
  if (spending === undefined || reached === null || reached === undefined)
    return { copy: null, pill: dailyLimitPill }
  const paragraph = [
    readLine(spending),
    reachedParagraph(spending, reached, now),
    tooLargeLine(spending, reached),
  ]
    .filter(Boolean)
    .join(' ')
  return { copy: { heading: reachedHeading, paragraph }, pill: reachedPill }
}

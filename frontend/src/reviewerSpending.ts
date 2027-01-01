// The words for the reviewer's monthly spending limit (ADR-0120), on each
// surface that says them: Settings → Reviewer's Monthly limit, Activity's
// status and pill, and a book's cover and description. Every string is here,
// so a change of wording is one edit. Amounts arrive in nanodollars; the limit
// in whole dollars.
import { useRequiredQuery as useQuery } from './queryWork'

import type { ReviewHttp, ReviewerSpendingView, ReviewerTask } from './api/http'
import { formatWhen } from './dates'
import { reachedTime } from './reviewerLimits'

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
// Only a question larger than the whole limit was refused: the limit is not
// reached (decision 14).
export const tooLargeHeading = 'One reviewer question needs a higher limit'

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
// One held while no read may ask, until the new questions fit.
export const coverHeldCopy =
  'This comparison waits until the new questions fit what is left of your monthly limit.'
export const descriptionHeldCopy =
  'This suggestion waits until the new questions fit what is left of your monthly limit.'
// When a taste profile build that failed as `unavailable` can next be tried:
// while the limit was reached this month, or a question is larger than it,
// Try again would only be refused (C12).
export const tasteLimitResumes = (view: ReviewerSpendingView | undefined) =>
  view?.limit != null && view.reached != null ? view.reached.resumes_at : null
export const tasteAtLimit = (resumes: number, now: Date) =>
  `Mechanical Librarian reached your monthly limit. Try again after ${formatWhen(resumes, now)}, or raise the limit in`

export const unpriced = (view: ReviewerSpendingView | undefined, task: ReviewerTask) =>
  view?.limit != null && view.unpriced_tasks.includes(task)

/** Whether an owner's retry of ``task`` would be refused now: the limit is
 * reached this month, or its model lists no price. */
export const retryRefused = (view: ReviewerSpendingView | undefined, task: ReviewerTask) =>
  view?.limit != null && ((view.reached?.at ?? null) !== null || unpriced(view, task))

// --- Asking first (ADR-0120 decisions 11 to 16) -------------------------------

export type SpendingWaiting = NonNullable<ReviewerSpendingView['waiting']>
export type SpendingEstimate = ReviewerSpendingView['estimates'][number]

// An estimate in whole dollars from $1, in cents below, rounded up.
export const estimated = (nanodollars: number) =>
  nanodollars >= 1_000_000_000
    ? `$${count(Math.ceil(nanodollars / 1_000_000_000))}`
    : cents(nanodollars, 'up')

export const noEstimate = 'No estimate for this model.'
// In place of the estimate of the questions that wait.
const noEstimateWaiting = 'No estimate for these questions.'

/** Beside a cover or description model: what its questions would cost. */
export const modelEstimateLine = (row: SpendingEstimate | undefined) =>
  row?.estimate == null
    ? noEstimate
    : `Estimate for your ${count(row.works)} works: about ${estimated(row.estimate)}`

/** The estimate row for a task's model, if the view gives one. */
export const estimateFor = (
  view: ReviewerSpendingView | undefined,
  task: 'cover_observation' | 'description_rewrite',
  engine: string,
  model: string,
) =>
  view?.estimates.find((row) => row.task === task && row.engine === engine && row.model === model)

/** Beside the taste profile model: one profile. */
export const tasteEstimateLine = ({ taste }: ReviewerSpendingView) =>
  taste.build === null
    ? noEstimate
    : `Estimate for one taste profile: about ${estimated(taste.build)}`

/** Every cover and description question the group holds or leaves out. */
export const waitingCount = (waiting: SpendingWaiting) =>
  waiting.cover_observation + waiting.description_rewrite

// Under the field while questions wait and a higher amount is typed. Its
// singular form is not in the accepted wording, so it is not said for one.
// "the 1 waiting question" or "the 412 waiting questions".
const theWaiting = (waiting: SpendingWaiting) => {
  const total = waitingCount(waiting)
  return total === 1 ? 'the 1 waiting question' : `the ${count(total)} waiting questions`
}

export const raiseLine = (view: ReviewerSpendingView, typed: number | null) =>
  view.waiting === null ||
  view.limit === null ||
  typed === null ||
  typed <= view.limit ||
  waitingCount(view.waiting) < 1
    ? null
    : `Saving a higher limit asks ${theWaiting(view.waiting)} if ${waitingCount(view.waiting) === 1 ? 'its' : 'their'} estimate fits.`

// The confirmation before a removal sends what waits (decision 15): always
// asked first while questions wait.
export const removalConfirmation = ({ waiting }: ReviewerSpendingView) =>
  waiting === null || waitingCount(waiting) < 1
    ? null
    : waiting.estimate === null
      ? `Removing the limit asks ${theWaiting(waiting)}. ${noEstimateWaiting}`
      : `Removing the limit asks ${theWaiting(waiting)}, an estimated ${estimated(waiting.estimate)}.`
export const keepLimitLabel = 'Keep limit'

export const askUntilTheLimit = 'Ask until the limit'
export const changeTheLimit = 'Change the limit in Settings'
export const pressFailed = 'The questions were not asked. Try again.'

/** Activity and Attention say what waits once it does not fit, or is held. */
export const shownWaiting = (view: ReviewerSpendingView | undefined) =>
  view?.limit != null &&
  view.left !== null &&
  view.waiting !== null &&
  (!view.waiting.fits || view.waiting.answer === 'without')
    ? view.waiting
    : null

export const waitingHeading = (waiting: SpendingWaiting) => {
  const total = waitingCount(waiting)
  return total === 1
    ? '1 new reviewer question is waiting'
    : `${count(total)} new reviewer questions are waiting`
}

const plural = (value: number, one: string, many: string) =>
  `${count(value)} ${value === 1 ? one : many}`

// "380 cover comparisons and 32 description suggestions", either alone.
const leftOutKinds = (waiting: SpendingWaiting) =>
  [
    waiting.cover_observation > 0
      ? plural(waiting.cover_observation, 'cover comparison', 'cover comparisons')
      : null,
    waiting.description_rewrite > 0
      ? plural(waiting.description_rewrite, 'description suggestion', 'description suggestions')
      : null,
  ]
    .filter(Boolean)
    .join(' and ')

// What is left, in whole dollars when it has no cents: "$30 of your $30".
const leftFigure = (nanodollars: number) => {
  const shown = cents(nanodollars, 'down')
  return shown.endsWith('.00') ? shown.slice(0, -3) : shown
}

export const leftOfLimit = (view: ReviewerSpendingView) =>
  `${leftFigure(view.left ?? 0)} of your ${limitDollars(view.limit ?? 0)} monthly limit is left.`

/** Whether cover suggestions wait for the monthly limit: a yes or no, never
 * a count (decision 16). Said beside what else waits, or alone. */
export const suggestionsHeld = (view: ReviewerSpendingView | undefined) =>
  view?.limit != null && view.left !== null && view.taste.suggestions_held
export const suggestionsWaitingHeading = 'Cover suggestions are waiting'
export const suggestionsWaitingLine = (view: ReviewerSpendingView) =>
  `${suggestionsWaitingHeading}. ${leftOfLimit(view)}`
const alsoSuggestions = (view: ReviewerSpendingView, line: string) =>
  suggestionsHeld(view) ? `${line} Cover suggestions are waiting too.` : line

export const waitingParagraph = (view: ReviewerSpendingView, waiting: SpendingWaiting) => {
  const kinds = leftOutKinds(waiting)
  const one = waitingCount(waiting) === 1
  const estimate =
    waiting.estimate === null
      ? `${noEstimateWaiting} ${leftOfLimit(view)}`
      : `${one ? 'Its' : 'Their'} estimate is ${estimated(waiting.estimate)}, and ${leftOfLimit(view)}`
  const lead = waiting.at_limit
    ? `${kinds} ${one ? 'was' : 'were'} left out at the monthly limit.`
    : `The last scan prepared every book and left out ${kinds}.`
  return alsoSuggestions(view, `${lead} ${estimate}`)
}

// Attention's line; with no estimate it says only how many wait.
export const attentionWaiting = (view: ReviewerSpendingView, waiting: SpendingWaiting) =>
  waiting.estimate === null
    ? suggestionsHeld(view)
      ? alsoSuggestions(view, `${waitingHeading(waiting)}.`)
      : waitingHeading(waiting)
    : alsoSuggestions(
        view,
        `${waitingCount(waiting) === 1 ? '1 new reviewer question is' : `${count(waitingCount(waiting))} new reviewer questions are`} estimated at ${estimated(waiting.estimate)}. ${leftOfLimit(view)}`,
      )

// The dialog at a model change whose rough number does not fit what is left.
export const dialogTitle = 'Estimate is more than is left this month'
export const changeWithoutLabel = 'Change model without new questions'
export const cancelLabel = 'Cancel'

/** Whether a click's estimate fits what is left: so with no limit or no estimate. */
export const clickFits = (
  view: ReviewerSpendingView | undefined,
  row: SpendingEstimate | undefined,
) => view?.limit == null || view.left === null || row?.estimate == null || row.estimate <= view.left

export const dialogBody = (view: ReviewerSpendingView, row: SpendingEstimate, name: string) => {
  const works = count(row.works)
  const amount = estimated(row.estimate ?? 0)
  return row.task === 'cover_observation'
    ? `${name} compares the covers of your ${works} works again, an estimated ${amount}. ${leftOfLimit(view)} At the limit, books are prepared without the remaining comparisons.`
    : `${name} writes description suggestions for your ${works} works again, an estimated ${amount}. ${leftOfLimit(view)} At the limit, books are prepared without the remaining suggestions.`
}

// Covers → Taste profile, for the suggestions the limit holds; beside a
// build line that says the limit already, only when they resume.
export const suggestionsResume = (resumes: number, now: Date) =>
  `Suggestions resume on ${formatWhen(resumes, now)}, or sooner if you raise the limit.`
export const suggestionsAtLimit = (resumes: number, now: Date) =>
  `Mechanical Librarian reached your monthly limit. ${suggestionsResume(resumes, now)}`
// Followed by a link to Activity, where the press is, and a full stop.
export const suggestionsWaiting =
  'Suggestions are waiting because of your monthly limit. Ask for them in'

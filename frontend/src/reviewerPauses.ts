// The words for a reviewer service paused after it refused for lack of credit
// or a spending limit (#2279), or after it left 3 questions in a row without
// their cost while a monthly limit is set (ADR-0120), on each surface that
// says it: Activity's status and the service's row in Settings → Reviewer.
// Every string is here, so a change of wording is one edit.
import type { PreparationView } from './api/http'
import { formatWhen } from './dates'
import { listPhrase } from './labels'
import { reviewerServiceNames } from './reviewerAccess'

export type ReviewerPause = PreparationView['reviewer_pauses'][number]

const serviceName = (pause: ReviewerPause) => reviewerServiceNames[pause.service]

// A refusal for lack of credit or a spending limit, or for charges the
// service did not confirm, which pauses the service and is asked again by
// itself: no surface offers its own retry for it.
export const pauseRefusal = (code: string | null | undefined) =>
  code === 'quota_exhausted' || code === 'spend_limit_reached' || code === 'unconfirmed_charges'

// A comparison or suggestion refused while its service is paused for
// charges it did not confirm.
export const unconfirmedBookCopy = (service: ReviewerPause['service'], thing: string) =>
  `Mechanical Librarian paused ${reviewerServiceNames[service]}, which did not confirm what its answers cost. This ${thing} waits until the service is asked again.`

// When the paused service's next question goes through; nothing for a
// service with no failed cover waiting on it, which only its next question or
// a check ends.
const retryCopy = (pause: ReviewerPause, now: Date) =>
  pause.next_check_at === null
    ? ''
    : pause.next_check_at * 1000 <= now.getTime()
      ? 'Retry due now.'
      : `Next automatic retry ${formatWhen(pause.next_check_at, now)}.`

const withRetry = (sentence: string, pause: ReviewerPause, now: Date) =>
  [sentence, retryCopy(pause, now)].filter(Boolean).join(' ')

const unconfirmedHeading = (pause: ReviewerPause) =>
  `${serviceName(pause)} did not confirm what its answers cost`

// Activity's status condition, after a source limiting lookups.
export const activityPauseCopy = (pauses: readonly ReviewerPause[], now: Date) => {
  const [only] = pauses
  if (only === undefined) return null
  if (pauses.length > 1)
    return {
      heading: 'Reviewer questions are paused',
      paragraph: `${listPhrase(
        pauses.map((pause) =>
          pause.reason === 'quota_exhausted'
            ? `${serviceName(pause)} is out of credit`
            : pause.reason === 'unconfirmed_charges'
              ? unconfirmedHeading(pause)
              : `${serviceName(pause)} reached its spending limit`,
        ),
      )}. Books are prepared without their advice.`,
      link: 'Check reviewers in Settings',
    }
  const name = serviceName(only)
  if (only.reason === 'unconfirmed_charges')
    return {
      heading: unconfirmedHeading(only),
      paragraph: withRetry(
        `${name} did not confirm what 3 questions in a row cost, so each was counted at the most it can cost. Books are prepared without its advice.`,
        only,
        now,
      ),
      link: `Check ${name} in Settings`,
    }
  return only.reason === 'quota_exhausted'
    ? {
        heading: `${name} is out of credit`,
        paragraph: withRetry(
          `Books are prepared without its advice until you add credit to your ${name} account.`,
          only,
          now,
        ),
        link: `Check ${name} in Settings`,
      }
    : {
        heading: `${name} reached its spending limit`,
        paragraph: withRetry(
          `Books are prepared without its advice until you raise the spending limit on your ${name} account or the limit resets.`,
          only,
          now,
        ),
        link: `Check ${name} in Settings`,
      }
}

// The service's row in Settings → Reviewer, under "Key saved".
export const settingsPauseCopy = (pause: ReviewerPause, now: Date) =>
  pause.reason === 'unconfirmed_charges'
    ? `Paused. ${serviceName(pause)} did not confirm what 3 questions in a row cost. Press Check again, or wait for the next retry.`
    : withRetry(
        pause.reason === 'quota_exhausted'
          ? `Out of credit. Add credit to your ${serviceName(pause)} account, then press Check again.`
          : `Spending limit reached. Raise it on your ${serviceName(pause)} account, or wait for it to reset, then press Check again.`,
        pause,
        now,
      )
export const checkAgainLabel = 'Check again'

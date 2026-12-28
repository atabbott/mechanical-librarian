import { Link } from '@tanstack/react-router'
import { useRef, useState } from 'react'
import type {
  ProviderRecoveryActivityView,
  ProviderRecoveryDispatchReason,
  ProviderRecoveryFailureReason,
} from '../api/http'
import type { preparationPausedCopy } from '../activityLabels'
import { formatWhen } from '../dates'
import type { activityPauseCopy } from '../reviewerPauses'
import type { activityLimitCopy } from '../reviewerLimits'
import { usePreparationAction } from '../preparationAction'
import { useReviewContext } from '../router'
import { useRetryButton } from '../standingFailure'
import { askUntilTheLimit, changeTheLimit, pressFailed, spendingKey } from '../reviewerSpending'
// The Activity status panel's summary and its provider recovery list.
const recoveryFailureLabel: Record<ProviderRecoveryFailureReason, string> = {
  authentication: 'Refused the API key',
  authorization: 'Refused access for this API key',
  configuration: 'Settings need checking',
  rate_limited: 'Limiting requests',
  burst_throttled: 'Too many requests at once',
  quota_exhausted: 'Request quota used up',
  transient: 'Did not answer',
}

const recoveryDispatchLabel: Record<ProviderRecoveryDispatchReason, string> = {
  missing_corroboration: 'needs a second source',
  zero_provider_evidence: 'no source has answered yet',
  settleable_disagreement: 'sources disagree',
  blanket_scan: 'general retry',
}

// Writes that have failed for 30 minutes (#2711): the pill, then the status
// heading and paragraph. Each is said here once. The cause can be any error the
// write worker does not expect, so the database is only something to check
// (#2752).
export const writesFailingPill = 'Writes failing'
export const writesFailingHeading = 'Writes are failing'
export const writesFailingParagraph =
  'Writes have kept failing for at least 30 minutes. Nothing is being written to Audiobookshelf. Mechanical Librarian tries again every few seconds, and writes the waiting changes once a try works. Things to check: the disk that holds /data has free space, and no other program has the database open. The container log names the error on a line marked field_application_pass_failed.'

// The heading above it says preparation is paused; the masthead's popover holds
// the same command (#2260). Once preparation runs the button goes, and focus
// moves to the heading that replaces it, or to the page's where none does.
function ResumePreparation() {
  const { http, queryClient } = useReviewContext()
  const action = usePreparationAction(http, queryClient)
  const button = useRef<HTMLButtonElement | null>(null)
  const ref = useRetryButton(button, () => {
    // The whole status can go with the button. Its heading is still in the page
    // here, so the page's own heading takes a dropped focus once it has gone.
    queueMicrotask(() => {
      if (document.activeElement === document.body)
        document.querySelector<HTMLElement>('[data-route-focus]')?.focus({ preventScroll: true })
    })
    return document.getElementById('activity-status-title')
  })
  return (
    <>
      <button
        ref={ref}
        type="button"
        aria-disabled={action.pending}
        aria-busy={action.pending || undefined}
        onClick={action.command('resume', false)}
      >
        Resume preparation
      </button>
      {action.failure ? <p role="alert">{action.failure}</p> : null}
    </>
  )
}

// The owner's press for the new questions that wait (decision 16): what fits
// what is left goes out, once. Focus moves to the heading the status gets.
function AskUntilTheLimit({ revision }: { revision: number }) {
  const { http, queryClient } = useReviewContext()
  const [pending, setPending] = useState(false)
  const [failure, setFailure] = useState(false)
  const press = () => {
    if (pending) return
    setPending(true)
    setFailure(false)
    http.askUntilTheLimit(revision).then(
      (saved) => {
        queryClient.setQueryData(spendingKey, saved)
        void queryClient.invalidateQueries({ queryKey: spendingKey })
        setPending(false)
        queueMicrotask(() =>
          document.getElementById('activity-status-title')?.focus({ preventScroll: true }),
        )
      },
      () => {
        void queryClient.invalidateQueries({ queryKey: spendingKey })
        setPending(false)
        setFailure(true)
      },
    )
  }
  return (
    <>
      <button
        type="button"
        aria-disabled={pending}
        aria-busy={pending || undefined}
        onClick={press}
      >
        {askUntilTheLimit}
      </button>
      <Link to="/settings" search={{ group: 'reviewer' }}>
        {changeTheLimit}
      </Link>
      {failure ? <p role="alert">{pressFailed}</p> : null}
    </>
  )
}

// What most needs the owner, said once: the heading and paragraph name the
// first condition that applies, in this order. A reviewer out of credit comes
// after the owner's own pause and a lapse, which only the owner can end
// (#2279), the owner's paused preparation after that (#2260), and a reviewer
// task at its daily limit last (#2773). A checking or failed library
// connection is said by the shell's connection notice, so the page renders
// none of this while one holds (#1765), unless writes are failing, which that
// notice does not say (#2711).
export function ActivityStatusCopy({
  writesFailing,
  recoveryCount,
  dormantRecovery,
  ownerAction,
  filtered,
  throttled,
  throttleRemedy,
  reviewerPause,
  reviewerLimit,
  paused,
  writesHeld,
  lapse,
  preparationPaused,
  resumable,
}: {
  /** Passes have failed unexpectedly for 30 minutes (#2711). */
  writesFailing: boolean
  recoveryCount: number
  dormantRecovery: number
  /** Changes stopped until the owner acts on their ledger entry (#1430). */
  ownerAction: number
  /** A search or event-type filter can hide that entry as the range can (#1542). */
  filtered: boolean
  throttled: boolean
  throttleRemedy: boolean
  /** A reviewer service out of credit, in the words of `activityPauseCopy` (#2279). */
  reviewerPause: ReturnType<typeof activityPauseCopy>
  /** A reviewer task at its daily limit, in the words of `activityLimitCopy` (#2773). */
  reviewerLimit: (NonNullable<ReturnType<typeof activityLimitCopy>> & { ask?: number }) | null
  paused: boolean
  writesHeld: boolean
  lapse: string | null
  /** Changes that wait for paused preparation, in the words of `preparationPausedCopy` (#2260). */
  preparationPaused: ReturnType<typeof preparationPausedCopy>
  /** Preparation that stopped needs a restart, so Resume is not offered. */
  resumable: boolean
}) {
  // The reviewer pause speaks only when nothing above it does.
  const quiet =
    !writesFailing &&
    !recoveryCount &&
    !ownerAction &&
    !throttled &&
    !throttleRemedy &&
    !paused &&
    !lapse
  const pauseHeading = quiet ? reviewerPause : null
  // A daily limit speaks after it, and sends the owner nowhere.
  const limitHeading =
    quiet && reviewerPause === null && preparationPaused === null ? reviewerLimit : null
  return (
    <>
      <h2 id="activity-status-title" tabIndex={-1}>
        {writesFailing
          ? writesFailingHeading
          : recoveryCount
            ? 'Some writes or lookups are on hold'
            : ownerAction
              ? ownerAction === 1
                ? 'A stopped change needs you'
                : `${String(ownerAction)} stopped changes need you`
              : throttleRemedy
                ? 'A source needs you'
                : throttled
                  ? 'A source is limiting lookups'
                  : // With no library holding permission, Resume writes would
                    // write nothing, so giving permission comes first (#2803).
                    paused && writesHeld
                    ? 'Writes are paused'
                    : lapse
                      ? writesHeld
                        ? 'Some writes are off'
                        : 'Writes are off'
                      : pauseHeading
                        ? pauseHeading.heading
                        : preparationPaused
                          ? preparationPaused.heading
                          : limitHeading
                            ? limitHeading.heading
                            : !writesHeld
                              ? 'Writes are off'
                              : 'No action needed'}
      </h2>
      <p>
        {writesFailing
          ? writesFailingParagraph
          : dormantRecovery
            ? `${String(dormantRecovery)} ${dormantRecovery === 1 ? 'source needs' : 'sources need'} a settings change before lookups retry.`
            : recoveryCount
              ? 'Affected works are held until they can be checked again.'
              : ownerAction
                ? ownerAction === 1
                  ? `Its entry in Events, marked Closed, says why. Nothing retries it on its own: follow its advice, or choose the field again. If it is not listed, ${filtered ? 'widen the range or clear filters' : 'widen the range'}.`
                  : `Each one’s entry in Events, marked Closed, says why. Nothing retries them on their own: follow its advice, or choose the field again. If one is not listed, ${filtered ? 'widen the range or clear filters' : 'widen the range'}.`
                : throttled
                  ? throttleRemedy
                    ? 'A source needs its API key added or checked. Its lookups wait until then.'
                    : 'Some lookups wait until the source allows them again.'
                  : paused && writesHeld
                    ? 'No new write starts until you resume writes. Writes already under way finish.'
                    : (lapse ??
                      (pauseHeading
                        ? pauseHeading.paragraph
                        : preparationPaused
                          ? preparationPaused.paragraph
                          : limitHeading
                            ? limitHeading.paragraph
                            : writesHeld
                              ? ''
                              : 'No library has write permission. Nothing is written until you give it.'))}
      </p>
      {/* Both paragraphs that send you to Settings link it (#1765). */}
      {!writesFailing && (dormantRecovery || (throttled && !recoveryCount && !ownerAction)) ? (
        <Link to="/settings" search={{ group: 'providers' }}>
          Check sources in Settings
        </Link>
      ) : pauseHeading ? (
        <Link to="/settings" search={{ group: 'reviewer' }}>
          {pauseHeading.link}
        </Link>
      ) : quiet && preparationPaused && resumable ? (
        <ResumePreparation />
      ) : limitHeading?.ask !== undefined ? (
        <AskUntilTheLimit revision={limitHeading.ask} />
      ) : null}
    </>
  )
}
export function ProviderRecoveryPanel({
  recovery,
}: {
  recovery: readonly ProviderRecoveryActivityView[]
}) {
  if (!recovery.length) return null
  return (
    <section className="activity-recovery" aria-label="Source retries">
      <h3>Source retries</h3>
      {recovery.map((item, index) => (
        <p key={`${item.state}:${String(index)}`}>
          <strong>
            {item.state === 'waiting'
              ? 'Waiting to retry'
              : item.state === 'checking'
                ? 'Checking the source'
                : item.state === 'dormant'
                  ? 'Needs a settings change'
                  : item.state === 'fanout'
                    ? 'Retrying'
                    : item.state === 'exhausted'
                      ? 'No automatic retry remains'
                      : 'Recovered'}
          </strong>{' '}
          · {item.affected_count}{' '}
          {item.state === 'fanout'
            ? item.affected_count === 1
              ? 'work'
              : 'works'
            : item.affected_count === 1
              ? 'source'
              : 'sources'}
          {item.next_eligible_at === null
            ? ''
            : ` · next retry ${formatWhen(item.next_eligible_at, new Date())}`}
          {item.failure_reasons.length ? (
            <span>
              {' '}
              · {item.failure_reasons.map((reason) => recoveryFailureLabel[reason]).join('; ')}
            </span>
          ) : null}
          {item.dispatch_reasons.length ? (
            <span>
              {' '}
              · Priority:{' '}
              {item.dispatch_reasons.map((reason) => recoveryDispatchLabel[reason]).join(', ')}
            </span>
          ) : null}
        </p>
      ))}
    </section>
  )
}

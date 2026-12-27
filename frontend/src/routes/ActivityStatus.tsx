import { Link } from '@tanstack/react-router'
import type {
  ProviderRecoveryActivityView,
  ProviderRecoveryDispatchReason,
  ProviderRecoveryFailureReason,
} from '../api/http'
import { formatWhen } from '../dates'
import type { activityPauseCopy } from '../reviewerPauses'
import type { activityLimitCopy } from '../reviewerLimits'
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
// heading and paragraph. Each is said here once.
export const writesFailingPill = 'Writes failing'
export const writesFailingHeading = 'Writes are failing'
export const writesFailingParagraph =
  'Mechanical Librarian has not been able to use its own database for at least 30 minutes. Nothing is being written to Audiobookshelf. It tries again every few seconds, and writes the waiting changes once the database works. Check that the disk that holds /data has free space and that no other program has the database open.'

// Changes wait for their works to be prepared again while the owner has
// preparation paused, so nothing else moves them (#2260).
export const preparationPausedPill = 'Preparation paused'
export const preparationPausedCopy = (waiting: number) =>
  waiting === 0
    ? null
    : {
        heading: 'Preparation is paused',
        paragraph:
          waiting === 1
            ? '1 change waits until its work is prepared again. Resume preparation to continue.'
            : `${String(waiting)} changes wait until their works are prepared again. Resume preparation to continue.`,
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
  reviewerLimit: ReturnType<typeof activityLimitCopy>
  paused: boolean
  writesHeld: boolean
  lapse: string | null
  /** Changes that wait for paused preparation, in the words of `preparationPausedCopy` (#2260). */
  preparationPaused: ReturnType<typeof preparationPausedCopy>
}) {
  // The reviewer pause speaks only when nothing above it does.
  const pauseHeading =
    reviewerPause !== null &&
    !writesFailing &&
    !recoveryCount &&
    !ownerAction &&
    !throttled &&
    !throttleRemedy &&
    !paused &&
    !lapse
      ? reviewerPause
      : null
  // A daily limit speaks after it, and sends the owner nowhere.
  const limitHeading =
    reviewerLimit !== null &&
    reviewerPause === null &&
    preparationPaused === null &&
    !writesFailing &&
    !recoveryCount &&
    !ownerAction &&
    !throttled &&
    !throttleRemedy &&
    !paused &&
    !lapse
      ? reviewerLimit
      : null
  return (
    <>
      <h2 id="activity-status-title">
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

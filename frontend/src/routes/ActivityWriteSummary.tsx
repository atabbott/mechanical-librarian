import type { ActivityView } from '../api/http'
import type { readWriteConsent } from '../writeConsent'

// Compact status shared by Activity's views. Counts here are live waiting
// counts; the permission panel separately counts its checked plan.
export function ActivityWriteSummary({
  data,
  consent,
  writesOff,
  writing,
  named,
  review,
}: {
  data: ActivityView
  consent: ReturnType<typeof readWriteConsent>
  writesOff: string
  writing: boolean
  /** Whether libraries can be said by their Settings names yet. */
  named: boolean
  review?: () => void
}) {
  const state = consent.state
  const pausedReady =
    (state === 'enabled' || state === 'complete') &&
    data.paused &&
    data.enabled_libraries.length > 0
  const offHeading = writesOff === 'Writes are off.' ? 'Writes off' : writesOff.replace(/\.$/u, '')
  const heading =
    state === 'off'
      ? offHeading
      : state === 'enabling'
        ? 'Turning writes on…'
        : state === 'applying'
          ? 'Writing prepared changes'
          : pausedReady
            ? 'Writes paused'
            : writing
              ? 'Writes on'
              : offHeading
  const copy =
    state === 'off'
      ? `${writing ? 'Nothing else' : 'Nothing'} is written until you give permission.`
      : state === 'enabling'
        ? 'Confirming permission…'
        : state === 'applying'
          ? `Writing ${data.waiting.applying.toLocaleString('en-US')} ${data.waiting.applying === 1 ? 'change' : 'changes'}. ${data.waiting.scheduled.toLocaleString('en-US')} more ${data.waiting.scheduled === 1 ? 'is' : 'are'} ready.`
          : pausedReady && data.waiting.scheduled > 0
            ? `${data.waiting.scheduled.toLocaleString('en-US')} prepared ${data.waiting.scheduled === 1 ? 'change waits' : 'changes wait'} until you resume writes.`
            : state === 'enabled'
              ? 'Mechanical Librarian is starting to write the prepared changes.'
              : ''
  return (
    <section className="activity-write-summary" aria-labelledby="write-consent-title">
      <div aria-live={named ? 'polite' : 'off'} aria-atomic="true">
        <h2 id="write-consent-title">{heading}</h2>
        {consent.lapsed && consent.actionable && state === 'off' ? <p>{consent.lapsed}</p> : null}
        <p>
          {copy}
          {data.waiting.awaiting_permission > 0
            ? ` ${data.waiting.awaiting_permission.toLocaleString('en-US')} waiting for permission.`
            : ''}
        </p>
        {consent.blocked && consent.actionable && state === 'off' ? <p>{consent.blocked}</p> : null}
      </div>
      {review ? (
        <button
          type="button"
          data-consent-entry=""
          aria-expanded={false}
          aria-controls="activity-consent"
          onClick={review}
        >
          Review write permissions
        </button>
      ) : null}
    </section>
  )
}

// The active Policy's safety controls: the Preview and Automatic posture,
// the automatic pause, and recovery from a suspension. Moved out of the Policy
// route under the route-size rule (#1571).
import { useEffect, useRef, useState, type RefObject } from 'react'

import type {
  AutomaticSafetyView,
  PolicyCommandBody,
  PolicyCommandPath,
  PreviewPostureView,
} from '../api/http'
import { readableCategory } from '../policyFields'
import { queryWorkClass, useRequiredQuery as useQuery } from '../queryWork'
import { useReviewContext } from '../router'

export const PolicySafety = ({
  posture,
  safety,
  pending,
  summaryRef,
  run,
  writeStatus,
  reviewScopeKnown,
  reviewScope,
}: {
  reviewScopeKnown: boolean
  reviewScope: () => void
  writeStatus: string
  posture: PreviewPostureView
  safety: AutomaticSafetyView
  /** A policy command is in flight, so none of these may start another. */
  pending: boolean
  /** Where focus returns after a recovery. */
  summaryRef: RefObject<HTMLElement | null>
  run: <P extends PolicyCommandPath>(action: P, body?: PolicyCommandBody<P>) => Promise<void>
}) => {
  const { http } = useReviewContext()
  const [reviewing, setReviewing] = useState(false)
  // A review ends with Preview mode; entering Preview again starts without one.
  if (reviewing && posture.posture !== 'preview') setReviewing(false)
  const reviewRef = useRef<HTMLElement>(null)
  const reviewTrigger = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    if (reviewing) reviewRef.current?.focus()
  }, [reviewing])
  const sample = useQuery({
    queryKey: ['policy', 'preview-mode', 'sample'],
    queryFn: (queryContext) =>
      http.getPreviewSample(queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 30_000,
    retry: false,
  })
  return (
    <details className="cm-policy-mode">
      <summary ref={summaryRef}>
        <strong>
          {posture.posture === 'preview'
            ? 'Preview mode is on'
            : posture.posture === 'automatic'
              ? // Paused or held, Automatic records nothing; the paused
                // pair shows first when both apply (#2614).
                safety.paused
                ? 'Automatic is paused'
                : safety.global_suspension
                  ? 'Automatic is held'
                  : 'Automatic is on'
              : 'Automatic is off'}
        </strong>
      </summary>
      <div>
        <p>
          {posture.posture === 'preview'
            ? 'Preview records what Automatic would do. Nothing is decided or written.'
            : posture.posture === 'automatic'
              ? safety.paused
                ? 'Automatic records no choices while it is paused. The fields it would decide need your choice.'
                : safety.global_suspension
                  ? 'Automatic records no choices while it is held. The fields it would decide need your choice.'
                  : 'Automatic records choices. Writing them needs your write permission.'
              : 'Enter Preview mode before turning on Automatic.'}
        </p>
        <div className="cm-policy-safety-actions">
          <button
            disabled={pending || posture.posture === 'preview'}
            onClick={() => void run('preview-mode/enter')}
          >
            Enter Preview mode
          </button>
          <button
            disabled={pending || posture.posture !== 'preview'}
            ref={reviewTrigger}
            onClick={() => {
              reviewScope()
              setReviewing(true)
            }}
          >
            Review return to Automatic
          </button>
          <button
            disabled={pending}
            onClick={() => void run('automatic-safety/pause', { paused: !safety.paused })}
          >
            {safety.paused ? 'Resume Automatic' : 'Pause Automatic'}
          </button>
          {safety.global_suspension ? (
            <button
              disabled={pending}
              onClick={() => void run('automatic-safety/recover', { category: null })}
            >
              Release the hold on Automatic
            </button>
          ) : null}
        </div>
        {reviewing ? (
          <section
            aria-label="Review return to Automatic"
            className="cm-policy-return"
            ref={reviewRef}
            tabIndex={-1}
          >
            <strong>Resume automatic decisions?</strong>
            <p>Existing results will be reconsidered. Your recorded choices stay in place.</p>
            <p>
              {writeStatus} Turning on Automatic grants no write permission. Existing permission can
              allow prepared changes to be written.
            </p>
            {safety.paused || safety.global_suspension ? (
              <p>Automatic will still wait until its pause and holds are released.</p>
            ) : null}
            <button
              type="button"
              disabled={pending}
              onClick={() => {
                setReviewing(false)
                reviewTrigger.current?.focus()
              }}
            >
              Cancel
            </button>
            <button
              type="button"
              disabled={pending || !reviewScopeKnown}
              onClick={() => {
                if (reviewScopeKnown) void run('preview-mode/confirm-automatic')
              }}
            >
              Turn on Automatic
            </button>
          </section>
        ) : null}
        {safety.category_suspensions.title_layout ? (
          <p>
            Automatic decides Title and subtitle again once this hold, the pause and any hold on all
            of Automatic are released. It uses what the sources already said, and releasing a hold
            writes nothing.
          </p>
        ) : null}
        {Object.keys(safety.category_suspensions).map((category) => (
          <button
            key={category}
            disabled={pending}
            onClick={() => void run('automatic-safety/recover', { category })}
          >
            Release the hold on {readableCategory(category)}
          </button>
        ))}
        <small>
          {sample.isPending
            ? 'Loading recent Preview results…'
            : sample.isError
              ? 'Recent Preview results could not be loaded. Reload the page to try again.'
              : sample.data.items.length
                ? // Automatic decides from these same results, so only Preview
                  // can say none was decided, and only when Automatic decided
                  // none of the listed results before Preview began (#2612).
                  `${String(sample.data.items.length)} recent Preview ${sample.data.items.length === 1 ? 'result' : 'results'}.${posture.posture === 'preview' && sample.data.none_decided ? ' None was decided or written.' : ''}`
                : 'No recent Preview results.'}
        </small>
      </div>
    </details>
  )
}

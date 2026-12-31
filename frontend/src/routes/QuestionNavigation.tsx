import { useLayoutEffect } from 'react'

import type { useAttentionNavigation } from '../attentionNavigation'

/** The queue's read-only traversal controls, separate from the full field ribbon. */
export const QuestionNavigation = ({
  navigation,
  recording,
}: {
  navigation: ReturnType<typeof useAttentionNavigation>
  recording: boolean
}) => {
  const { interrupt } = navigation.session
  useLayoutEffect(() => {
    if (recording) interrupt()
  }, [recording, interrupt])
  return !navigation.queued &&
    !navigation.busy &&
    !navigation.notice &&
    !navigation.session.count &&
    !navigation.session.returnPlace &&
    !navigation.session.skipped.length &&
    !navigation.session.pendingSkips ? null : (
    <nav className="attention-navigation" aria-label="Question navigation">
      <div className="attention-session-summary">
        <p role="status">
          This review: {navigation.session.count} answered · {navigation.session.skipped.length}{' '}
          skipped
        </p>
        {navigation.session.pendingSkips ? (
          <button
            className="attention-session-action"
            type="button"
            disabled={navigation.busy || recording}
            onClick={() => {
              navigation.clearNotice()
              void navigation.session.retrySkips()
            }}
          >
            Check skipped questions again
          </button>
        ) : null}
        {navigation.session.returnPlace ? (
          <button
            className="attention-session-action"
            type="button"
            disabled={navigation.busy || navigation.session.waiting || recording}
            onClick={() => void navigation.session.returnToReview()}
          >
            Return to review
          </button>
        ) : navigation.session.last ? (
          <button
            className="attention-session-action"
            type="button"
            disabled={navigation.busy || navigation.session.waiting || recording}
            onClick={() => void navigation.session.reviewLast()}
          >
            Review last answer
          </button>
        ) : null}
        {navigation.session.skipped.length ? (
          <button
            className="attention-session-action"
            type="button"
            disabled={navigation.busy || navigation.session.waiting || recording}
            onClick={() => {
              navigation.clearNotice()
              void navigation.session.restoreSkipped()
            }}
          >
            Restore skipped questions
          </button>
        ) : null}
      </div>
      {!navigation.session.returnPlace &&
      (navigation.previous || navigation.next || navigation.busy) ? (
        <>
          <button
            type="button"
            data-question-previous
            disabled={!navigation.previous || navigation.busy || recording}
            onClick={() => void navigation.move(-1)}
          >
            Previous question
          </button>
          <button
            type="button"
            data-question-next
            disabled={!navigation.next || navigation.busy || recording}
            onClick={() => void navigation.move(1)}
          >
            Next question
          </button>
        </>
      ) : null}
      {!navigation.session.returnPlace && (navigation.canSkip || navigation.busy) ? (
        <button
          type="button"
          disabled={!navigation.canSkip || navigation.busy || recording}
          onClick={() => (navigation.skipped ? navigation.putBack() : void navigation.skip())}
        >
          {navigation.skipped ? 'Put back in this review' : 'Skip for now'}
        </button>
      ) : null}
      {navigation.busy ? (
        <p role="status">
          {navigation.session.opening ? 'Opening that question…' : 'Loading matching questions…'}
        </p>
      ) : navigation.notice && !navigation.session.returnPlace ? (
        <p role="status">{navigation.notice}</p>
      ) : null}
    </nav>
  )
}

import type { useAttentionNavigation } from '../attentionNavigation'

/** The queue's read-only traversal controls, separate from the full field ribbon. */
export const QuestionNavigation = ({
  navigation,
  recording,
}: {
  navigation: ReturnType<typeof useAttentionNavigation>
  recording: boolean
}) =>
  !navigation.queued && !navigation.busy && !navigation.notice ? null : (
    <nav className="attention-navigation" aria-label="Question navigation">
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
      <button
        type="button"
        disabled={!navigation.next || navigation.busy || recording}
        onClick={() => void navigation.move(1)}
      >
        Skip for now
      </button>
      {navigation.busy ? (
        <p role="status">Loading matching questions…</p>
      ) : navigation.notice ? (
        <p role="status">{navigation.notice}</p>
      ) : null}
    </nav>
  )

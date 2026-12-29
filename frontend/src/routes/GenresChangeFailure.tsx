import { Isolates } from '../components/Isolates'
import { copy } from '../genreList'
import type { useGenreChange } from '../genreList'

/** What a failed change says beside its control; focus stays where it was. */
export function ChangeFailure(props: {
  change: ReturnType<typeof useGenreChange>
  /** The sentence for a change that was not saved, with Try again. */
  notSaved: string
  /** The name a `genre_exists` refusal names. */
  typed?: string
  onRetry: () => void
}) {
  const failure = props.change.failure
  if (!failure) return null
  if (failure.kind === 'field')
    return (
      <p className="genres-field-note" role="alert">
        <Isolates
          text={failure.taken ? copy.isGenre(props.typed ?? '') : failure.text || props.notSaved}
        />
      </p>
    )
  return (
    <div className="covers-failure" role="alert">
      <p>
        <Isolates text={failure.kind === 'conflict' ? copy.conflict : props.notSaved} />
      </p>
      <button
        type="button"
        onClick={failure.kind === 'conflict' ? props.change.reload : props.onRetry}
      >
        {failure.kind === 'conflict' ? copy.reload : copy.retry}
      </button>
    </div>
  )
}

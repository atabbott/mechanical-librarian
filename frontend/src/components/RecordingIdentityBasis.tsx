import type {
  RecordingAdmissionBasisView,
  RecordingIdentityBasisView,
  RecordingMatchBasisView,
  TargetDestination,
} from '../api/http'
import { candidateReference, destinationPhrase, listPhrase } from '../labels'
import { runtimeSentences, titleMatchSentences } from '../recordingMatch'

// The fields book-level evidence can decide, in the order the note names them.
// Narrators come from an audio edition, not the book, so they have a sentence
// of their own (#1642).
const workScopeFields = [
  'series',
  'title',
  'description',
  'genres',
  'publishedDate',
  'cover',
  'narrators',
] as const

const runningTimeMatch = 'Its running time closely matches this audiobook’s.'

// How the matched recording was found when its title differs (#1723). Each
// quoted value is what was searched, isolated so a right-to-left title never
// reorders the sentence around it. Beside the running times (#1300) the
// generic running-time sentence is left off, so it is said once.
function admissionSentence(value: RecordingAdmissionBasisView, timed: boolean) {
  const title = <bdi>{value.searched.title ?? ''}</bdi>
  const runningTime = timed ? null : runningTimeMatch
  switch (value.basis) {
    case 'path_leaf':
      return (
        <>
          Mechanical Librarian found the matched recording by searching with “{title}”, read from
          this folder’s name, which differs from this audiobook’s title. {runningTime}
        </>
      )
    case 'title_tag':
      return (
        <>
          Mechanical Librarian found the matched recording by searching with “{title}”, read from
          the title tag in this audiobook’s audio file, which differs from this audiobook’s title.{' '}
          {runningTime}
        </>
      )
    case 'companion_title':
      return (
        <>
          Mechanical Librarian found the matched recording by searching with “{title}”, the title of
          the EPUB in this folder, which differs from this audiobook’s title. {runningTime}
        </>
      )
    case 'companion_work': {
      const authors = value.searched.authors ?? []
      return (
        <>
          Mechanical Librarian found the matched recording by searching with the title and{' '}
          {authors.length > 1 ? 'authors' : 'author'} of the EPUB in this folder, “{title}” by{' '}
          <bdi>{listPhrase(authors)}</bdi>, because this audiobook’s own title or author is missing
          or incomplete. {runningTime}
        </>
      )
    }
    case 'companion_isbn_work':
      return (
        <>
          Hardcover lists the matched recording as an audio edition of the book with ISBN{' '}
          <bdi>{value.searched.isbn ?? ''}</bdi>, which is stated in the EPUB in this folder.
          {timed ? null : ' The matched recording’s running time closely matches this audiobook’s.'}
        </>
      )
  }
}

// Which title rule matched, then the two running times (#1300). The series
// name is the owner's own title text, isolated like a searched title.
function matchSentences(value: RecordingMatchBasisView) {
  const title =
    value.titleMatch && titleMatchSentences[value.titleMatch](value.source, value.seriesNumbered)
  const [before, after] = title ?? []
  return (
    <>
      {before === undefined ? null : after === undefined ? (
        `${before} `
      ) : (
        <>
          {before}
          <bdi>{value.seriesName ?? ''}</bdi>
          {after}{' '}
        </>
      )}
      {runtimeSentences(value, before !== undefined)}
    </>
  )
}

export function RecordingIdentityBasis({
  value,
  admission = null,
  runtime = null,
  scope,
  offered,
}: {
  value: RecordingIdentityBasisView | null
  /** How the matched recording was found when its title differs (#1723). */
  admission?: RecordingAdmissionBasisView | null
  /** Why the sources admitted the recording, on the case's Evidence (#1300). */
  runtime?: RecordingMatchBasisView | null
  scope: 'work' | 'recording' | null
  /** The fields this case offers; a report with no case offers none. */
  offered: readonly TargetDestination[]
}) {
  if (scope === 'work') {
    // Only the fields this case actually offers are named (#1253, #1286).
    const named = workScopeFields.filter(
      (field) => field !== 'narrators' && offered.includes(field),
    )
    const narrators = offered.includes('narrators')
    const fieldCount = named.length + (narrators ? 1 : 0)
    const sentences = [
      named.length
        ? `The sources matched this work’s book, which supports ${listPhrase(named.map((field) => (field === 'genres' ? 'genre' : destinationPhrase(field))))} choices.`
        : narrators
          ? ''
          : 'The sources matched this work’s book.',
      narrators ? 'A Hardcover audio edition supports a narrator choice.' : '',
      'The exact recording is not known.',
    ]
    return (
      <section className="diagnostic-entry" aria-label="Book match">
        <p>{sentences.filter(Boolean).join(' ')}</p>
        <p>
          {fieldCount === 1
            ? 'Your choice applies only to this field. '
            : fieldCount > 1
              ? 'Your choices apply only to these fields. '
              : ''}
          A book match cannot set this recording’s identifiers, and Automatic does not use it.
        </p>
      </section>
    )
  }
  const source = value ?? admission ?? runtime
  if (source === null) return null
  return (
    <section className="diagnostic-entry" aria-label="How this recording was matched">
      {value !== null ? (
        <p>
          Its chapter timings and structure confirm this recording, since no total running time is
          available.
        </p>
      ) : null}
      {admission !== null ? (
        <p>
          {admissionSentence(admission, runtime !== null)}
          {runtime !== null ? <> {runtimeSentences(runtime, true)}</> : null}
        </p>
      ) : runtime !== null ? (
        <p>{matchSentences(runtime)}</p>
      ) : null}
      <details>
        <summary className="recording-identity-source">Recording source</summary>
        <p>
          {source.provider} · {candidateReference(source.candidate)}
        </p>
      </details>
    </section>
  )
}

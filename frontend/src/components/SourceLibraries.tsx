import { controlId } from '../fieldControls'
import { useCoverReviewerReady } from '../reviewerAccess'
import { usePreparation, useReviewContext } from '../router'
import { hasCoverSwitch, providerLabel, servesKind, servesLibrary } from '../settingsDraft'
import type { Document } from '../settingsDraft'
import { FieldRow } from './FieldRow'

type Source = Document['providers'][number]
type Library = Document['libraries'][number]

// A library gained through several sources is scanned once. Both editors use
// this summary of the same draft, rather than repeating consequences per source.
export const SourceGainSummary = ({ draft, saved }: { draft: Document; saved: Document }) => {
  const gained = draft.libraries.filter((library) =>
    library.provider_connections.some(
      (name) =>
        !saved.libraries
          .find((item) => item.name === library.name)
          ?.provider_connections.includes(name),
    ),
  )
  return gained.length ? <GainedNotes draft={draft} saved={saved} gained={gained} /> : null
}

const GainedNotes = ({
  draft,
  saved,
  gained,
}: {
  draft: Document
  saved: Document
  gained: readonly Library[]
}) => {
  const { http } = useReviewContext()
  const paused = usePreparation().data?.paused
  const reviewerReady = useCoverReviewerReady(http)
  const asksReviewer =
    reviewerReady &&
    gained.some(
      (library) =>
        library.media_kind !== 'audiobook' &&
        draft.providers.some(
          (source) =>
            library.provider_connections.includes(source.name) &&
            !saved.libraries
              .find((item) => item.name === library.name)
              ?.provider_connections.includes(source.name) &&
            servesKind(source.adapter, 'ebook') &&
            hasCoverSwitch(source) &&
            source.cover_enabled,
        ),
    )
  return (
    <div role="group" className="settings-source-notes" aria-label="Source assignment changes">
      {gained.length <= 3 ? (
        <p>{gained.map((library) => library.display_name ?? library.name).join(', ')}</p>
      ) : (
        <details>
          <summary>{gained.length} newly covered libraries</summary>
          <ul>
            {gained.map((library) => (
              <li key={library.name}>{library.display_name ?? library.name}</li>
            ))}
          </ul>
        </details>
      )}
      {paused === undefined ? (
        <p>Preparation status is unavailable. Scan timing will be known when it answers.</p>
      ) : (
        <p>
          {paused
            ? 'Each newly covered library is scanned once when you resume preparation. A large library takes hours or days.'
            : 'Saving scans each newly covered library once. A large library takes hours or days.'}
        </p>
      )}
      {asksReviewer ? (
        <p>
          Each ebook that gains a cover uses one question to the cover reviewer. The total is
          unknown.
        </p>
      ) : null}
    </div>
  )
}

/**
 * The libraries a metadata source is used for, in the source's own record
 * (#1495). It edits the same draft value as Sources in the Libraries section,
 * and also lists a ticked library the source cannot serve, so it can be
 * unticked.
 */
export const SourceLibraries = ({
  source,
  libraries,
  saved,
  onToggle,
}: {
  source: Source
  libraries: readonly Library[]
  saved: readonly Library[]
  onToggle: (library: string, ticked: boolean) => void
}) => {
  const fieldId = `provider.${source.name}.libraries`
  const notesId = controlId(`${fieldId}.notes`)
  const uses = (library: Library | undefined) =>
    library?.provider_connections.includes(source.name) === true
  const listed = libraries.filter(
    (library) => uses(library) || servesLibrary(source.adapter, library.media_kind),
  )
  const before = (library: Library) => uses(saved.find((item) => item.name === library.name))
  const gained = listed.filter((library) => uses(library) && !before(library))
  const lost = libraries.some((library) => !uses(library) && before(library))
  return (
    <FieldRow fieldId={fieldId} group changed={gained.length > 0 || lost} title="Libraries">
      {listed.length ? (
        <>
          <fieldset className="settings-choice" id={controlId(fieldId)} aria-describedby={notesId}>
            <legend>Libraries for {providerLabel(source.adapter)}</legend>
            {listed.map((library) => (
              <label key={library.name}>
                <input
                  type="checkbox"
                  checked={uses(library)}
                  onChange={(event) => onToggle(library.name, event.currentTarget.checked)}
                />
                {library.display_name ?? library.name}
              </label>
            ))}
          </fieldset>
          <div className="settings-source-notes" id={notesId}>
            {listed.some(uses) ? null : <p>Tick a library to use this source.</p>}
          </div>
        </>
      ) : (
        <p className="settings-empty-associations">None of your libraries can use this source.</p>
      )}
    </FieldRow>
  )
}

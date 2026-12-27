import type { ReviewHttp } from '../api/http'
import { controlId } from '../fieldControls'
import { useCoverReviewerReady } from '../reviewerAccess'
import { usePreparation, useReviewContext } from '../router'
import { hasCoverSwitch, providerLabel, servesKind, servesLibrary } from '../settingsDraft'
import type { Document } from '../settingsDraft'
import { FieldRow } from './FieldRow'

type Source = Document['providers'][number]
type Library = Document['libraries'][number]

// What Save starts for the libraries just ticked. Each line waits until the
// page has read what it depends on.
const GainedNotes = ({
  source,
  gained,
  http,
}: {
  source: Source
  gained: readonly Library[]
  http: ReviewHttp
}) => {
  const paused = usePreparation().data?.paused
  const reviewerReady = useCoverReviewerReady(http)
  const paid =
    reviewerReady &&
    gained.some((library) => library.media_kind !== 'audiobook') &&
    servesKind(source.adapter, 'ebook') &&
    hasCoverSwitch(source) &&
    source.cover_enabled
  return (
    <>
      {paused === undefined ? null : (
        <p>
          {paused
            ? 'Preparation is paused, so each newly ticked library is scanned when you resume preparation. A large library takes hours or days.'
            : 'Saving scans each newly ticked library. A large library takes hours or days.'}
        </p>
      )}
      {paid ? (
        <p>
          Each ebook that gains a cover from {providerLabel(source.adapter)} is one paid question to
          the cover reviewer.
        </p>
      ) : null}
    </>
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
  const { http } = useReviewContext()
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
            {gained.length ? <GainedNotes source={source} gained={gained} http={http} /> : null}
          </div>
        </>
      ) : (
        <p className="settings-empty-associations">None of your libraries can use this source.</p>
      )}
    </FieldRow>
  )
}

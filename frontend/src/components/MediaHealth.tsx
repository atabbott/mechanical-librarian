import { Fragment, useId } from 'react'

import type { MediaHealthObservationView, SidecarSetAsideView } from '../api/http'
import {
  candidateReference,
  listPhrase,
  mediaHealthLabels,
  opaqueSource,
  sidecarSetAsideSentence,
} from '../labels'

// An opaque server reference is not a label an owner can read, so it stands
// for the evidence it points at instead of being printed; a provider's record
// is named by its provider. How the recording's own chapters are held is read
// from its files too.
const ownChapters: readonly string[] = ['single_file', 'embedded_concatenated', 'per_track']
const citation = (value: string) =>
  opaqueSource.test(value) || ownChapters.includes(value)
    ? 'local evidence'
    : candidateReference(value)

// A word of a file name too long for a narrow line breaks after a full stop
// before it breaks mid-word. A shorter word keeps breaking at its spaces, so
// "Book.cue" never splits at its extension.
const fileNames = (files: readonly string[]) =>
  listPhrase(files)
    .split(/(\s+)/)
    .flatMap((word) => (word.length > 15 ? word.split(/(?<=\.)/) : [word]))
    .map((part, index, parts) => (
      <Fragment key={index}>
        {parts[index - 1]?.endsWith('.') ? <wbr /> : null}
        {part}
      </Fragment>
    ))

/** Each observation as one list row. File health, a list of many works, leaves
 * out the rule each broke, which would read the same on every row (#1519). */
export function MediaHealthRows({
  observations,
  rules = true,
}: {
  observations: readonly MediaHealthObservationView[]
  rules?: boolean
}) {
  return observations.map((observation, index) => (
    <li key={`${observation.kind}:${String(index)}`}>
      <strong>{mediaHealthLabels[observation.kind]}</strong>
      {observation.observed ? (
        <span>
          {observation.observed}
          {observation.expected ? ` · expected ${observation.expected}` : ''}
        </span>
      ) : null}
      {rules ? <p>{observation.bound}</p> : null}
      <small>Read from {[...new Set(observation.cited.map(citation))].join(', ')}</small>
    </li>
  ))
}

// What is wrong with the media itself, distinct from what the evidence says
// about the work. Every observation names the rule it broke and what it was
// read from, so the section reads as evidence an owner can check rather than
// as a verdict. Shared by every surface that carries the section -- the
// recorded-evidence view, a review case, and a row whose preparation stopped
// -- because one vocabulary read three ways would be three vocabularies. After
// them come the files beside the audio that were set aside, and why (#1795).
export function MediaHealth({
  observations,
  setAside = [],
}: {
  observations: readonly MediaHealthObservationView[]
  setAside?: readonly SidecarSetAsideView[]
}) {
  const heading = useId()
  return (
    <section className="library-work-media-health" aria-labelledby={heading}>
      <h4 id={heading}>Media health</h4>
      <ul>
        <MediaHealthRows observations={observations} />
        {setAside.map((entry) => (
          <li key={`${entry.code}:${entry.field ?? ''}`}>
            <strong>{fileNames(entry.files)}</strong>
            <p>{sidecarSetAsideSentence(entry, entry.files.length)}</p>
          </li>
        ))}
      </ul>
    </section>
  )
}

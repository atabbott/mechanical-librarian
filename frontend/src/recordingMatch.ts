import type { CaseDetailView, RecordingMatchBasisView } from './api/http'
import { formatRunningTime } from './dates'

// Why the sources admitted a case's recording (#1300), in the owner's words.
// Every production the read model can name has its sentence, so a new one
// fails the type check rather than reaching the owner unnamed (#1286).

type TitleMatch = NonNullable<RecordingMatchBasisView['titleMatch']>

const subject = 'The matched recording’s title'

// A pair holds the text before and after the series name, which the
// component isolates in a <bdi>; a single string names no series. `numbered`
// says the rung removed the series' number with its name.
export const titleMatchSentences = {
  band_parenthesized_series_name: (source: string, numbered: boolean) => [
    `${subject} matches this audiobook’s once the series name “`,
    numbered
      ? `” and its number in brackets are removed, and ${source} lists the recording in that series.`
      : `” in brackets is removed, and ${source} lists the recording in that series.`,
  ],
  band_order_inverted_series_prefix: (source: string) => [
    `${subject} matches this audiobook’s once the series name “`,
    `” and its number before the title are removed, and ${source} lists the recording in that series.`,
  ],
  band_initials_fold: () => [
    `${subject} matches this audiobook’s, and the author names match once full stops and spaces in initials are ignored.`,
  ],
  band_corroborated_title_relation: () => [
    `${subject} is close to this audiobook’s, and the narrator or series position agrees.`,
  ],
  local_audiobook_unabridged: () => [
    `${subject} matches this audiobook’s once “(Unabridged)” is removed.`,
  ],
  provider_associated_series_suffix: () => [
    `${subject} matches this audiobook’s once the series name and book number after the colon are removed.`,
  ],
  author_prefix_then_underscores: () => [
    `${subject} matches this audiobook’s once the author’s name at the start is removed and underscores are read as spaces.`,
  ],
  latin_combining_marks: () => [
    `${subject} and author names match this audiobook’s once accents are ignored.`,
  ],
  script_spelling: () => [
    `${subject} and author names match this audiobook’s once different spellings such as “ö” and “oe” are read as the same.`,
  ],
} as const satisfies Record<
  TitleMatch,
  (source: string, numbered: boolean) => readonly [string, string?]
>

const seriesProductions: ReadonlySet<TitleMatch> = new Set([
  'band_parenthesized_series_name',
  'band_order_inverted_series_prefix',
])

const duration = (seconds: number) => formatRunningTime(String(seconds)) ?? ''

/** The running-time sentences. `named` says an earlier sentence named the matched recording. */
export const runtimeSentences = (value: RecordingMatchBasisView, named: boolean) =>
  [
    `${value.source} gives ${named ? 'it' : 'the matched recording'} a running time of ${duration(value.providerSeconds)}, and this audiobook runs ${duration(value.fileSeconds)}.`,
    value.wholeMinutes
      ? `${value.source} gives whole minutes, so with up to 59 seconds added they are within ${String(value.bandSeconds)} seconds of each other.`
      : `They are within ${String(value.bandSeconds)} seconds of each other.`,
  ].join(' ')

export interface SeriesSetAside {
  name: string
  /** The title loses the series' number with its name. */
  numbered: boolean
  /** The work's Series already names it. */
  kept: boolean
}

/**
 * The series name a title choice would remove: the case's recording matched
 * once a band rung removed it from the title, and no Series choice is offered.
 */
export const seriesSetAside = (detail: CaseDetailView): SeriesSetAside | null => {
  const basis = detail.recordingMatchBasis
  if (!basis?.titleMatch || !seriesProductions.has(basis.titleMatch) || !basis.seriesName)
    return null
  const seriesOffered = detail.fields.some(
    (field) => field.destination === 'series' && field.proposedValues.length > 0,
  )
  return seriesOffered
    ? null
    : { name: basis.seriesName, numbered: basis.seriesNumbered, kept: basis.seriesKept }
}

const wordCharacter = /[\p{L}\p{M}\p{N}]/u

/**
 * Whether a proposed title leaves out the series name, case aside. The name
 * counts as kept only as whole words: "It" is not kept inside "City".
 */
export const titleDropsSeries = (title: string, series: string) => {
  const text = title.toLocaleLowerCase('en')
  const name = series.toLocaleLowerCase('en')
  if (name === '') return false
  for (let at = text.indexOf(name); at !== -1; at = text.indexOf(name, at + 1)) {
    const before = text.charAt(at - 1)
    const after = text.charAt(at + name.length)
    if (!wordCharacter.test(before) && !wordCharacter.test(after)) return false
  }
  return true
}

/**
 * The Title card line, as the text before and after the series name, which
 * the card isolates in a <bdi> as Evidence does.
 */
export const seriesSetAsideLine = ({ numbered, kept }: SeriesSetAside) =>
  [
    'Choosing this removes “',
    `”${numbered ? ' and its number' : ''} from the title${
      kept ? '. Series already has that name.' : ', and no choice here adds that name to Series.'
    }`,
  ] as const

import { describe, expect, it } from 'vitest'

import {
  AUDIO_SURFACES,
  CLAIM_BASES,
  CLAIM_KINDS,
  COVER_HISTORY_OUTCOMES,
  COVER_SOURCE_KINDS,
  DESCRIPTION_STATES,
  FIELD_STATES,
  MEDIA_HEALTH_KINDS,
  MEDIA_KINDS,
  PREPARATION_FAILURE_STAGES,
  PREPARATION_FAILURE_STATUSES,
  PROVIDER_QUERY_KINDS,
  PROVIDER_STATUSES,
  SCAN_STATES,
  PREVIEW_DISPOSITIONS,
  SUSPENSION_REASONS,
  TARGET_DESTINATIONS,
  TRANSITION_OUTCOMES,
} from '../src/api/http'
import type { TargetDestination } from '../src/api/http'
import {
  audioSurfaceLabels,
  candidateReference,
  choiceRequestReasons,
  claimBasisLabels,
  claimKindLabels,
  coverHistoryLabels,
  coverNoteLabel,
  coverSourceLabels,
  destinationLabel,
  destinationPhrase,
  inSentence,
  sidecarSetAsideSentence,
  writeHoldSubject,
  fieldStateLabels,
  fieldObservationText,
  languageName,
  observationText,
  lookupLabels,
  materialComparisonReasons,
  materialReasonLabel,
  mediaHealthLabels,
  mediaKindLabels,
  preparationStageLabels,
  preparationStatusLabels,
  scanStateLabels,
  previewDispositionLabels,
  sourceStatusLabels,
  transitionLabels,
  writeHoldReasons,
  writeStateLabels,
  coverReasonLine,
} from '../src/labels'

// Each closed code family beside the map that names it for the owner.
const families: readonly (readonly [
  string,
  readonly string[],
  Readonly<Record<string, string>>,
])[] = [
  [
    'destination',
    TARGET_DESTINATIONS,
    Object.fromEntries(TARGET_DESTINATIONS.map((code) => [code, destinationLabel(code)])),
  ],
  ['media kind', MEDIA_KINDS, mediaKindLabels],
  ['media health', MEDIA_HEALTH_KINDS, mediaHealthLabels],
  ['lookup', PROVIDER_QUERY_KINDS, lookupLabels],
  ['source status', PROVIDER_STATUSES, sourceStatusLabels],
  ['claim kind', CLAIM_KINDS, claimKindLabels],
  ['claim basis', CLAIM_BASES, claimBasisLabels],
  ['field state', FIELD_STATES, fieldStateLabels],
  ['audio surface', AUDIO_SURFACES, audioSurfaceLabels],
  ['preparation status', PREPARATION_FAILURE_STATUSES, preparationStatusLabels],
  ['preparation stage', PREPARATION_FAILURE_STAGES, preparationStageLabels],
  ['write hold', SUSPENSION_REASONS, writeHoldReasons],
  ['scan state', SCAN_STATES, scanStateLabels],
  ['write state', DESCRIPTION_STATES, writeStateLabels],
  ['preview disposition', PREVIEW_DISPOSITIONS, previewDispositionLabels],
  ['transition', TRANSITION_OUTCOMES, transitionLabels],
  ['cover history', COVER_HISTORY_OUTCOMES, coverHistoryLabels],
  ['cover source', COVER_SOURCE_KINDS, coverSourceLabels],
]

// What the removed fallbacks printed: `publishedYear` → `Published year`,
// `no_match` → `No match`.
const mechanical = (code: string) => {
  const words = code
    .replace(/([a-z])([A-Z])/gu, '$1 $2')
    .replaceAll('_', ' ')
    .toLowerCase()
  return `${words.slice(0, 1).toUpperCase()}${words.slice(1)}`
}

describe('owner labels (#1286)', () => {
  it.each(families)('names every closed %s code, and only those', (_family, codes, labels) => {
    expect(Object.keys(labels).sort()).toEqual([...codes].sort())
    for (const code of codes) expect(labels[code]?.trim()).not.toBe('')
  })

  it.each(families)('never reads a %s code as the code itself', (_family, codes, labels) => {
    for (const code of codes.filter((value) => /[_A-Z]/u.test(value)))
      expect(labels[code]).not.toBe(code)
    for (const label of Object.values(labels)) expect(label).not.toMatch(/_/u)
  })

  it('replaces every mechanical misreading the removed fallbacks produced', () => {
    // Many codes are plain English once spaced (`no_match` is `No match`), so
    // the rule is not that a label differs from its sentence-cased code; it is
    // that no code is turned into words mechanically. These are the
    // misreadings that reached the owner: acronyms and camel-cased fields.
    for (const code of ['isbn', 'asin', 'publishedYear', 'publishedDate'] as const)
      expect(destinationLabel(code)).not.toBe(mechanical(code))
    expect(claimBasisLabels.package_metadata).not.toBe(mechanical('package_metadata'))
    expect(mediaKindLabels.epub).not.toBe(mechanical('epub'))
    expect(sourceStatusLabels.insufficient_input).not.toBe(mechanical('insufficient_input'))
    expect(writeHoldReasons.unexpected_effect_behavior).not.toBe(
      mechanical('unexpected_effect_behavior'),
    )
  })

  it("names a Kindle file and its header in the owner's words (#751)", () => {
    expect(mediaKindLabels.azw3).toBe('Ebook (AZW3)')
    expect(mediaKindLabels.mobi).toBe('Ebook (MOBI)')
    expect(claimBasisLabels.kindle_header).toBe('Kindle file metadata')
  })

  it('fails the type check for a map that misses a code', () => {
    const missing = {
      title: 'Title',
      subtitle: 'Subtitle',
      authors: 'Authors',
      narrators: 'Narrators',
      series: 'Series',
      genres: 'Genres',
      publishedYear: 'Publication year',
      publishedDate: 'Publication date',
      publisher: 'Publisher',
      description: 'Description',
      isbn: 'ISBN',
      asin: 'ASIN',
      language: 'Language',
      explicit: 'Explicit content',
      tags: 'Tags',
      // @ts-expect-error a destination map without `cover` does not satisfy the closed set
    } satisfies Record<TargetDestination, string>
    expect(Object.keys(missing)).not.toContain('cover')
  })

  it('keeps acronyms in capitals inside a sentence and lowers other names', () => {
    expect(destinationLabel('isbn')).toBe('ISBN')
    expect(destinationLabel('publishedYear')).toBe('Publication year')
    expect(destinationPhrase('isbn')).toBe('ISBN')
    expect(destinationPhrase('asin')).toBe('ASIN')
    expect(destinationPhrase('publishedDate')).toBe('publication date')
    expect(`Which ${destinationPhrase('isbn')} should this work use?`).toBe(
      'Which ISBN should this work use?',
    )
  })

  it('keeps an acronym label in capitals inside a sentence', () => {
    expect(inSentence('ASIN')).toBe('ASIN')
    expect(inSentence('Series position')).toBe('series position')
  })

  it('says which field files beside the audio disagreed on, and how many lost it (#1795)', () => {
    const disagree = (field: string, count: number) =>
      sidecarSetAsideSentence(
        {
          code: 'sidecars_disagree',
          field: field as never,
          files: Array.from({ length: count }, (_, index) => `${String(index)}.opf`),
        },
        count,
      )
    expect(
      [
        'asin',
        'contributor',
        'series',
        'series_sequence',
        'performance_type',
        'language',
        'description',
      ].map((field) => disagree(field, 2)),
    ).toEqual(
      [
        'ASIN',
        'narrators',
        'series',
        'series position',
        'performance',
        'language',
        'description',
      ].map(
        (phrase) => `The two files disagree on the ${phrase}, so neither file’s value was used.`,
      ),
    )
    expect(disagree('series', 3)).toBe(
      'These files disagree on the series, so no file’s value was used.',
    )
  })

  it('names the field a write hold stops, or every write for a connection hold (#2188)', () => {
    expect(writeHoldSubject('cover')).toBe('Writes to the cover')
    expect(writeHoldSubject('isbn')).toBe('Writes to the ISBN')
    expect(writeHoldSubject(null)).toBe('Writes')
    expect(writeHoldSubject('unknown')).toBe('Writes')
  })

  it('names a provider reference by its provider and leaves other text as it is', () => {
    expect(candidateReference('audible-product-B0SYNE7P1K')).toBe('Audible product B0SYNE7P1K')
    expect(candidateReference('open-library-work-OL1W')).toBe('Open Library work OL1W')
    expect(candidateReference('recording-1')).toBe('recording-1')
    expect(candidateReference(`hardcover-work-${'x'.repeat(200)}`)).toHaveLength(158)
  })

  it('reads an unknown cover note as one neutral sentence, never as its code', () => {
    expect(coverNoteLabel('source_timeout')).toBe('The source did not answer in time')
    expect(coverNoteLabel('a_future_reason')).toBe('Another cover rule applies')
  })

  it.each([
    ['en', 'English (en)'],
    ['en-GB', 'British English (en-GB)'],
    ['eng', 'English (eng)'],
    // Already a name, not a tag: shown as it is.
    ['English', 'English'],
    // Tag-shaped but not a language the runtime can name.
    ['xx-invalid', 'xx-invalid'],
    ['', ''],
  ])('renders the language value %j through Intl.DisplayNames as %j', (value, shown) => {
    expect(languageName(value)).toBe(shown)
  })

  // One language tag reads one way on every page, region and script included
  // (#1286 L1); the server's observation text stays literal. The value comes
  // from the row's own member, never from the sentence's words (#1802).
  it.each([
    ['Language: en', 'en', 'Language: English (en)'],
    ['Language: pt-BR', 'pt-BR', 'Language: Brazilian Portuguese (pt-BR)'],
    ['Language: en-GB', 'en-GB', 'Language: British English (en-GB)'],
    ['Language: zh-Hant', 'zh-Hant', 'Language: Traditional Chinese (zh-Hant)'],
    [
      'Language: fr. Not offered as a choice.',
      'fr',
      'Language: French (fr). Not offered as a choice.',
    ],
    // A reworded sentence still names the value where it stands.
    [
      'Recorded language pt-BR; not offered as a choice.',
      'pt-BR',
      'Recorded language Brazilian Portuguese (pt-BR); not offered as a choice.',
    ],
    // Only the first whole word is the value; the later "as" is a word.
    [
      'Language: as. Not offered as a choice.',
      'as',
      'Language: Assamese (as). Not offered as a choice.',
    ],
    // Undetermined keeps its tag; the observation already says so.
    ['Language: und', 'und', 'Language: und'],
    [
      'Language: UND. Not offered as a choice. The language is not known.',
      'UND',
      'Language: UND. Not offered as a choice. The language is not known.',
    ],
    // Not a tag, or not a language row: shown as it is.
    ['Language: English', 'English', 'Language: English'],
    ['Language: not a tag', 'not a tag', 'Language: not a tag'],
    ['Title: en', null, 'Title: en'],
    // Negative controls: a row that states no language is not read for one,
    // and a value the sentence does not hold as a word changes nothing.
    ['Language: pt-BR', null, 'Language: pt-BR'],
    ['A language not stated here.', 'fr', 'A language not stated here.'],
    ['Language: often', 'en', 'Language: often'],
  ])('reads the observation %j stating %j as %j', (observation, language, shown) => {
    expect(observationText({ observation, language })).toBe(shown)
  })
})

describe('field observation text (#1894)', () => {
  it.each([
    // Its own field's prefix goes: the heading above already names the field.
    ['Title: A Book', null, 'title', 'A Book'],
    [
      'ISBN: 9781250077004. Not offered as a choice. It belongs to one edition.',
      null,
      'isbn',
      '9781250077004. Not offered as a choice. It belongs to one edition.',
    ],
    // The language is named first, then the prefix goes.
    ['Language: en', 'en', 'language', 'English (en)'],
    // Negative control: a prefix naming another field stays.
    ['Subtitle: A Story', null, 'title', 'Subtitle: A Story'],
    ['Title: en', null, 'language', 'Title: en'],
    // Text without a prefix, or with the label only mid-sentence, is left alone.
    ['A Book', null, 'title', 'A Book'],
    ['The Title: A Book', null, 'title', 'The Title: A Book'],
  ] as const)('reads %j stating %j under %j as %j', (observation, language, destination, shown) => {
    expect(fieldObservationText({ observation, language }, destination as TargetDestination)).toBe(
      shown,
    )
  })
})

describe('optional choice conditions (#1557)', () => {
  it('leaves off exactly the conditions that ask the owner to choose', () => {
    const asking = materialComparisonReasons.filter((code) =>
      /yourself|needs you/u.test(materialReasonLabel(code) ?? ''),
    )
    expect([...choiceRequestReasons].sort()).toEqual([...asking].sort())
  })
})

describe('cover reason lines (#1866)', () => {
  const base = { audiobook: false, before: null, after: null, language: null }
  it.each([
    [true, 'Audiobookshelf had no image for the cover.'],
    [false, 'Mechanical Librarian could not read the previous cover.'],
  ])('says why an unreadable cover was switched when filled is %j', (filled, line) => {
    expect(coverReasonLine('unreadable', { ...base, filled })).toBe(line)
  })
  it('leaves a fill out of every other reason', () => {
    expect(coverReasonLine('edition_preference', { ...base, filled: true })).toBe(
      "A cover from this book's edition.",
    )
  })
})

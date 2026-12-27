// Why a review case's recording was accepted (#1300): the running times beside
// each other on Evidence, the title rule that matched, and the title card that
// says when choosing it removes the series name.

import { render, screen, within } from '@testing-library/react'
import { beforeAll, describe, expect, it, vi } from 'vitest'

import type {
  CaseDetailView,
  RecordingAdmissionBasisView,
  RecordingMatchBasisView,
  ReviewFieldView as ReviewField,
  ReviewHttp,
} from '../src/api/http'
import { RecordingIdentityBasis } from '../src/components/RecordingIdentityBasis'
import { seriesSetAside, titleDropsSeries } from '../src/recordingMatch'
import { createHttp, detail, loadRouteModules, renderRoute } from './fixtures'

beforeAll(loadRouteModules)

const basis = (over: Partial<RecordingMatchBasisView> = {}): RecordingMatchBasisView => ({
  provider: 'catalogue',
  candidate: 'audible-product-B0SYNE7P1K',
  source: 'Audible',
  fileSeconds: 58244,
  providerSeconds: 58200,
  bandSeconds: 90,
  wholeMinutes: false,
  titleMatch: 'band_parenthesized_series_name',
  seriesName: 'Example Saga',
  seriesNumbered: false,
  seriesKept: false,
  ...over,
})

const note = () => screen.getByRole('region', { name: 'How this recording was matched' })

const renderBasis = (
  runtime: RecordingMatchBasisView,
  admission: RecordingAdmissionBasisView | null = null,
) =>
  render(
    <RecordingIdentityBasis
      value={null}
      admission={admission}
      runtime={runtime}
      scope="recording"
      offered={[]}
    />,
  )

const runtimeLine =
  'Audible gives it a running time of 16 h 10 min, and this audiobook runs 16 h 11 min. They are within 90 seconds of each other.'

describe('the running-time and title sentences', () => {
  it.each([
    [
      'band_parenthesized_series_name',
      'The matched recording’s title matches this audiobook’s once the series name “Example Saga” in brackets is removed, and Audible lists the recording in that series.',
    ],
    [
      'band_order_inverted_series_prefix',
      'The matched recording’s title matches this audiobook’s once the series name “Example Saga” and its number before the title are removed, and Audible lists the recording in that series.',
    ],
  ] as const)('names the series %s removed, then the running times', (titleMatch, sentence) => {
    renderBasis(
      basis({ titleMatch, seriesNumbered: titleMatch !== 'band_parenthesized_series_name' }),
    )
    expect(note()).toHaveTextContent(`${sentence} ${runtimeLine}`)
    // The series name is the owner's own text, isolated from the sentence.
    expect(note().querySelector('bdi')).toHaveTextContent('Example Saga')
  })

  it('says the number in brackets went with the series name', () => {
    renderBasis(basis({ seriesNumbered: true }))
    expect(note()).toHaveTextContent(
      `The matched recording’s title matches this audiobook’s once the series name “Example Saga” and its number in brackets are removed, and Audible lists the recording in that series. ${runtimeLine}`,
    )
    expect(note().querySelector('bdi')).toHaveTextContent('Example Saga')
  })

  it.each([
    [
      'band_initials_fold',
      'The matched recording’s title matches this audiobook’s, and the author names match once full stops and spaces in initials are ignored.',
    ],
    [
      'band_corroborated_title_relation',
      'The matched recording’s title is close to this audiobook’s, and the narrator or series position agrees.',
    ],
    [
      'local_audiobook_unabridged',
      'The matched recording’s title matches this audiobook’s once “(Unabridged)” is removed.',
    ],
    [
      'provider_associated_series_suffix',
      'The matched recording’s title matches this audiobook’s once the series name and book number after the colon are removed.',
    ],
    [
      'author_prefix_then_underscores',
      'The matched recording’s title matches this audiobook’s once the author’s name at the start is removed and underscores are read as spaces.',
    ],
    [
      'latin_combining_marks',
      'The matched recording’s title and author names match this audiobook’s once accents are ignored.',
    ],
    [
      'script_spelling',
      'The matched recording’s title and author names match this audiobook’s once different spellings such as “ö” and “oe” are read as the same.',
    ],
  ] as const)('reads %s', (titleMatch, sentence) => {
    renderBasis(basis({ titleMatch, seriesName: null }))
    expect(note()).toHaveTextContent(`${sentence} ${runtimeLine}`)
  })

  it('names the matched recording when no title rule is said', () => {
    renderBasis(basis({ titleMatch: null, seriesName: null }))
    expect(note()).toHaveTextContent(
      'Audible gives the matched recording a running time of 16 h 10 min, and this audiobook runs 16 h 11 min. They are within 90 seconds of each other.',
    )
    expect(note()).not.toHaveTextContent('title')
  })

  it('says when only the whole-minute reading agrees', () => {
    renderBasis(
      basis({ titleMatch: null, seriesName: null, fileSeconds: 58330, wholeMinutes: true }),
    )
    expect(note()).toHaveTextContent(
      'Audible gives the matched recording a running time of 16 h 10 min, and this audiobook runs 16 h 12 min. Audible gives whole minutes, so with up to 59 seconds added they are within 90 seconds of each other.',
    )
  })

  it('says the running time once beside an alternative route', () => {
    renderBasis(basis({ titleMatch: null, seriesName: null }), {
      basis: 'path_leaf',
      searched: { title: 'Dune', authors: null, isbn: null },
      provider: 'catalogue',
      candidate: 'audible-product-B0SYNE7P1K',
    })
    expect(note()).toHaveTextContent(
      `Mechanical Librarian found the matched recording by searching with “Dune”, read from this folder’s name, which differs from this audiobook’s title. ${runtimeLine}`,
    )
    expect(note()).not.toHaveTextContent('closely matches')
  })
})

const title = detail.fields[0]
if (!title) throw new Error('the detail fixture has a title field')
const decorated: ReviewField = {
  ...title,
  currentValue: 'Plain Work (Example Saga)',
  currentRaw: 'Plain Work (Example Saga)',
  proposedValues: [{ kind: 'text', value: 'Plain Work' }],
}
const bandCase = (over: Partial<CaseDetailView> = {}): CaseDetailView => ({
  ...detail,
  target: { ...detail.target, mediaKind: 'm4b' as const },
  audiobookReviewScope: 'recording' as const,
  recordingMatchBasis: basis(),
  fields: [decorated],
  ...over,
})

describe('the series a title choice removes', () => {
  it('is named for a band series production with no Series choice', () => {
    expect(seriesSetAside(bandCase())).toEqual({
      name: 'Example Saga',
      numbered: false,
      kept: false,
    })
  })

  it.each([
    [
      'an exact title',
      bandCase({ recordingMatchBasis: basis({ titleMatch: null, seriesName: null }) }),
    ],
    ['no basis', bandCase({ recordingMatchBasis: null })],
    [
      'a Series choice offered',
      bandCase({
        fields: [
          decorated,
          {
            ...title,
            destination: 'series',
            proposedValues: [{ kind: 'series', value: [{ name: 'Example Saga', sequence: '1' }] }],
          },
        ],
      }),
    ],
  ])('is not named for %s', (_label, value) => {
    expect(seriesSetAside(value)).toBeNull()
  })
})

describe('whether a title drops the series name', () => {
  it.each([
    ['City', 'It', true],
    ['City (It)', 'It', false],
    ['Plain Work (Example Saga)', 'example saga', false],
    ['Plain Work', 'Example Saga', true],
    ['Example Sagas', 'Example Saga', true],
  ])('%s with series %s: %s', (title, series, drops) => {
    expect(titleDropsSeries(title, series)).toBe(drops)
  })
})

describe('the case views', () => {
  const http = (value: CaseDetailView): ReviewHttp => ({
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => value),
  })

  it('shows the running times on Evidence', async () => {
    renderRoute('/review/case-1?field=title&subview=evidence', http(bandCase()))
    const section = await screen.findByRole('region', { name: 'How this recording was matched' })
    expect(section).toHaveTextContent(runtimeLine)
    expect(within(section).getByText('Recording source')).toBeVisible()
  })

  it('leaves Library’s Recording match as it was', async () => {
    renderRoute('/library?lens=all&preview=case-1', http(bandCase()))
    expect(await screen.findByRole('navigation', { name: 'Review fields' })).toBeVisible()
    expect(screen.queryByRole('region', { name: 'Recording match' })).toBeNull()
  })

  it('says on the title card that choosing it removes the series name', async () => {
    renderRoute('/library?lens=all&preview=case-1', http(bandCase()))
    const radio = await screen.findByRole('radio', { name: 'Choose proposed value: Plain Work' })
    const line =
      'Choosing this removes “Example Saga” from the title, and no choice here adds that name to Series.'
    expect(radio).toHaveTextContent(line)
    expect(radio).toHaveAccessibleDescription(line)
    // The series name is isolated, as on Evidence (#1300).
    expect(within(radio).getByText('Example Saga').tagName).toBe('BDI')
    const current = screen.getByRole('radio', { name: /^Choose current value/u })
    expect(current).not.toHaveTextContent('Choosing this removes')
  })

  it('says when the work’s Series already has the name', async () => {
    renderRoute(
      '/library?lens=all&preview=case-1',
      http(bandCase({ recordingMatchBasis: basis({ seriesKept: true }) })),
    )
    const radio = await screen.findByRole('radio', { name: 'Choose proposed value: Plain Work' })
    expect(radio).toHaveAccessibleDescription(
      'Choosing this removes “Example Saga” from the title. Series already has that name.',
    )
  })

  it.each([
    [
      false,
      'Choosing this removes “Example Saga” and its number from the title, and no choice here adds that name to Series.',
    ],
    [
      true,
      'Choosing this removes “Example Saga” and its number from the title. Series already has that name.',
    ],
  ])('says the number goes too (series kept: %s)', async (seriesKept, line) => {
    renderRoute(
      '/library?lens=all&preview=case-1',
      http(
        bandCase({
          recordingMatchBasis: basis({ seriesNumbered: true, seriesKept }),
          fields: [
            {
              ...decorated,
              currentValue: 'Plain Work (Example Saga, Book 3)',
              currentRaw: 'Plain Work (Example Saga, Book 3)',
            },
          ],
        }),
      ),
    )
    const radio = await screen.findByRole('radio', { name: 'Choose proposed value: Plain Work' })
    expect(radio).toHaveAccessibleDescription(line)
  })

  it('says nothing on a title card that keeps the series name', async () => {
    renderRoute(
      '/library?lens=all&preview=case-1',
      http(
        bandCase({
          fields: [
            {
              ...decorated,
              proposedValues: [{ kind: 'text', value: 'Plain Work (Example Saga)' }],
            },
          ],
        }),
      ),
    )
    const radio = await screen.findByRole('radio', {
      name: 'Choose proposed value: Plain Work (Example Saga)',
    })
    expect(radio).not.toHaveTextContent('Choosing this removes')
  })
})

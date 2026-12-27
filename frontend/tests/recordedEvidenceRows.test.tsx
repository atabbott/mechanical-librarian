// A work's Recorded evidence reads a performance as a word, and two claims
// that would read the same show as one row (#2073).

import { screen, within } from '@testing-library/react'
import { beforeAll, describe, expect, it, vi } from 'vitest'

import type { ReportDetailView, ReportEvidenceView, ReviewHttp } from '../src/api/http'
import { createHttp, library, renderRoute, loadRouteModules } from './fixtures'

beforeAll(loadRouteModules)

const claim = (overrides: Partial<ReportEvidenceView>): ReportEvidenceView => ({
  basis: 'target_metadata',
  passage: null,
  kind: 'performance_type',
  role: null,
  state: 'valid',
  value: 'dramatized',
  ...overrides,
})

const renderEvidence = async (
  evidence: ReportEvidenceView[],
  overrides: Partial<ReportDetailView> = {},
) => {
  const firstWork = library.works[0]
  if (!firstWork) throw new Error('library fixture requires one work')
  const baseWork = { ...firstWork }
  delete baseWork.reviewCaseId
  const recorded = {
    ...baseWork,
    id: 'library_work_audio',
    workId: 'library_work_audio',
    title: 'Recorded work',
    mediaKind: 'm4b' as const,
    attentionCount: 0,
    attention: 'no_attention_needed' as const,
    detailUrl: '/api/v1/library/report?connection=primary&library=audio&item=item-9',
    detailKind: 'report' as const,
    summary: {
      state: 'no_decision_recorded' as const,
      reason: 'No review decision is recorded.',
      fields: [],
    },
    preparation: null,
  }
  const detail: ReportDetailView = {
    chapters: [],
    chaptersTruncated: false,
    connection: 'primary',
    coverPresent: false,
    coverSurface: null,
    evidence,
    evidenceTruncated: false,
    item: 'item-9',
    library: 'audio',
    mediaHealth: [],
    sidecarsSetAside: [],
    mediaKind: 'm4b',
    providerSources: [],
    providerEvidence: [],
    providerEvidenceTruncated: false,
    audiobookReviewScope: 'recording',
    recordingIdentityBasis: null,
    recordingAdmissionBasis: null,
    reportId: 'report_' + 'a'.repeat(64),
    title: 'Recorded work',
    ...overrides,
  }
  renderRoute('/library?lens=all&work=library_work_audio', {
    ...createHttp(),
    getReportDetail: vi.fn<ReviewHttp['getReportDetail']>(async () => detail),
    getLibrary: vi.fn(async () => ({ ...library, works: [...library.works, recorded] })),
  })
  const region = await screen.findByRole('region', { name: 'Recorded evidence' })
  return within(region)
    .getAllByRole('definition')
    .map((value) => [value.previousElementSibling?.textContent, value.textContent])
}

describe('Recorded evidence rows', () => {
  it('shows Media health when files beside the audio were set aside and nothing else', async () => {
    await renderEvidence([claim({})], {
      sidecarsSetAside: [{ code: 'target_record', field: null, files: ['metadata.json'] }],
    })
    const section = screen.getByRole('region', { name: 'Media health' })
    expect(within(section).getByRole('listitem')).toHaveTextContent(
      'metadata.jsonNot used because Audiobookshelf writes it from its own record of this audiobook.',
    )
  })

  it('shows no Media health when nothing was set aside and nothing is wrong', async () => {
    await renderEvidence([claim({})])
    expect(screen.queryByRole('region', { name: 'Media health' })).toBeNull()
  })

  it('shows two dramatisations the record states differently as one Dramatised row', async () => {
    const rows = await renderEvidence([claim({}), claim({})])
    expect(rows).toEqual([['Performance', 'DramatisedAudiobookshelf record']])
  })

  it('reads each performance value as a word and keeps different values apart', async () => {
    const rows = await renderEvidence([
      claim({ value: 'unabridged', basis: 'embedded_tag' }),
      claim({ value: 'abridged', basis: 'embedded_tag' }),
      claim({ value: 'dramatized', basis: 'embedded_tag' }),
      claim({ value: 'full_cast', basis: 'embedded_tag' }),
      claim({ value: 'dramatized' }),
    ])
    expect(rows).toEqual([
      ['Performance', 'UnabridgedAudio file tags'],
      ['Performance', 'AbridgedAudio file tags'],
      ['Performance', 'DramatisedAudio file tags'],
      ['Performance', 'Full castAudio file tags'],
      ['Performance', 'DramatisedAudiobookshelf record'],
    ])
  })

  it('keeps a performance it cannot trust as its recorded text', async () => {
    const rows = await renderEvidence([claim({ state: 'malformed', value: 'dramatized' })])
    expect(rows).toEqual([['Performance', 'dramatizedAudiobookshelf record · Unreadable']])
  })

  it('quotes the first passage a value was read from, on its one row', async () => {
    const isbn = { kind: 'isbn', value: '0306406152', basis: 'opening_matter' } as const
    const rows = await renderEvidence([
      claim(isbn),
      claim({ ...isbn, passage: 'ISBN 0306406152 (ebook)' }),
      claim({ ...isbn, passage: 'ISBN 0306406152 (print)' }),
    ])
    expect(rows).toEqual([['ISBN', '0306406152Opening pages: “ISBN 0306406152 (ebook)”']])
  })

  it('shows any other kind of claim that reads the same once, in its first place', async () => {
    const rows = await renderEvidence([
      claim({ kind: 'genre', value: 'Fantasy' }),
      claim({ kind: 'creator', value: 'Ann Author' }),
      claim({ kind: 'genre', value: 'Fantasy' }),
      claim({ kind: 'genre', value: 'Fantasy', basis: 'embedded_tag' }),
    ])
    expect(rows).toEqual([
      ['Genre', 'FantasyAudiobookshelf record'],
      ['Author', 'Ann AuthorAudiobookshelf record'],
      ['Genre', 'FantasyAudio file tags'],
    ])
  })
})

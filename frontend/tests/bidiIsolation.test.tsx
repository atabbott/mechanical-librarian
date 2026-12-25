// ADR-0018: titles and names may hold invisible direction marks, kept as the
// library or a source spells them. Every screen shows such a value isolated
// in its own <bdi>, so a trailing right-to-left mark never moves the
// punctuation or words beside it (the security review's condition).
import { screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import type { CoversView, CoverWorkView, OwnerLinkView, ReviewHttp } from '../src/api/http'
import {
  activity,
  createHttp,
  detail,
  library,
  loadRouteModules,
  readHistory,
  renderRoute,
} from './fixtures'
import { card, withLinkView } from './findThisBookFixtures'
import { caseHistory, historyDecisionItem } from './wireFixtures'

beforeAll(loadRouteModules)

const RLM = '\u200f'
const marked = `A Book${RLM}`
const markedCurrent = `Old title${RLM}`

// The <bdi> elements under `root` whose whole text is `text`.
const isolates = (root: ParentNode, text: string) =>
  [...root.querySelectorAll('bdi')].filter((node) => node.textContent === text)

describe('values with a direction mark are isolated (ADR-0018)', () => {
  it('isolates the title in the Library row, the selected-work header and the current value', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => ({
        ...library,
        works: library.works.map((work) => ({ ...work, title: marked, authors: ['Ada Example'] })),
      })),
      getCaseDetail: vi.fn(async () => ({
        ...detail,
        title: marked,
        authors: ['Ada Example'],
        fields: detail.fields.map((field) => ({
          ...field,
          currentValue: markedCurrent,
          currentRaw: markedCurrent,
        })),
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)
    const header = (await screen.findByRole('heading', { level: 2, name: marked })).closest(
      'header',
    )
    if (!header) throw new Error('the selected work has a header')
    // The header's title, and the author beside the library and medium.
    expect(isolates(header, marked)).toHaveLength(1)
    expect(isolates(header, marked)[0]?.parentElement?.tagName).toBe('H2')
    expect(isolates(header, 'Ada Example')).toHaveLength(1)
    const row = document.querySelector('.library-work-title')
    if (!row) throw new Error('the work has a Library row')
    expect(isolates(row, marked)).toHaveLength(1)
    // The current value's card names the marked value inside its own <bdi>.
    const card = await screen.findByRole('radio', {
      name: `Choose current value: ${markedCurrent}`,
    })
    expect(isolates(card, markedCurrent)).toHaveLength(1)
  })

  it('isolates the title in History, in its heading and in a From line', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn(async () => ({ ...detail, title: marked })),
      getHistory: vi.fn(async () =>
        readHistory(
          caseHistory({
            items: [
              historyDecisionItem({
                outcome: 'accept',
                previous_value: { kind: 'text', value: marked },
                selected_value: { kind: 'text', value: 'New title' },
              }),
            ],
          }),
        ),
      ),
    }
    renderRoute('/review/case-1?field=title&subview=history', http)
    const entry = (await screen.findByRole('heading', { name: 'Title' })).closest('article')
    if (!entry) throw new Error('the decision has a History entry')
    const from = within(entry).getByText('From').parentElement
    if (!from) throw new Error('the entry has a From line')
    // The value sits in its own <bdi> after its label, so the mark stays inside.
    expect(isolates(from, marked)).toHaveLength(1)
    expect(from.textContent).toBe(`From ${marked}`)
    const heading = screen.getByRole('heading', { level: 1, name: marked })
    expect(isolates(heading, marked)).toHaveLength(1)
  })

  it('isolates the work and both sides of the change in an Activity row', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getActivity: vi.fn(async () =>
        activity({
          events: [
            {
              event_id: 'owner-set',
              category: 'owner',
              event_type: 'review',
              field_label: 'Title',
              library: 'fiction',
              destination: 'title',
              state: 'verified',
              origin: 'human',
              occurred_at: 1,
              work_label: marked,
              change: `${markedCurrent} → ${marked}`,
              change_detail: `Set Title from ${markedCurrent} to ${marked}`,
              evidence: [{ label: 'Chosen by', value: 'Library owner' }],
            },
          ],
        }),
      ),
    }
    renderRoute('/activity', http)
    await screen.findByRole('heading', { name: 'Activity' })
    const work = document.querySelector('.cm-activity-work strong')
    if (!work) throw new Error('the row names its work')
    expect(isolates(work, marked)).toHaveLength(1)
    // The arrow sits between the two isolated values, never inside either.
    const change = document.querySelector('.cm-activity-change [aria-hidden="true"]')
    if (!change) throw new Error('the row shows its change')
    expect(isolates(change, markedCurrent)).toHaveLength(1)
    expect(isolates(change, marked)).toHaveLength(1)
    expect(change.textContent).toBe(`${markedCurrent} → ${marked}`)
  })

  it('isolates a result’s title and creators in Find this book, and in its confirmation question', async () => {
    const user = userEvent.setup()
    const offered: OwnerLinkView = {
      offered: true,
      sources: [{ provider: 'hardcover', lanes: ['title_authors', 'isbn'], marketplaces: null }],
      prefill: { title: 'A Book', authors: ['Ada Example'], isbn: null, asin: null },
      link: null,
      schema_version: 'owner-link-view-v3',
    }
    const http = withLinkView(offered, {
      searchOwnerLink: vi.fn(async () => ({
        search_id: 'search-1',
        provider: 'hardcover' as const,
        lane: 'title_authors' as const,
        marketplace: null,
        cards: [card({ title: marked, subtitle: markedCurrent, narrators: ['Bo Reader'] })],
        more: false,
        dropped: 0,
        schema_version: 'owner-search-v1' as const,
      })),
    })
    renderRoute('/library?lens=all&preview=case-1', http)
    const actions = await screen.findByRole('navigation', { name: 'Work actions' })
    await user.click(await within(actions).findByRole('button', { name: 'Find this book' }))
    const dialog = await screen.findByRole('dialog', { name: 'Find this book' })
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    await within(dialog).findByText('1 result')
    const body = dialog.querySelector('.find-book-card-body')
    if (!body) throw new Error('the result has a card')
    // The title and subtitle each sit in their own <bdi>, and each name after By.
    expect(isolates(body, marked)).toHaveLength(1)
    expect(isolates(body, markedCurrent)).toHaveLength(1)
    expect(isolates(body, 'Frank Herbert')).toHaveLength(1)
    expect(isolates(body, 'Bo Reader')).toHaveLength(1)
    await user.click(within(dialog).getByRole('button', { name: `Choose ${marked}` }))
    const question = dialog.querySelector('.find-book-question')
    if (!question) throw new Error('the confirmation asks its question')
    // The question mark and the words around the title stay outside its <bdi>.
    expect(isolates(question, marked)).toHaveLength(1)
    expect(isolates(question, 'Frank Herbert')).toHaveLength(1)
    expect(question.textContent).toBe(
      `Link this work to ${marked} by Frank Herbert from Hardcover?`,
    )
  })
})

describe('Covers isolates a title with a direction mark (ADR-0018)', () => {
  beforeEach(() => {
    document.cookie = 'ml_covers_intro=seen; Path=/'
  })
  afterEach(() => {
    document.cookie = 'ml_covers_intro=; Path=/; Max-Age=0'
  })

  it('isolates the title and each author in the Covers list', async () => {
    const item: CoverWorkView = {
      authors: [`Ada Example${RLM}`, 'Bo Writer'],
      choosable: true,
      cover: null,
      group: 'proposal',
      media_kind: 'epub',
      review_case_id: 'case-1',
      hold: null,
      suggestion: null,
      switched: null,
      title: marked,
      unreadable_cover: false,
    }
    const covers: CoversView = {
      counts: { decide: 1, kept: 0, switched: 0, all: 1 },
      items: [item],
      next_cursor: null,
      page: 1,
      previous_cursor: null,
      query: null,
      schema_version: 'review-covers-v5',
      show_options: null,
      view: 'decide',
    }
    const http: ReviewHttp = { ...createHttp(), getCovers: vi.fn(async () => covers) }
    renderRoute('/library?lens=all&view=covers&tab=decide', http)
    const row = await screen.findByRole('button', { name: new RegExp(`^${marked}`, 'u') })
    expect(isolates(row, marked)).toHaveLength(1)
    expect(isolates(row, `Ada Example${RLM}`)).toHaveLength(1)
    expect(isolates(row, 'Bo Writer')).toHaveLength(1)
    // The comma and the medium sit between the isolated names, never inside one.
    expect(row.querySelector('small')?.textContent).toBe(
      `Ada Example${RLM}, Bo Writer · Ebook (EPUB)`,
    )
  })
})

// Find this book (#1477): the header entry, the More list, the dialog's form,
// results and confirmation, each refusal's words, and what None of these and
// Close send (nothing).
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { invalidationKeys } from '../src/liveInvalidation'
import userEvent from '@testing-library/user-event'
import { beforeAll, describe, expect, it, vi } from 'vitest'

import type { LibraryWorkView, OwnerLinkView, OwnerSearchView, ReviewHttp } from '../src/api/http'
import {
  ApiError,
  AmbiguousMutationError,
  CsrfRenewedError,
  NetworkUnavailableError,
  mapReportDetail,
} from '../src/api/http'
import {
  WORK_ACTIONS,
  asinValid,
  isbnInput,
  isbnValid,
  mediumOf,
  menuShift,
  ownerText,
  ownerTextValid,
  refusalFor,
  contradictionLines,
  scopeLines,
  withheldLines,
} from '../src/findThisBook'
import {
  createHttp,
  createLiveStream,
  detail,
  library,
  renderRoute,
  loadRouteModules,
  unofferedLinkView,
  wholeText,
} from './fixtures'
import { Preview } from '../src/routes/FindThisBookCard'
import { card, linked, withLinkView } from './findThisBookFixtures'
import { document as settingsDocument, view as settingsView } from './settingsFixtures'
import { reportDetail } from './wireFixtures'

beforeAll(loadRouteModules)

const offered: OwnerLinkView = {
  offered: true,
  sources: [
    { provider: 'hardcover', lanes: ['title_authors', 'isbn'], marketplaces: null },
    { provider: 'open_library', lanes: ['title_authors', 'isbn'], marketplaces: null },
  ],
  prefill: { title: 'A Book', authors: ['Ada Example'], isbn: null, asin: null },
  link: null,
  schema_version: 'owner-link-view-v3',
}
const audible: OwnerLinkView = {
  ...offered,
  sources: [
    { provider: 'audible_catalog', lanes: ['title_authors', 'asin'], marketplaces: ['us', 'uk'] },
  ],
}
const results = (overrides: Partial<OwnerSearchView> = {}): OwnerSearchView => ({
  search_id: 'search_secret-identity',
  provider: 'hardcover',
  lane: 'title_authors',
  marketplace: null,
  cards: [
    card(),
    card({
      position: 1,
      title: 'Dune Messiah',
      preview: true,
      scopes: ['work'],
      withheld: [{ scope: 'edition', reason: 'no_isbn' }],
      isbn: null,
    }),
    card({ position: 2, title: 'Dune (unlinkable)', choosable: false, scopes: [], isbn: null }),
  ],
  more: true,
  dropped: 2,
  schema_version: 'owner-search-v1',
  ...overrides,
})
const openCase = async (http: ReviewHttp) => {
  renderRoute('/library?lens=all&preview=case-1', http)
  return screen.findByRole('navigation', { name: 'Work actions' })
}
const openDialog = async (http: ReviewHttp) => {
  const user = userEvent.setup()
  const actions = await openCase(http)
  await user.click(await within(actions).findByRole('button', { name: 'Find this book' }))
  const dialog = await screen.findByRole('dialog', { name: 'Find this book' })
  return { user, dialog, actions }
}
const withView = withLinkView
// Settings that open the named connection's Audiobookshelf at this address.
const browserAddress = (connection: string, address: string | null) =>
  vi.fn(async () => ({
    ...settingsView(),
    document: {
      ...settingsDocument,
      connections: [
        {
          adapter: 'audiobookshelf' as const,
          endpoint: 'http://audiobookshelf:80',
          name: connection,
          browser_address: address,
        },
      ],
    },
  }))

describe('the medium a work is searched as', () => {
  it('searches an AZW3 or MOBI work as an ebook, as an EPUB is (#751)', () => {
    for (const kind of ['epub', 'azw3', 'mobi']) expect(mediumOf(kind)).toBe('ebook')
    for (const kind of ['m4b', 'm4a', 'mp3', 'audio']) expect(mediumOf(kind)).toBe('audiobook')
  })
})

describe('the work header', () => {
  it('reads Evidence, Find this book and More in the one order, with History in More', async () => {
    expect(WORK_ACTIONS).toEqual(['evidence', 'find', 'more'])
    const user = userEvent.setup()
    const actions = await openCase(withView(offered))
    await within(actions).findByRole('button', { name: 'Find this book' })
    const names = Array.from(actions.querySelectorAll('a, button'))
      .filter((element) => !element.closest('[hidden]'))
      .map((element) => element.textContent)
    expect(names).toEqual(['Evidence', 'Find this book', 'More'])
    expect(within(actions).queryByRole('link', { name: 'History' })).toBeNull()
    const more = within(actions).getByRole('button', { name: 'More for this work' })
    expect(more).toHaveAttribute('aria-expanded', 'false')
    await user.click(more)
    expect(more).toHaveAttribute('aria-expanded', 'true')
    expect(within(actions).getByRole('link', { name: 'History' })).toBeVisible()
  })

  it.each([
    ['https://books.example.net', 'https://books.example.net/item/internal-item-1'],
    ['http://192.168.1.10:13378/shelf/', 'http://192.168.1.10:13378/shelf/item/internal-item-1'],
  ])('opens the work in Audiobookshelf at %s from More, in a new tab', async (address, href) => {
    const user = userEvent.setup()
    const actions = await openCase(
      withView(offered, { getSettings: browserAddress('local', address) }),
    )
    await user.click(within(actions).getByRole('button', { name: 'More for this work' }))
    const link = await within(actions).findByRole('link', { name: 'Open in Audiobookshelf' })
    expect(link).toHaveAttribute('href', href)
    expect(link).toHaveAttribute('target', '_blank')
    expect(link).toHaveAttribute('rel', 'noreferrer')
    expect(within(actions).getByRole('list')).toHaveTextContent('HistoryOpen in Audiobookshelf')
    // This page stays open behind the new tab, so its focus is not dropped.
    await user.click(link)
    expect(within(actions).getByRole('button', { name: 'More for this work' })).toHaveFocus()
    expect(link).not.toBeVisible()
  })

  it.each([
    ['no browser address', 'local', null],
    ['one for another connection only', 'other', 'https://books.example.net'],
  ])('offers no link to Audiobookshelf with %s', async (_, connection, address) => {
    const user = userEvent.setup()
    const getSettings = browserAddress(connection, address)
    const actions = await openCase(withView(offered, { getSettings }))
    await user.click(within(actions).getByRole('button', { name: 'More for this work' }))
    await waitFor(() => expect(getSettings).toHaveBeenCalled())
    await act(() => Promise.resolve())
    expect(within(actions).getAllByRole('listitem')).toHaveLength(1)
  })

  it('closes More on Escape and on a press outside, and gives focus back to More', async () => {
    const user = userEvent.setup()
    const actions = await openCase(withView(offered))
    const more = within(actions).getByRole('button', { name: 'More for this work' })
    more.focus()
    await user.keyboard('{Enter}')
    expect(within(actions).getByRole('link', { name: 'History' })).toBeVisible()
    await user.keyboard('{Escape}')
    expect(within(actions).queryByRole('link', { name: 'History' })).toBeNull()
    expect(more).toHaveFocus()
    await user.click(more)
    fireEvent.pointerDown(document.body)
    expect(more).toHaveAttribute('aria-expanded', 'false')
    expect(within(actions).queryByRole('link', { name: 'History' })).toBeNull()
    expect(more).toHaveFocus()
  })

  it('offers nothing on a work Find this book is not offered for, and keeps Evidence and More', async () => {
    const actions = await openCase(createHttp())
    await waitFor(() => expect(actions.children).toHaveLength(3))
    expect(within(actions).queryByRole('button', { name: 'Find this book' })).toBeNull()
    expect(within(actions).getByRole('link', { name: 'Evidence' })).toBeVisible()
    expect(within(actions).getByRole('button', { name: 'More for this work' })).toBeVisible()
  })

  it.each([
    ['Find this book', offered],
    ['Linked on Hardcover', { ...offered, link: linked() }],
  ])(
    'shows %s with the header’s first frame and reads the link view only when it is opened',
    async (name, view) => {
      // A link view that never answers: the entry must come from the row alone.
      const read = vi.fn<ReviewHttp['getOwnerLinkView']>(() => new Promise(() => undefined))
      const http = withView(view, { getOwnerLinkView: read })
      const user = userEvent.setup()
      const actions = await openCase(http)
      // In the same frame as the nav itself, with no read behind it.
      const entry = within(actions).getByRole('button', { name })
      expect(
        Array.from(actions.querySelectorAll(':scope > a, :scope > button, :scope > div')),
      ).toHaveLength(3)
      expect(read).not.toHaveBeenCalled()
      await user.click(entry)
      await waitFor(() => expect(read).toHaveBeenCalledTimes(1))
      // While the read is out, the entry says so in place.
      expect(entry).toHaveAttribute('aria-busy', 'true')
    },
  )

  it.each([
    ['Find this book', offered, 'Find this book'],
    ['the pill', { ...offered, link: linked() }, 'Linked on Hardcover'],
    ['nothing', { ...offered, offered: false }, null],
  ])(
    'holds the entry’s space, unseen and unreachable, while a case with no Library row on the page reads its link view, then shows %s',
    async (_, view, name) => {
      // The selected case is not on the current Library page, so no row says
      // which entry it has: only the link view can, and it answers late.
      let answer: (value: OwnerLinkView) => void = () => undefined
      const read = vi.fn<ReviewHttp['getOwnerLinkView']>(
        () => new Promise((resolve) => (answer = resolve)),
      )
      const http = withView(view, {
        getOwnerLinkView: read,
        getLibrary: vi.fn(async () => ({
          ...library,
          works: library.works.filter((work) => work.reviewCaseId !== 'case-1'),
        })),
      })
      const actions = await openCase(http)
      await waitFor(() => expect(read).toHaveBeenCalledTimes(1))
      const slots = () =>
        Array.from(actions.querySelectorAll(':scope > a, :scope > button, :scope > div'))
      // Three slots while the view is read: Evidence, the held space, More.
      expect(slots()).toHaveLength(3)
      const held = slots()[1] as HTMLButtonElement
      expect(held).toHaveClass('work-action-reserved')
      expect(held).toHaveAttribute('aria-hidden', 'true')
      expect(held).toHaveAttribute('inert')
      expect(held).toBeDisabled()
      expect(held.tabIndex).toBe(-1)
      expect(within(actions).queryByRole('button', { name: 'Find this book' })).toBeNull()
      expect(within(actions).getAllByRole('button')).toHaveLength(1)
      await act(async () => answer(view))
      if (name === null) {
        await waitFor(() => expect(slots()).toHaveLength(2))
        expect(actions.querySelector('.work-action-reserved')).toBeNull()
      } else {
        const entry = await within(actions).findByRole('button', { name })
        expect(slots()).toHaveLength(3)
        expect(slots()[1]).toBe(entry)
        expect(actions.querySelector('.work-action-reserved')).toBeNull()
      }
    },
  )

  it.each([
    ['Find this book', offered],
    ['Linked on Hardcover', { ...offered, link: linked() }],
  ])(
    'says beside %s, not only to a screen reader, that its link view could not be read',
    async (name, view) => {
      const user = userEvent.setup()
      const read = vi.fn<ReviewHttp['getOwnerLinkView']>(async () => {
        throw new ApiError(503, 'unavailable')
      })
      const actions = await openCase(withView(view, { getOwnerLinkView: read }))
      const entry = within(actions).getByRole('button', { name })
      // A read that fails opens nothing and says so where the owner looks.
      await user.click(entry)
      const line = await waitFor(() => {
        const found = actions.querySelector('.work-action-failure')
        if (!found) throw new Error('no failure line')
        return found
      })
      expect(line).toHaveTextContent('The book link could not be read. Try again.')
      expect(line).toBeVisible()
      expect(line).toHaveAttribute('aria-hidden', 'true')
      expect(screen.getAllByRole('status').map((node) => node.textContent)).toContain(
        'The book link could not be read. Try again.',
      )
      expect(screen.queryByRole('dialog')).toBeNull()
      expect(entry).toHaveFocus()
      await user.keyboard('{Escape}')
      expect(actions.querySelector('.work-action-failure')).toBeNull()
    },
  )

  it('says beside Find this book when a work with no case could not read its address, and tries again on the next press', async () => {
    const user = userEvent.setup()
    const first = library.works[0]
    if (!first) throw new Error('library fixture requires one work')
    const work: LibraryWorkView = {
      ...first,
      id: 'library_work_9',
      workId: 'library_work_9',
      detailKind: 'report',
      detailUrl: '/api/v1/library/report?item=item-9',
      attention: 'not_matched',
      attentionCount: 0,
      findOffered: true,
    }
    delete (work as { reviewCaseId?: string }).reviewCaseId
    const report = vi
      .fn<ReviewHttp['getReportDetail']>()
      .mockRejectedValueOnce(new ApiError(503, 'unavailable'))
      .mockResolvedValue(
        mapReportDetail(reportDetail({ schema_version: 'review-report-detail-v10' }) as never),
      )
    const http = withView(offered, {
      getLibrary: vi.fn(async () => ({ ...library, works: [work] })),
      getReportDetail: report,
    })
    renderRoute('/library?lens=all', http)
    await user.click(await screen.findByRole('button', { name: /^A Book\./u }))
    const actions = await screen.findByRole('navigation', { name: 'Work actions' })
    await waitFor(() => expect(report).toHaveBeenCalled())
    const find = await within(actions).findByRole('button', { name: 'Find this book' })
    await user.click(find)
    const line = await waitFor(() => {
      const found = actions.querySelector('.work-action-failure')
      if (!found) throw new Error('no failure line')
      return found
    })
    expect(line).toHaveTextContent('The book link could not be read. Try again.')
    expect(line).toBeVisible()
    expect(screen.getAllByRole('status').map((node) => node.textContent)).toContain(
      'The book link could not be read. Try again.',
    )
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(http.getOwnerLinkView).not.toHaveBeenCalled()
    // Pressing again is trying again: the address is read, then the dialog opens.
    await user.click(find)
    expect(actions.querySelector('.work-action-failure')).toBeNull()
    expect(await screen.findByRole('dialog', { name: 'Find this book' })).toBeVisible()
    expect(report.mock.calls.length).toBeGreaterThanOrEqual(2)
  })

  it('gives a work with no case one Work actions nav holding only Find this book', async () => {
    const user = userEvent.setup()
    const first = library.works[0]
    if (!first) throw new Error('library fixture requires one work')
    const work: LibraryWorkView = {
      ...first,
      id: 'library_work_9',
      workId: 'library_work_9',
      detailKind: 'report',
      detailUrl: '/api/v1/library/report?item=item-9',
      attention: 'not_matched',
      attentionCount: 0,
      findOffered: true,
    }
    delete (work as { reviewCaseId?: string }).reviewCaseId
    const http = withView(offered, {
      getLibrary: vi.fn(async () => ({ ...library, works: [work] })),
      getReportDetail: vi.fn(async () =>
        mapReportDetail(reportDetail({ schema_version: 'review-report-detail-v10' }) as never),
      ),
    })
    renderRoute('/library?lens=all', http)
    await user.click(await screen.findByRole('button', { name: /^A Book\./u }))
    const actions = await screen.findByRole('navigation', { name: 'Work actions' })
    const find = await within(actions).findByRole('button', { name: 'Find this book' })
    expect(find).toBeVisible()
    expect(within(actions).queryByRole('button', { name: 'More for this work' })).toBeNull()
    expect(screen.queryByRole('link', { name: 'History' })).toBeNull()
    // The row says the entry is offered; the link view is read only to open it.
    expect(http.getOwnerLinkView).not.toHaveBeenCalled()
    await user.click(find)
    expect(await screen.findByRole('dialog', { name: 'Find this book' })).toBeVisible()
    expect(http.getOwnerLinkView).toHaveBeenCalledWith(
      { connection: 'primary', library: 'audio', item: 'item-9' },
      expect.any(AbortSignal),
      'foreground',
    )
  })

  it('gives a work with no case and nothing to find its link to Audiobookshelf alone', async () => {
    const user = userEvent.setup()
    const first = library.works[0]
    if (!first) throw new Error('library fixture requires one work')
    const work: LibraryWorkView = {
      ...first,
      id: 'library_work_9',
      workId: 'library_work_9',
      detailKind: 'report',
      detailUrl: '/api/v1/library/report?item=item-9',
      attentionCount: 0,
    }
    delete (work as { reviewCaseId?: string }).reviewCaseId
    const http = withView(unofferedLinkView, {
      getLibrary: vi.fn(async () => ({ ...library, works: [work] })),
      getReportDetail: vi.fn(async () =>
        mapReportDetail(reportDetail({ schema_version: 'review-report-detail-v10' }) as never),
      ),
      getSettings: browserAddress('primary', 'https://books.example.net'),
    })
    renderRoute('/library?lens=all', http)
    await user.click(await screen.findByRole('button', { name: /^A Book\./u }))
    const actions = await screen.findByRole('navigation', { name: 'Work actions' })
    expect(within(actions).getAllByRole('link')).toHaveLength(1)
    expect(within(actions).getByRole('link', { name: 'Open in Audiobookshelf' })).toHaveAttribute(
      'href',
      'https://books.example.net/item/item-9',
    )
    expect(within(actions).queryByRole('button')).toBeNull()
  })
})

describe('the dialog', () => {
  it('opens on the prefilled form with its disclosure line, and Close sends nothing', async () => {
    const http = withView(offered)
    const { user, dialog, actions } = await openDialog(http)
    expect(dialog).toHaveAttribute('open')
    expect(within(dialog).getByRole('heading', { level: 2, name: 'Find this book' })).toHaveFocus()
    expect(within(dialog).getByRole('textbox', { name: 'Title' })).toHaveValue('A Book')
    expect(within(dialog).getByRole('textbox', { name: 'Author 1' })).toHaveValue('Ada Example')
    expect(within(dialog).getByRole('combobox', { name: 'Source' })).toHaveTextContent('Hardcover')
    expect(
      within(dialog).getByText('Search sends the title and authors to Hardcover.'),
    ).toBeVisible()
    await user.click(within(dialog).getByRole('button', { name: 'ISBN' }))
    expect(within(dialog).getByText('Search sends the ISBN to Hardcover.')).toBeVisible()
    expect(within(dialog).getByRole('textbox', { name: 'ISBN' })).toHaveAttribute(
      'placeholder',
      '978…',
    )
    await user.click(within(dialog).getByRole('button', { name: 'Close' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(within(actions).getByRole('button', { name: 'Find this book' })).toHaveFocus()
    expect(http.searchOwnerLink).not.toHaveBeenCalled()
  })

  it('adds and removes authors, up to four', async () => {
    const { user, dialog } = await openDialog(withView(offered))
    const add = () => within(dialog).getByRole('button', { name: 'Add an author' })
    await user.click(add())
    await user.click(add())
    await user.click(add())
    expect(within(dialog).getByRole('textbox', { name: 'Author 4' })).toBeVisible()
    expect(within(dialog).queryByRole('button', { name: 'Add an author' })).toBeNull()
    await user.click(within(dialog).getByRole('button', { name: 'Remove author 2' }))
    expect(within(dialog).queryByRole('textbox', { name: 'Author 4' })).toBeNull()
  })

  it('offers Marketplace and ASIN for Audible only', async () => {
    const { user, dialog } = await openDialog(withView(audible))
    expect(within(dialog).getByRole('combobox', { name: 'Marketplace' })).toHaveTextContent(
      'audible.com',
    )
    await user.click(within(dialog).getByRole('button', { name: 'ASIN' }))
    expect(within(dialog).getByText('Search sends the ASIN to audible.com.')).toBeVisible()
    expect(within(dialog).getByRole('textbox', { name: 'ASIN' })).toHaveAttribute(
      'placeholder',
      'B0…',
    )
  })

  it('refuses a field beside it, keeps what was typed, and sends nothing', async () => {
    const http = withView(offered)
    const { user, dialog } = await openDialog(http)
    const title = within(dialog).getByRole('textbox', { name: 'Title' })
    await user.clear(title)
    await user.type(title, 'see https://example.com')
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    expect(within(dialog).getByRole('alert')).toHaveTextContent(
      'Enter a title of up to 512 characters, with no web address or file path.',
    )
    expect(title).toHaveValue('see https://example.com')
    expect(title).toHaveAttribute('aria-invalid', 'true')
    await user.click(within(dialog).getByRole('button', { name: 'ISBN' }))
    await user.type(within(dialog).getByRole('textbox', { name: 'ISBN' }), '9780441172718')
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    expect(within(dialog).getByRole('alert')).toHaveTextContent(
      'Enter an ISBN of 10 digits, or 13 starting 978 or 979.',
    )
    expect(http.searchOwnerLink).not.toHaveBeenCalled()
  })

  it('shows results as text, with counts, More results, the dropped line and None of these', async () => {
    const search = vi.fn<ReviewHttp['searchOwnerLink']>(async () => results())
    const http = withView(offered, { searchOwnerLink: search })
    const { user, dialog, actions } = await openDialog(http)
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    expect(search).toHaveBeenCalledWith({
      connection: 'local',
      library: 'Books',
      item: 'internal-item-1',
      provider: 'hardcover',
      lane: 'title_authors',
      title: 'A Book',
      authors: ['Ada Example'],
    })
    const count = await within(dialog).findByText('3 results')
    expect(count).toHaveFocus()
    expect(within(dialog).getByText('More results. Refine the search.')).toBeVisible()
    expect(within(dialog).getByText('2 results could not be shown.')).toBeVisible()
    expect(within(dialog).getAllByText(wholeText('By Frank Herbert'))).toHaveLength(3)
    expect(within(dialog).getAllByText('ISBN 9780441172719')).toHaveLength(1)
    expect(within(dialog).getAllByText('1965 · Chilton')).toHaveLength(3)
    expect(within(dialog).getByRole('button', { name: 'Choose Dune' })).toBeVisible()
    expect(within(dialog).queryByRole('button', { name: 'Choose Dune (unlinkable)' })).toBeNull()
    expect(
      within(dialog).getByText(
        'Hardcover lists no ISBN or ID for this record, so it cannot be linked.',
      ),
    ).toBeVisible()
    // The disclosure line is said before the first search only.
    expect(within(dialog).queryByText(/^Search sends/u)).toBeNull()
    // Nothing a source sent becomes a link, and no address reaches the page.
    expect(dialog.querySelector('a')).toBeNull()
    const image = dialog.querySelector('img')
    if (!image) throw new Error('the first card shows its preview')
    expect(image).toHaveAttribute(
      'src',
      '/api/v1/library/find/searches/search_secret-identity/previews/1',
    )
    expect(dialog.querySelectorAll('.is-spine')).toHaveLength(2)
    fireEvent.error(image)
    expect(dialog.querySelectorAll('.is-spine')).toHaveLength(3)
    expect(document.body.textContent).not.toContain('internal-item-1')
    expect(document.body.textContent).not.toContain('search_secret-identity')
    await user.click(within(dialog).getByRole('button', { name: 'None of these' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(within(actions).getByRole('button', { name: 'Find this book' })).toHaveFocus()
    expect(search).toHaveBeenCalledTimes(1)
    expect(http.chooseOwnerLink).not.toHaveBeenCalled()
  })

  it("tries a new search's preview after the last search's preview at that position failed", () => {
    const shown = card({ position: 1, title: 'Dune Messiah', preview: true })
    const first = results()
    const { container, rerender } = render(<Preview search={first} card={shown} />)
    const image = container.querySelector('img')
    if (!image) throw new Error('the card shows its preview')
    fireEvent.error(image)
    expect(container.querySelector('img')).toBeNull()
    expect(container.querySelector('.is-spine')).not.toBeNull()
    rerender(<Preview search={results({ search_id: 'search_next' })} card={shown} />)
    expect(container.querySelector('img')).toHaveAttribute(
      'src',
      '/api/v1/library/find/searches/search_next/previews/1',
    )
  })

  it('says what an empty search found for each way of searching', async () => {
    const search = vi.fn<ReviewHttp['searchOwnerLink']>(async (request) =>
      results({ cards: [], more: false, dropped: 0, lane: request.lane }),
    )
    const { user, dialog } = await openDialog(withView(offered, { searchOwnerLink: search }))
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    expect(
      await within(dialog).findByText(
        'Hardcover found nothing for this title and these authors. Change them and search again.',
      ),
    ).toBeVisible()
    await user.click(within(dialog).getByRole('button', { name: 'ISBN' }))
    await user.type(within(dialog).getByRole('textbox', { name: 'ISBN' }), '9780441172719')
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    expect(
      await within(dialog).findByText(
        'Hardcover found nothing for this ISBN. Check it, or search by title and authors.',
      ),
    ).toBeVisible()
  })

  it.each([
    ['978-0-441-17271-9', '9780441172719'],
    [' 978 0441 172719 ', '9780441172719'],
    ['0-8044-2957-x', '080442957X'],
  ])('takes the ISBN %s the way books print it and sends %s', async (typed, sent) => {
    const search = vi.fn<ReviewHttp['searchOwnerLink']>(async () => results({ cards: [] }))
    const { user, dialog } = await openDialog(withView(offered, { searchOwnerLink: search }))
    await user.click(within(dialog).getByRole('button', { name: 'ISBN' }))
    const field = within(dialog).getByRole('textbox', { name: 'ISBN' })
    await user.clear(field)
    await user.type(field, typed)
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    await waitFor(() => expect(search).toHaveBeenCalledTimes(1))
    expect(search.mock.calls[0]?.[0]).toMatchObject({ lane: 'isbn', isbn: sent })
    expect(
      within(dialog).queryByText('Enter an ISBN of 10 digits, or 13 starting 978 or 979.'),
    ).toBeNull()
  })

  it('puts a busy source beside Search and keeps the query', async () => {
    const search = vi.fn<ReviewHttp['searchOwnerLink']>(async () => {
      throw new ApiError(503, 'provider_busy')
    })
    const { user, dialog } = await openDialog(withView(offered, { searchOwnerLink: search }))
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(
      'Hardcover is busy with other lookups. Search again in a minute.',
    )
    expect(within(dialog).getByRole('textbox', { name: 'Title' })).toHaveValue('A Book')
  })

  it.each([
    [
      new ApiError(404, 'work_not_found'),
      'This work is no longer in Audiobookshelf. Close this and choose another work.',
    ],
    [
      new ApiError(409, 'find_not_offered'),
      'No source can search for this work now. Check its library’s sources in Settings.',
    ],
  ])('puts %s beside Search and keeps the query', async (error, text) => {
    const search = vi.fn<ReviewHttp['searchOwnerLink']>(async () => {
      throw error
    })
    const { user, dialog } = await openDialog(withView(offered, { searchOwnerLink: search }))
    const title = within(dialog).getByRole('textbox', { name: 'Title' })
    await user.clear(title)
    await user.type(title, 'Dune')
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    const alert = await within(dialog).findByRole('alert')
    expect(alert).toHaveTextContent(text)
    expect(alert).toHaveAttribute('id', 'find-book-search-refusal')
    expect(within(dialog).getByRole('textbox', { name: 'Title' })).toHaveValue('Dune')
  })

  it('reads an idempotency conflict beside the scope buttons as an uncertain write', async () => {
    const http = withView(offered, {
      searchOwnerLink: vi.fn(async () => results()),
      chooseOwnerLink: vi.fn(async () => {
        throw new ApiError(409, 'idempotency_conflict')
      }),
    })
    const { user, dialog } = await openDialog(http)
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    await user.click(await within(dialog).findByRole('button', { name: 'Choose Dune' }))
    await user.click(within(dialog).getByRole('button', { name: 'This book' }))
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(
      'No answer came back. Check whether the work is linked before choosing again.',
    )
    // The confirmation stays open on the same card, so nothing is lost.
    expect(
      within(dialog).getByText('Link this work to Dune by Frank Herbert from Hardcover?'),
    ).toBeVisible()
    expect(within(dialog).getByRole('button', { name: 'This book' })).toBeVisible()
  })

  it('confirms with contradiction and withheld lines, and links under one key per attempt', async () => {
    let view: OwnerLinkView = offered
    const contradicted = card({
      language: 'de',
      scopes: ['work'],
      withheld: [{ scope: 'edition', reason: 'format_print' }],
      contradictions: [
        {
          code: 'identifier',
          identifier: 'isbn',
          language: null,
          record: '9780441172719',
          work: '9780000000002',
        },
        { code: 'creators_disjoint', identifier: null, language: null, record: null, work: null },
      ],
    })
    const choose = vi
      .fn<ReviewHttp['chooseOwnerLink']>()
      .mockRejectedValueOnce(new CsrfRenewedError())
      .mockImplementationOnce(async () => {
        view = { ...offered, link: linked({ state: 'preparing' }) }
        return {
          action: 'link',
          link_row_id: `owner_link_${'a'.repeat(64)}`,
          scan_requested: true,
          schema_version: 'owner-link-change-v1',
        }
      })
    const http = withView(offered, {
      getOwnerLinkView: vi.fn(async () => view),
      searchOwnerLink: vi.fn(async () =>
        results({ cards: [contradicted], more: false, dropped: 0 }),
      ),
      chooseOwnerLink: choose,
    })
    const { user, dialog, actions } = await openDialog(http)
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    await user.click(await within(dialog).findByRole('button', { name: 'Choose Dune' }))
    const question = within(dialog).getByText(
      'Link this work to Dune by Frank Herbert from Hardcover?',
    )
    expect(question).toHaveFocus()
    expect(
      within(dialog).getByText(
        'The record lists ISBN 9780441172719. This work has ISBN 9780000000002.',
      ),
    ).toBeVisible()
    expect(within(dialog).getByText('The record names none of this work’s authors.')).toBeVisible()
    expect(
      within(dialog).getByText(
        'This edition is not offered because Hardcover lists it as a print edition.',
      ),
    ).toBeVisible()
    expect(
      within(dialog).getByText(
        'This book uses the record’s title, authors, series, genres, description, tags, and cover.',
      ),
    ).toBeVisible()
    expect(within(dialog).queryByText(/^This edition also uses/u)).toBeNull()
    expect(within(dialog).queryByRole('button', { name: 'This edition' })).toBeNull()
    await user.click(within(dialog).getByRole('button', { name: 'This book' }))
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(
      'Your session was refreshed. Press again.',
    )
    await user.click(within(dialog).getByRole('button', { name: 'This book' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(choose).toHaveBeenCalledTimes(2)
    const [first, second] = choose.mock.calls
    expect(first?.[0]).toBe('search_secret-identity')
    expect(first?.[1]).toEqual({ position: 0, scope: 'work' })
    expect(first?.[2]).toBe(second?.[2])
    const pill = within(actions).getByRole('button', { name: 'Linked, preparing' })
    expect(pill).toHaveAttribute('aria-haspopup', 'dialog')
    expect(pill).toHaveFocus()
    expect(within(actions).queryByRole('button', { name: 'Find this book' })).toBeNull()
  })

  it('reads a lost answer as uncertain and reads the link again', async () => {
    const view = vi.fn(async () => offered)
    const http = withView(offered, {
      getOwnerLinkView: view,
      searchOwnerLink: vi.fn(async () => results()),
      chooseOwnerLink: vi.fn(async () => {
        throw new ApiError(503, 'unavailable')
      }),
    })
    const { user, dialog } = await openDialog(http)
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    await user.click(await within(dialog).findByRole('button', { name: 'Choose Dune' }))
    const before = view.mock.calls.length
    await user.click(within(dialog).getByRole('button', { name: 'This edition' }))
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(
      'No answer came back. Check whether the work is linked before choosing again.',
    )
    expect(view.mock.calls.length).toBeGreaterThan(before)
    expect(http.chooseOwnerLink).toHaveBeenCalledWith(
      'search_secret-identity',
      { position: 0, scope: 'edition' },
      expect.stringMatching(/^.{16,128}$/u),
    )
  })

  it('leaves a dialog opened since alone when an earlier write is answered', async () => {
    const held: (() => void)[] = []
    let wait = false
    const getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async () => {
      if (wait) await new Promise<void>((resolve) => held.push(resolve))
      return detail
    })
    const http = withView(
      { ...offered, link: linked() },
      {
        getCaseDetail,
        withdrawOwnerLink: vi.fn(async () => {
          wait = true
          return {
            action: 'withdraw' as const,
            link_row_id: `owner_link_${'b'.repeat(64)}`,
            scan_requested: true,
            schema_version: 'owner-link-change-v1' as const,
          }
        }),
      },
    )
    const user = userEvent.setup()
    const actions = await openCase(http)
    const pill = await within(actions).findByRole('button', { name: 'Linked on Hardcover' })
    await user.click(pill)
    const first = await screen.findByRole('dialog', { name: 'Book link' })
    await user.click(within(first).getByRole('button', { name: 'Withdraw the link' }))
    await user.click(within(first).getByRole('button', { name: 'Withdraw' }))
    // The write landed; the open case is still being read.
    await waitFor(() => expect(held).toHaveLength(1))
    await user.click(within(first).getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(first).not.toBeInTheDocument())
    await user.click(pill)
    const second = await screen.findByRole('dialog', { name: 'Book link' })
    within(second).getByRole('button', { name: 'Close' }).focus()
    await act(async () => {
      held.forEach((release) => release())
      await new Promise((resolve) => setTimeout(resolve, 50))
    })
    expect(second).toBeInTheDocument()
    expect(second).toHaveAttribute('open')
    expect(within(second).getByRole('button', { name: 'Close' })).toHaveFocus()
    expect(screen.queryByText('Link withdrawn.')).toBeNull()
  })

  it('keeps a link it wrote to its own work, so the next work selected offers Find this book', async () => {
    // Two unlinked works whose rows read alike; preparation stays paused, so
    // neither row changes after the first is linked (#1477).
    const linkedItems = new Set<string>()
    const [first] = library.works
    if (first === undefined) throw new Error('the library fixture has a work')
    const second: LibraryWorkView = {
      ...first,
      id: 'case-2',
      reviewCaseId: 'case-2',
      workId: 'library_work_2',
      title: 'Another Book',
      detailUrl: '/review/case-2',
    }
    const http = withView(offered, {
      getOwnerLinkView: vi.fn<ReviewHttp['getOwnerLinkView']>(async (address) =>
        linkedItems.has(address.item)
          ? { ...offered, link: linked({ state: 'preparing', paused: true }) }
          : offered,
      ),
      getLibrary: vi.fn(async () => ({
        ...library,
        works: [first, second].map((work) => ({
          ...work,
          findOffered: true,
          link: null,
        })),
      })),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id) =>
        id === 'case-2'
          ? {
              ...detail,
              id: 'case-2',
              title: 'Another Book',
              target: { ...detail.target, item: 'internal-item-2', title: 'Another Book' },
            }
          : detail,
      ),
      searchOwnerLink: vi.fn(async () => results({ cards: [card()], more: false, dropped: 0 })),
      chooseOwnerLink: vi.fn(async () => {
        linkedItems.add('internal-item-1')
        return {
          action: 'link' as const,
          link_row_id: `owner_link_${'a'.repeat(64)}`,
          scan_requested: true,
          schema_version: 'owner-link-change-v1' as const,
        }
      }),
    })
    const { user, dialog, actions } = await openDialog(http)
    await user.click(within(dialog).getByRole('button', { name: 'Search' }))
    await user.click(await within(dialog).findByRole('button', { name: 'Choose Dune' }))
    await user.click(within(dialog).getByRole('button', { name: 'This book' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(within(actions).getByRole('button', { name: 'Linked, preparing' })).toBeVisible()

    // With the next work's detail already read, the header stays in place
    // across the switch, as it does when the owner moves along the list.
    const row = screen.getByRole('button', { name: /^Another Book\./u })
    await user.hover(row)
    await waitFor(() =>
      expect(http.getCaseDetail).toHaveBeenCalledWith(
        'case-2',
        expect.any(AbortSignal),
        'background',
      ),
    )
    await user.click(row)
    await screen.findByRole('heading', { name: 'Another Book' })
    const next = await screen.findByRole('navigation', { name: 'Work actions' })
    expect(await within(next).findByRole('button', { name: 'Find this book' })).toBeVisible()
    expect(within(next).queryByRole('button', { name: 'Linked, preparing' })).toBeNull()
  })

  it('closes on Escape without recording anything', async () => {
    const http = withView(offered)
    const { actions } = await openDialog(http)
    await act(async () => {
      fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' })
    })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(within(actions).getByRole('button', { name: 'Find this book' })).toHaveFocus()
    expect(http.searchOwnerLink).not.toHaveBeenCalled()
  })
})

describe('refusal words', () => {
  const now = new Date('2026-11-16T10:00:00Z')
  const at = Math.floor(now.getTime() / 1000) + 30 * 60
  it.each([
    [
      new ApiError(422, 'title_invalid'),
      'search',
      'title',
      'Enter a title of up to 512 characters, with no web address or file path.',
    ],
    [
      new ApiError(422, 'author_invalid'),
      'search',
      'author',
      'Enter the author’s name, up to 512 characters, with no web address or file path.',
    ],
    [
      new ApiError(422, 'isbn_invalid'),
      'search',
      'isbn',
      'Enter an ISBN of 10 digits, or 13 starting 978 or 979.',
    ],
    [
      new ApiError(422, 'asin_invalid'),
      'search',
      'asin',
      'Enter an ASIN of 10 letters and digits.',
    ],
    [
      new ApiError(422, 'provider_not_offered'),
      'search',
      'source',
      'Hardcover is no longer searched for this library. Choose another source.',
    ],
    [
      new ApiError(409, 'search_in_flight'),
      'search',
      'search',
      'Another search is still running. Search again when it finishes.',
    ],
    [
      new ApiError(503, 'provider_busy'),
      'search',
      'search',
      'Hardcover is busy with other lookups. Search again in a minute.',
    ],
    [
      new ApiError(429, 'provider_deferred', 'key', at),
      'search',
      'search',
      'Hardcover refused the API key. Check it in Settings.',
    ],
    [
      new ApiError(502, 'search_failed', null, null, 'unavailable'),
      'search',
      'search',
      'Hardcover did not answer. Search again.',
    ],
    [
      new ApiError(502, 'search_failed', null, null, 'unreadable'),
      'search',
      'search',
      'Hardcover sent an answer Mechanical Librarian could not read. Search again later.',
    ],
    [
      new ApiError(502, 'search_failed', null, null, 'key'),
      'search',
      'search',
      'Hardcover refused the API key. Check it in Settings.',
    ],
    [
      new ApiError(503, 'unavailable'),
      'search',
      'search',
      'Hardcover did not answer. Search again.',
    ],
    [new NetworkUnavailableError(), 'search', 'search', 'Hardcover did not answer. Search again.'],
    [
      new ApiError(404, 'search_not_found'),
      'choose',
      'choose',
      'This search has expired. Search again.',
    ],
    [
      new ApiError(409, 'work_changed'),
      'choose',
      'choose',
      'This work changed in Audiobookshelf. Search again.',
    ],
    [
      new ApiError(409, 'link_changed'),
      'choose',
      'choose',
      'The link was changed in another window. Search again to change it.',
    ],
    [
      new ApiError(422, 'card_not_choosable'),
      'choose',
      'choose',
      'This record cannot be linked that way. Choose This book.',
    ],
    [
      new ApiError(422, 'scope_not_offered'),
      'choose',
      'choose',
      'This record cannot be linked that way. Choose This book.',
    ],
    [
      new ApiError(409, 'link_changed'),
      'withdraw',
      'withdraw',
      'The link was changed in another window. Check it, then withdraw again.',
    ],
    [
      new ApiError(503, 'unavailable'),
      'withdraw',
      'withdraw',
      'No answer came back. Check whether the work is linked before choosing again.',
    ],
    [
      new AmbiguousMutationError(),
      'choose',
      'choose',
      'No answer came back. Check whether the work is linked before choosing again.',
    ],
    [
      new ApiError(404, 'work_not_found'),
      'search',
      'search',
      'This work is no longer in Audiobookshelf. Close this and choose another work.',
    ],
    [
      new ApiError(404, 'work_not_found'),
      'choose',
      'choose',
      'This work is no longer in Audiobookshelf. Close this and choose another work.',
    ],
    [
      new ApiError(409, 'find_not_offered'),
      'search',
      'search',
      'No source can search for this work now. Check its library’s sources in Settings.',
    ],
    [
      new ApiError(409, 'idempotency_conflict'),
      'choose',
      'choose',
      'No answer came back. Check whether the work is linked before choosing again.',
    ],
    [
      new ApiError(409, 'idempotency_conflict'),
      'withdraw',
      'withdraw',
      'No answer came back. Check whether the work is linked before choosing again.',
    ],
    [new CsrfRenewedError(), 'search', 'search', 'Your session was refreshed. Press again.'],
    [new CsrfRenewedError(), 'choose', 'choose', 'Your session was refreshed. Press again.'],
    [new CsrfRenewedError(), 'withdraw', 'withdraw', 'Your session was refreshed. Press again.'],
  ] as const)('%s on %s reads at %s', (error, action, place, text) => {
    expect(refusalFor(error, 'hardcover', action, now)).toEqual({ at: place, text })
  })
  it('names the time a limited source may be searched again', () => {
    const limit = refusalFor(
      new ApiError(429, 'search_limit', null, at),
      'hardcover',
      'search',
      now,
    )
    expect(limit.text).toMatch(
      /^Hardcover has been searched 30 times in the last hour\. Search again after .+\.$/u,
    )
    expect(
      refusalFor(
        new ApiError(429, 'provider_deferred', 'rate_limited', at),
        'audible_catalog',
        'search',
        now,
      ).text,
    ).toMatch(/^Audible is limiting requests\. Search again after .+\.$/u)
    expect(
      refusalFor(
        new ApiError(429, 'provider_deferred', 'quota_exhausted', at),
        'google_books',
        'search',
        now,
      ).text,
    ).toMatch(/^Google Books’s request quota is used up\. Search again after .+\.$/u)
  })
})

describe('withheld scope words', () => {
  it('names a print edition and an audiobook apart', () => {
    expect(
      withheldLines(
        card({ scopes: ['work'], withheld: [{ scope: 'edition', reason: 'format_print' }] }),
        'open_library',
      ),
    ).toEqual(['This edition is not offered because Open Library lists it as a print edition.'])
    expect(
      withheldLines(
        card({ scopes: ['work'], withheld: [{ scope: 'edition', reason: 'format_audio' }] }),
        'open_library',
      ),
    ).toEqual(['This edition is not offered because Open Library lists it as an audiobook.'])
  })

  it('names any other version of the audiobook without saying which', () => {
    expect(
      withheldLines(
        card({ scopes: ['work'], withheld: [{ scope: 'recording', reason: 'variant' }] }),
        'audible_catalog',
      ),
    ).toEqual([
      'This recording is not offered because it is a different version of this audiobook.',
    ])
  })

  it('says a recording with no stated running time is not offered for that reason', () => {
    expect(
      withheldLines(
        card({ scopes: ['work'], withheld: [{ scope: 'recording', reason: 'no_runtime' }] }),
        'audible_catalog',
      ),
    ).toEqual(['This recording is not offered because the record states no running time.'])
  })

  it('leaves a recording in another language to the line that names the language', () => {
    const other = card({
      scopes: ['work'],
      withheld: [{ scope: 'recording', reason: 'variant' }],
      contradictions: [
        { code: 'language', identifier: null, language: 'de', record: null, work: null },
      ],
    })
    expect(contradictionLines(other)).toEqual([
      'The record is in German (de), which is not one of this library’s languages.',
    ])
    expect(withheldLines(other, 'audible_catalog')).toEqual([])
  })
})

describe('contradiction words', () => {
  it.each([
    [
      'another ASIN',
      { code: 'identifier', identifier: 'asin', record: 'B00B7NPRY8', work: 'B002V1A0WE' },
      'The record lists ASIN B00B7NPRY8. This work has ASIN B002V1A0WE.',
    ],
    [
      'a collection',
      { code: 'compilation', identifier: null, record: null, work: null },
      'The record is a collection of several books.',
    ],
  ] as const)('names %s', (_, contradiction, line) => {
    expect(
      contradictionLines(card({ contradictions: [{ ...contradiction, language: null }] })),
    ).toEqual([line])
  })
})

describe('running times', () => {
  const runtime = (record: number) => ({
    code: 'runtime' as const,
    identifier: null,
    language: null,
    record,
    work: 57_970,
  })

  it('shows both running times, and says why a recording too far away is not offered', () => {
    const near = card({ scopes: ['work', 'recording'], contradictions: [runtime(58_200)] })
    expect(contradictionLines(near)).toEqual([
      'Your files run 16 h 6 min; this listing says 16 h 10 min.',
    ])
    expect(withheldLines(near, 'audible_catalog')).toEqual([])
    const far = card({
      scopes: ['work'],
      withheld: [{ scope: 'recording', reason: 'runtime' }],
      contradictions: [runtime(43_200)],
    })
    expect(contradictionLines(far)).toEqual(['Your files run 16 h 6 min; this listing says 12 h.'])
    expect(withheldLines(far, 'audible_catalog')).toEqual([
      'This recording is not offered because its running time does not match this audiobook.',
    ])
  })
})

describe('what each scope uses', () => {
  it('says one line for each scope the card offers', () => {
    const offered = card({ scopes: ['work', 'recording'] })
    expect(scopeLines(offered, 'audible_catalog', 'audiobook')).toEqual([
      'This book uses the record’s title, series, and description.',
      'This recording also uses its subtitle, authors, narrators, publisher, language, and cover.',
    ])
    expect(scopeLines(card({ scopes: ['work'] }), 'audible_catalog', 'audiobook')).toEqual([
      'This book uses the record’s title, series, and description.',
    ])
    expect(scopeLines(card(), 'hardcover', 'ebook')).toEqual([
      'This book uses the record’s title, authors, series, genres, description, tags, and cover.',
      'This edition also uses its language.',
    ])
  })

  it('names every field of an edition that leaves out some of the book’s', () => {
    expect(scopeLines(card(), 'inventaire', 'ebook')).toEqual([
      'This book uses the record’s title, authors, series, and cover.',
      'This edition uses the record’s series, language, and cover.',
    ])
  })

  it('says nothing where a link of that scope does not always add a field', () => {
    expect(scopeLines(card(), 'open_library', 'ebook')).toEqual([
      'This book uses the record’s title, description, language, and cover.',
    ])
    expect(scopeLines(card(), 'google_books', 'ebook')).toEqual([
      'This book uses the record’s title, authors, description, and language.',
    ])
  })

  it('names what a link to a book gives an audiobook', () => {
    expect(scopeLines(card({ scopes: ['work'] }), 'hardcover', 'audiobook')).toEqual([
      'This book uses the record’s title, series, genres, and description.',
    ])
    expect(scopeLines(card({ scopes: ['work'] }), 'open_library', 'audiobook')).toEqual([
      'This book uses the record’s title, publication date, and description.',
    ])
  })

  it('says nothing of a source this medium does not link from', () => {
    expect(scopeLines(card({ scopes: ['work'] }), 'google_books', 'audiobook')).toEqual([])
  })

  it.each([
    ['epub', 'ebook'],
    ['m4b', 'audiobook'],
    ['audio', 'audiobook'],
  ] as const)('reads a work of kind %s as an %s', (kind, medium) => {
    expect(mediumOf(kind)).toBe(medium)
  })
})

describe('request checks', () => {
  it('mirrors the server: owner text, ISBN checksums and the ASIN grammar', () => {
    expect(ownerTextValid('Dune')).toBe(true)
    expect(ownerTextValid('  Dune   Messiah ')).toBe(true)
    expect(ownerTextValid('')).toBe(false)
    expect(ownerTextValid('x'.repeat(513))).toBe(false)
    expect(ownerTextValid('see http://example.com')).toBe(false)
    expect(ownerTextValid('/srv/books/dune.epub')).toBe(false)
    expect(ownerTextValid('Either/Or')).toBe(true)
    expect(isbnValid('9780441172719')).toBe(true)
    expect(isbnValid('9780441172718')).toBe(false)
    expect(isbnValid('044117271X')).toBe(false)
    expect(isbnValid('0441172717')).toBe(true)
    expect(isbnValid('080442957X')).toBe(true)
    expect(isbnValid('978-0441172719')).toBe(false)
    // An EAN-13 outside 978 and 979 is no ISBN (#2452).
    expect(isbnValid('1234567890128')).toBe(false)
    expect(isbnValid('9791234567896')).toBe(true)
    expect(isbnInput('978-0-441-17271-9')).toBe('9780441172719')
    expect(isbnInput('0 8044 2957 x')).toBe('080442957X')
    expect(isbnInput('x044117271')).toBe('x044117271')
    expect(asinValid('B00B7NPRY8')).toBe(true)
    expect(asinValid('b00b7npry8')).toBe(false)
    expect(asinValid('B00B7NPRY')).toBe(false)
  })

  it.each([
    ['a Windows file path', ownerTextValid, 'C:\\Books\\Dune'],
    ['no ISBN at all', isbnValid, ''],
    ['an ISBN one digit short', isbnValid, '978044117274'],
    ['an ASIN one character too long', asinValid, 'B00B7NPRY80'],
  ] as const)('refuses %s', (_, valid, value) => {
    expect(valid(value)).toBe(false)
  })

  it('weighs the digits of an ISBN-13 by their place', () => {
    expect(isbnValid('9780306406157')).toBe(true)
    expect(isbnValid('9780306406517')).toBe(false)
  })

  it('sends a title in the one spelling the server accepts', () => {
    expect(ownerText('  Dune \t  Messiah ')).toBe('Dune Messiah')
  })
})

describe('where the open More list lies', () => {
  it('stays where it opened when it lies between the bounds', () => {
    expect(menuShift(84, 276, 32, 288)).toBe(0)
    expect(menuShift(16, 208, 16, 374)).toBe(0)
  })

  it('moves along just far enough to clear the bound it would cross', () => {
    expect(menuShift(-177, 85, 32, 358)).toBe(209)
    expect(menuShift(-78, 114, 24, 776)).toBe(102)
    expect(menuShift(1300, 1492, 16, 1424)).toBe(-68)
  })

  it('starts at the first bound when it is wider than the room', () => {
    expect(menuShift(-40, 300, 16, 304)).toBe(56)
  })
})

describe('a search survives the same work receiving a fresh case (#2935)', () => {
  it.each(['form', 'results', 'isbn', 'expired', 'waiting', 'unavailable'] as const)(
    'keeps the %s while Library follows replacement',
    async (step) => {
      const updates = createLiveStream()
      let replaced = false
      const http = withView(offered)
      http.getLibrary = vi.fn(async () => ({
        ...library,
        works: library.works.map((work) => ({
          ...work,
          findOffered: true,
          reviewCaseId: replaced ? 'case-2' : 'case-1',
        })),
      }))
      http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => {
        if (replaced && id === 'case-1') throw new ApiError(409, 'stale')
        return { ...detail, id }
      })
      http.searchOwnerLink = vi.fn(async () => results())
      let chosen = false
      let completeRead: ((view: OwnerLinkView) => void) | undefined
      let allowResume = false
      let pendingRead: Promise<OwnerLinkView> | undefined
      http.getOwnerLinkView = vi.fn(async () => {
        if (replaced && !chosen) {
          if (step === 'waiting') {
            pendingRead ??= new Promise<OwnerLinkView>((resolve) => {
              completeRead = resolve
            })
            return await pendingRead
          }
          if (step === 'unavailable' && !allowResume) throw new ApiError(503, 'unavailable')
        }
        return chosen
          ? { ...offered, link: linked({ state: 'preparing' }) }
          : replaced
            ? {
                ...offered,
                prefill: {
                  ...offered.prefill,
                  title: 'Updated wording',
                  isbn: step === 'isbn' ? '9780441172719' : null,
                },
              }
            : offered
      })
      http.chooseOwnerLink = vi.fn(async () => {
        if (step === 'expired') throw new ApiError(404, 'search_not_found')
        chosen = true
        return {
          action: 'link' as const,
          link_row_id: linked().link_row_id,
          scan_requested: true,
          schema_version: 'owner-link-change-v1' as const,
        }
      })
      const { router } = renderRoute('/library?lens=all&preview=case-1', http, updates)
      const user = userEvent.setup()
      await user.click(await screen.findByRole('button', { name: 'Find this book' }))
      const dialog = await screen.findByRole('dialog', { name: 'Find this book' })
      const title = within(dialog).getByRole('textbox', { name: 'Title' })
      await user.clear(title)
      await user.type(title, 'My corrected title')
      if (step !== 'form') await user.click(within(dialog).getByRole('button', { name: 'Search' }))
      if (step !== 'form') await within(dialog).findByText('Dune Messiah')
      if (step === 'isbn')
        await user.click(within(dialog).getByRole('button', { name: 'Choose Dune' }))
      replaced = true
      act(() => updates.announce({ topic: 'library', subject: 'case-2', sequence: 1 }))
      await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
      expect(screen.getByRole('dialog', { name: 'Find this book' })).toBe(dialog)
      if (step === 'form')
        expect(within(dialog).getByRole('textbox', { name: 'Title' })).toHaveValue(
          'My corrected title',
        )
      else if (step === 'isbn') {
        await within(dialog).findByText(
          'The ISBN in your library changed during the search. Search again.',
        )
        expect(within(dialog).queryByRole('button', { name: 'Choose Dune' })).toBeNull()
        expect(within(dialog).getByRole('textbox', { name: 'Title' })).toHaveValue(
          'My corrected title',
        )
      } else expect(within(dialog).getByText('Dune Messiah')).toBeVisible()
      expect(http.searchOwnerLink).toHaveBeenCalledTimes(step !== 'form' ? 1 : 0)
      if (step === 'waiting') {
        await waitFor(() => expect(completeRead).toBeDefined())
        expect(within(dialog).getByRole('button', { name: 'Search' })).toHaveAttribute(
          'aria-disabled',
          'true',
        )
        expect(within(dialog).queryByText('Searching Hardcover…')).toBeNull()
        await user.click(within(dialog).getByRole('button', { name: 'Choose Dune' }))
        const action = within(dialog).getByRole('button', { name: 'This book' })
        expect(action).toHaveAttribute('aria-disabled', 'true')
        await user.click(action)
        expect(http.chooseOwnerLink).not.toHaveBeenCalled()
        act(() => completeRead?.(offered))
        await waitFor(() => expect(action).not.toHaveAttribute('aria-disabled'))
        return
      }
      if (step === 'unavailable') {
        expect(await within(dialog).findByRole('alert')).toHaveTextContent(
          'The book link could not be checked.',
        )
        await user.click(within(dialog).getByRole('button', { name: 'Choose Dune' }))
        const action = within(dialog).getByRole('button', { name: 'This book' })
        expect(action).toHaveAttribute('aria-disabled', 'true')
        await user.click(action)
        expect(http.chooseOwnerLink).not.toHaveBeenCalled()
        await user.click(within(dialog).getByRole('button', { name: 'Back to results' }))
        allowResume = true
        await user.click(within(dialog).getByRole('button', { name: 'Try again' }))
      }
      if (step === 'results' || step === 'expired' || step === 'unavailable') {
        await waitFor(() => expect(within(dialog).queryByText('Checking this work…')).toBeNull())
        await user.click(within(dialog).getByRole('button', { name: 'Choose Dune' }))
        await user.click(within(dialog).getByRole('button', { name: 'This book' }))
        if (step === 'expired') {
          expect(await within(dialog).findByRole('alert')).toHaveTextContent(
            'This search has expired. Search again.',
          )
          expect(http.searchOwnerLink).toHaveBeenCalledTimes(1)
          return
        }
        await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
        const pill = await screen.findByRole('button', { name: 'Linked, preparing' })
        expect(pill).toHaveFocus()
        expect(http.chooseOwnerLink).toHaveBeenCalledWith(
          'search_secret-identity',
          { position: 0, scope: 'work' },
          expect.any(String),
        )
      }
    },
  )
})

it('closes retained results when the route selects another work', async () => {
  const http = withView(offered, {
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({
      ...detail,
      id,
      target: { ...detail.target, item: id === 'case-1' ? detail.target.item : 'another-item' },
    })),
    searchOwnerLink: vi.fn(async () => results()),
  })
  const { router } = renderRoute('/library?lens=all&preview=case-1', http)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Find this book' }))
  const dialog = await screen.findByRole('dialog', { name: 'Find this book' })
  await user.click(within(dialog).getByRole('button', { name: 'Search' }))
  await within(dialog).findByText('Dune Messiah')
  await act(async () => {
    await router.navigate({ to: '/library', search: { lens: 'all', preview: 'case-2' } })
  })
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(http.chooseOwnerLink).not.toHaveBeenCalled()
  expect(http.searchOwnerLink).toHaveBeenCalledTimes(1)
})

it.each(['delayed', 'failed'] as const)(
  'holds withdrawal during a %s local read and asks anew for a changed link',
  async (mode) => {
    const first = { ...offered, link: linked() }
    const next = {
      ...offered,
      link: linked({ link_row_id: `owner_link_${'b'.repeat(64)}`, title: 'Dune Messiah' }),
    }
    let checking = false
    let recovered = false
    let finish: ((view: OwnerLinkView) => void) | undefined
    const pending = new Promise<OwnerLinkView>((resolve) => {
      finish = resolve
    })
    const http = withView(first, {
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({ ...detail, id })),
      getOwnerLinkView: vi.fn(async () => {
        if (recovered) return next
        if (!checking) return first
        if (mode === 'failed') throw new ApiError(503, 'unavailable')
        return await pending
      }),
    })
    const { router } = renderRoute('/library?lens=all&preview=case-1', http)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Linked on Hardcover' }))
    const dialog = await screen.findByRole('dialog', { name: 'Book link' })
    await user.click(within(dialog).getByRole('button', { name: 'Withdraw the link' }))
    expect(within(dialog).getByRole('button', { name: 'Keep the link' })).toBeVisible()
    checking = true
    await act(async () => {
      await router.navigate({ to: '/library', search: { lens: 'all', preview: 'case-2' } })
    })
    if (mode === 'failed') await within(dialog).findByRole('alert')
    else await within(dialog).findByText('Checking this work…')
    expect(within(dialog).getByRole('button', { name: 'Withdraw' })).toBeDisabled()
    expect(http.withdrawOwnerLink).not.toHaveBeenCalled()
    recovered = true
    if (mode === 'failed')
      await user.click(within(dialog).getByRole('button', { name: 'Try again' }))
    else act(() => finish?.(next))
    await waitFor(() =>
      expect(within(dialog).queryByRole('button', { name: 'Keep the link' })).toBeNull(),
    )
    expect(http.withdrawOwnerLink).not.toHaveBeenCalled()
    await user.click(within(dialog).getByRole('button', { name: 'Withdraw the link' }))
    expect(within(dialog).getByText(/Withdraw the link to Dune Messiah/)).toBeVisible()
    expect(http.withdrawOwnerLink).not.toHaveBeenCalled()
  },
)

it('removes stale withdrawal after an uncertain write reads back no link', async () => {
  let removed = false
  const http = withView(
    { ...offered, link: linked() },
    {
      getOwnerLinkView: vi.fn(async () => (removed ? offered : { ...offered, link: linked() })),
      withdrawOwnerLink: vi.fn(async () => {
        removed = true
        throw new ApiError(409, 'idempotency_conflict')
      }),
    },
  )
  const user = userEvent.setup()
  await openCase(http)
  await user.click(await screen.findByRole('button', { name: 'Linked on Hardcover' }))
  const dialog = await screen.findByRole('dialog', { name: 'Book link' })
  await user.click(within(dialog).getByRole('button', { name: 'Withdraw the link' }))
  await user.click(within(dialog).getByRole('button', { name: 'Withdraw' }))
  await waitFor(() => expect(within(dialog).queryByRole('button', { name: 'Withdraw' })).toBeNull())
  expect(within(dialog).getByRole('button', { name: 'Search' })).toBeVisible()
  expect(http.withdrawOwnerLink).toHaveBeenCalledTimes(1)
})

it('reads the replacing case again from the dialog when that read failed', async () => {
  let failing = true
  const http = withView(offered, {
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id) => {
      if (id === 'case-2' && failing) throw new ApiError(503, 'unavailable')
      return { ...detail, id }
    }),
    searchOwnerLink: vi.fn(async () => results()),
  })
  const { router } = renderRoute('/library?lens=all&preview=case-1', http)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Find this book' }))
  const dialog = await screen.findByRole('dialog', { name: 'Find this book' })
  await user.click(within(dialog).getByRole('button', { name: 'Search' }))
  await within(dialog).findByText('Dune Messiah')
  await act(async () => {
    await router.navigate({ to: '/library', search: { lens: 'all', preview: 'case-2' } })
  })
  expect(await within(dialog).findByRole('alert')).toHaveTextContent(
    'The book link could not be checked.',
  )
  failing = false
  await user.click(within(dialog).getByRole('button', { name: 'Try again' }))
  await waitFor(() => expect(within(dialog).queryByRole('alert')).toBeNull())
  await waitFor(() => expect(within(dialog).queryByText('Checking this work…')).toBeNull())
  expect(within(dialog).getByText('Dune Messiah')).toBeVisible()
  expect(http.searchOwnerLink).toHaveBeenCalledTimes(1)
})

it('shows a link another window wrote while the dialog is open', async () => {
  let link = linked()
  const http = withView(
    { ...offered, link },
    {
      getOwnerLinkView: vi.fn(async () => ({ ...offered, link })),
    },
  )
  const { queryClient } = renderRoute('/library?lens=all&preview=case-1', http)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Linked on Hardcover' }))
  const dialog = await screen.findByRole('dialog', { name: 'Book link' })
  link = linked({ link_row_id: `owner_link_${'b'.repeat(64)}`, title: 'Dune Messiah' })
  const keys = invalidationKeys({ sequence: 1, subject: null, topic: 'library' })
  await act(() => Promise.all(keys.map((queryKey) => queryClient.invalidateQueries({ queryKey }))))
  expect(await within(dialog).findByText(/Linked to Dune Messiah/u)).toBeVisible()
  await user.click(within(dialog).getByRole('button', { name: 'Withdraw the link' }))
  expect(await within(dialog).findByText(/Withdraw the link to Dune Messiah/u)).toBeVisible()
})

it('drops a withdrawn link when its case was replaced before the answer was lost', async () => {
  let removed = false
  let lose: (() => void) | undefined
  const http = withView(
    { ...offered, link: linked() },
    {
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({ ...detail, id })),
      getOwnerLinkView: vi.fn(async () => (removed ? offered : { ...offered, link: linked() })),
      withdrawOwnerLink: vi.fn(async () => {
        await new Promise<void>((resolve) => {
          lose = resolve
        })
        removed = true
        throw new ApiError(409, 'idempotency_conflict')
      }),
    },
  )
  const { router } = renderRoute('/library?lens=all&preview=case-1', http)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Linked on Hardcover' }))
  const dialog = await screen.findByRole('dialog', { name: 'Book link' })
  await user.click(within(dialog).getByRole('button', { name: 'Withdraw the link' }))
  await user.click(within(dialog).getByRole('button', { name: 'Withdraw' }))
  await act(async () => {
    await router.navigate({ to: '/library', search: { lens: 'all', preview: 'case-2' } })
  })
  await waitFor(() => expect(within(dialog).queryByText('Checking this work…')).toBeNull())
  await act(async () => lose?.())
  expect(await within(dialog).findByRole('button', { name: 'Search' })).toBeVisible()
  expect(within(dialog).queryByRole('button', { name: 'Withdraw' })).toBeNull()
})

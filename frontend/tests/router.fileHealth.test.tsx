import { cleanup, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import { ApiError, ReviewApiClient } from '../src/api/http'
import type { FileHealthKind, FileHealthView, FileHealthWork, ReviewHttp } from '../src/api/http'
import { excludedGuidance, fileHealthLabels } from '../src/labels'
import { invalidationKeys } from '../src/liveInvalidation'
import { normalizeLibrarySearch } from '../src/router'
import { createHttp, idlePreparation, loadRouteModules, renderRoute } from './fixtures'
import { view as settingsView } from './settingsFixtures'
import capture from './wire/get-library-file-health.200.json'

beforeAll(loadRouteModules)
afterEach(cleanup)
afterEach(() => vi.unstubAllGlobals())

const entry = '/library?lens=all&view=file_health'
const library = {
  blocked: 0,
  recorded: 0,
  not_matched: 0,
  checked: 0,
  connection: 'primary',
  library: 'books',
  library_id: 'books',
  ready: 0,
  rescan_requested: false,
  discovery_failure: null,
  next_scan_at: null,
  scan_id: null,
  state: 'idle' as const,
  total: 0,
  stages: [],
}
/** The captured response, through the client that reads it. */
const captured = () => {
  const fetch = vi.fn<typeof globalThis.fetch>(async () => Response.json(capture.body))
  return {
    fetch,
    client: new ReviewApiClient({
      csrf: { current: () => 'token', renew: async () => 'token' },
      fetch,
    }),
  }
}
const work = (n: number): FileHealthWork => ({
  key: String(n),
  address: { connection: 'primary', library: 'books', item: `hidden-item-${String(n)}` },
  title: `Work ${String(n)}`,
  authors: ['Ada Example'],
  libraryName: 'Books',
  link: null,
  mediaHealth: [],
  ebookEncrypted: false,
  preparation: null,
  excluded: { reason: 'files_not_located', format: null, audiobook: false },
})
const paged =
  (works: number): ReviewHttp['getFileHealth'] =>
  async (kind, page) => {
    const total = kind === undefined || kind === 'files_not_located' ? works : 0
    const first = (page - 1) * 50
    return {
      counts: works ? [{ kind: 'files_not_located', works }] : [],
      works,
      total,
      page,
      items: Array.from({ length: Math.max(0, Math.min(50, total - first)) }, (_, i) =>
        work(first + i + 1),
      ),
    }
  }
const fileHealthHttp = (read: ReviewHttp['getFileHealth'], libraries = [library]) => ({
  ...createHttp(),
  getPreparation: vi.fn<ReviewHttp['getPreparation']>(async () => ({
    ...idlePreparation,
    libraries,
  })),
  getFileHealth: vi.fn<ReviewHttp['getFileHealth']>(read),
})
const kinds = () => screen.findByRole('list', { name: 'Findings' })
const works = (name: string) => screen.findByRole('region', { name })

describe('Library → File health route (#1343)', () => {
  it('keeps bounded filters and a page after the first, and no other view’s state', () => {
    expect(
      normalizeLibrarySearch({
        lens: 'all',
        view: 'file_health',
        kind: 'track_sequence_gap',
        page: '3',
        q: 'a title',
        library: 'books',
        group: 'x',
        preview: 'case-1',
      }),
    ).toEqual({
      lens: 'all',
      view: 'file_health',
      kind: 'track_sequence_gap',
      page: 3,
      q: 'a title',
      library: 'books',
    })
    expect(
      normalizeLibrarySearch({ view: 'file_health', q: 'x'.repeat(129), library: 'x'.repeat(129) }),
    ).toEqual({ lens: 'all', view: 'file_health' })
    for (const kind of ['toString', 'provider', '', 3])
      expect(normalizeLibrarySearch({ lens: 'all', view: 'file_health', kind, page: 1 })).toEqual({
        lens: 'all',
        view: 'file_health',
      })
  })

  it('asks for one kind and page with closed parameters', async () => {
    const { fetch, client } = captured()
    await client.getFileHealth(undefined, 1)
    await client.getFileHealth('format_not_prepared', 2)
    await client.getFileHealth('format_not_prepared', 1, { q: 'A & B', library: 'books' })
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([
      '/api/v1/library/file-health?page=1',
      '/api/v1/library/file-health?kind=format_not_prepared&page=2',
      '/api/v1/library/file-health?kind=format_not_prepared&page=1&q=A+%26+B&library=books',
    ])
  })

  it('keeps the chosen finding and library while searching, then clears all three', async () => {
    const user = userEvent.setup()
    const http = fileHealthHttp(
      async (kind, page, filters) => {
        const read = await paged(60)(kind, page)
        return filters?.q ? { ...read, total: 0, items: [] } : read
      },
      [library, { ...library, library: 'audio' }],
    )
    const { router } = renderRoute(`${entry}&kind=files_not_located&page=2`, http)
    await user.click(await screen.findByRole('combobox', { name: 'Library' }))
    await user.click(screen.getByRole('option', { name: 'audio' }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'all',
        view: 'file_health',
        kind: 'files_not_located',
        library: 'audio',
      }),
    )
    const input = screen.getByRole('searchbox', { name: 'Search file health' })
    await user.type(input, 'Missing')
    expect(await screen.findByText(/No matching works/)).toBeVisible()
    expect(http.getFileHealth.mock.lastCall?.[2]).toMatchObject({ q: 'Missing', library: 'audio' })
    expect(input).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Clear filters' }))
    expect(await screen.findByText('Work 1')).toBeVisible()
    expect(input).toHaveValue('')
    expect(input).toHaveFocus()
    expect(router.state.location.search).toEqual({ lens: 'all', view: 'file_health' })
  })

  it('opens an excluded item at its connection’s browser address with an encoded item id', async () => {
    const user = userEvent.setup()
    const { client, fetch } = captured()
    fetch.mockResolvedValueOnce(
      Response.json({
        ...capture.body,
        items: capture.body.items.map((item) =>
          item.item === 'folder' ? { ...item, item: 'folder/#?' } : item,
        ),
      }),
    )
    const answer = await client.getFileHealth(undefined, 1)
    const named = settingsView()
    const http = fileHealthHttp(async () => answer)
    http.getSettings = vi.fn(async () => ({
      ...named,
      document: {
        ...named.document,
        connections: named.document.connections.map((connection) => ({
          ...connection,
          name: 'primary',
          browser_address: 'https://books.invalid/abs/',
        })),
      },
    }))
    renderRoute(entry, http)
    const trigger = await screen.findByRole('button', {
      name: 'Locate book, Synthetic folder work',
    })
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
    await user.click(trigger)
    const link = await screen.findByRole('link', { name: 'Open in Audiobookshelf' })
    expect(link).toHaveAttribute('href', 'https://books.invalid/abs/item/folder%2F%23%3F')
    expect(link).toHaveAttribute('target', '_blank')
    expect(link).toHaveAttribute('rel', 'noreferrer')
    await user.click(trigger)
    expect(link).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
  })

  it('locates an unreadable title by author and library without showing the item id or inventing a URL', async () => {
    const user = userEvent.setup()
    const http = fileHealthHttp(async () => ({
      ...(await paged(1)(undefined, 1)),
      items: [
        {
          ...work(1),
          title: 'Untitled',
          excluded: { reason: 'title_unreadable', format: 'epub', audiobook: false },
        },
      ],
    }))
    http.getSettings = vi.fn(async () => settingsView())
    renderRoute(entry, http)
    await user.click(await screen.findByRole('button', { name: 'Locate book, Untitled' }))
    const handoff = screen.getByText(/In Audiobookshelf, open/)
    expect(handoff).toHaveTextContent('In Audiobookshelf, open Books. Search for “Ada Example”.')
    expect(handoff).toHaveTextContent('Check for EPUB files.')
    expect(document.body).not.toHaveTextContent('hidden-item-1')
    expect(screen.queryByRole('link', { name: 'Open in Audiobookshelf' })).toBeNull()
    expect(
      await within(await works('All')).findByRole('link', { name: 'Settings' }),
    ).toHaveAttribute('href', expect.stringContaining('group=connection'))
  })

  it('does not say an address is missing while Settings cannot be read', async () => {
    const user = userEvent.setup()
    const http = fileHealthHttp(paged(1))
    http.getSettings = vi.fn(async () => {
      throw new ApiError(503, 'unavailable')
    })
    renderRoute(entry, http)
    await user.click(await screen.findByRole('button', { name: 'Locate book, Work 1' }))
    expect(screen.getByText(/In Audiobookshelf, open/)).toBeVisible()
    expect(screen.queryByText(/Check the Browser address/)).toBeNull()
  })

  it('lists each kind with its works, and each work with what was found and what to do', async () => {
    const { client } = captured()
    const answer = await client.getFileHealth(undefined, 1)
    renderRoute(
      entry,
      fileHealthHttp(async () => answer),
    )
    const list = await kinds()
    expect(
      within(list)
        .getAllByRole('button')
        .map((button) => button.textContent),
    ).toEqual([
      'All 7 works',
      'A track is missing from the sequence 1 work',
      'Tracks are out of order 1 work',
      'Unexpected file container 1 work',
      'Protected by DRM 1 work',
      'Unsupported media 1 work',
      'Audiobook too large to read 1 work',
      'Format not read 2 works',
      'Several ebook files in one work 1 work',
    ])
    expect(within(list).getByRole('button', { name: /^All/ })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    const all = await works('All')
    // A work Library has no row for is not a link.
    expect(
      within(all)
        .getAllByRole('link')
        .map((link) => link.textContent),
    ).toEqual([
      'Ember Tide Protocol',
      'Kindle work',
      'Synthetic locked work',
      'Synthetic wide work',
    ])
    expect(within(all).getByRole('link', { name: 'Ember Tide Protocol' })).toHaveAttribute(
      'href',
      expect.stringContaining('preview=review_case_'),
    )
    expect(within(all).getByRole('link', { name: 'Synthetic wide work' })).toHaveAttribute(
      'href',
      expect.stringContaining('work=review_work_'),
    )
    for (const text of [
      'This audiobook has more than 512 audio files.',
      'Split its files into smaller works, then scan this library again.',
      'This ebook is in PDF format, which Mechanical Librarian does not read.',
      'At least one of this audiobook’s audio files is in a format Mechanical Librarian does not read.',
      'Audiobookshelf holds more than one EPUB file in this work, so Mechanical Librarian can’t tell whether it is one book. The work is not in Works, and nothing is decided or written for it, until it has one EPUB file.',
      'Give each book a folder of its own and leave no book file beside those folders. Then rescan the library in Audiobookshelf, and scan this library again. The work stays with its old folder, so check its book link and pins if a different book is left there.',
    ])
      expect(within(all).getAllByText(text)[0]).toBeInTheDocument()
    expect(within(all).queryByText('The track numbers run without a gap.')).toBeNull()
  })

  it.each([
    [
      'Kindle work',
      'This ebook is protected by DRM. Its title and other details can still be read.',
    ],
    ['Synthetic locked work', 'This EPUB is protected by DRM.'],
  ])('says why %s is protected and what to do', async (title, reason) => {
    const { client } = captured()
    const answer = await client.getFileHealth(undefined, 1)
    renderRoute(
      entry,
      fileHealthHttp(async () => answer),
    )
    const link = await screen.findByRole('link', { name: title })
    const row = link.closest('li') as HTMLElement
    expect(within(row).getByText(reason)).toBeInTheDocument()
    expect(
      within(row).getByText(
        'Replace it with an edition sold without DRM, then scan this library again.',
      ),
    ).toBeInTheDocument()
  })

  it('has a label for every kind, and the format’s name only when it is known', () => {
    expect(Object.values(fileHealthLabels).every(Boolean)).toBe(true)
    expect(
      excludedGuidance({ reason: 'format_not_prepared', format: null, audiobook: false }).reason,
    ).toBe('This ebook is in a format Mechanical Librarian does not read.')
    expect(
      excludedGuidance({ reason: 'ebook_shape_not_prepared', format: null, audiobook: false })
        .reason,
    ).toBe('Audiobookshelf does not name one ebook file for this work.')
    expect(
      excludedGuidance({ reason: 'several_ebook_files', format: null, audiobook: false }).reason,
    ).toContain('more than one ebook file of the same format in this work')
    expect(
      excludedGuidance({ reason: 'title_unreadable', format: null, audiobook: true }).recovery,
    ).toBe('Correct the title in Audiobookshelf, then scan this library again.')
  })

  it('links the Settings section a next step names', async () => {
    renderRoute(entry, fileHealthHttp(paged(1)))
    expect(
      within(await works('All')).getByRole('link', { name: 'Settings → Libraries' }),
    ).toHaveAttribute('href', expect.stringContaining('group=libraries'))
  })

  it('turns pages, and a new choice starts at the first', async () => {
    const user = userEvent.setup()
    const http = fileHealthHttp(paged(120))
    const { router } = renderRoute(`${entry}&page=2`, http)
    expect(await screen.findByText('Page 2')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /Next/ }))
    expect(await screen.findByText('Page 3')).toBeInTheDocument()
    expect(screen.getByText('Work 120')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Next/ })).toBeNull()
    await waitFor(() => expect(screen.getByRole('heading', { name: 'All' })).toHaveFocus())
    await user.click(within(await kinds()).getByRole('button', { name: /^File paths disagree/ }))
    await works('File paths disagree')
    expect(router.state.location.search).toEqual({
      lens: 'all',
      view: 'file_health',
      kind: 'files_not_located',
    })
    expect(http.getFileHealth.mock.lastCall?.slice(0, 2)).toEqual(['files_not_located', 1])
  })

  it('opens the last page when the address names one past it', async () => {
    const { router } = renderRoute(`${entry}&page=9`, fileHealthHttp(paged(60)))
    expect(await screen.findByText('Page 2')).toBeInTheDocument()
    expect(router.state.location.search).toMatchObject({ page: 2 })
  })

  it('says so when the chosen kind has no work any more, and keeps it chosen', async () => {
    renderRoute(`${entry}&kind=stream_encrypted`, fileHealthHttp(paged(3)))
    expect(await screen.findByText('No work has this finding any more.')).toBeInTheDocument()
    expect(
      within(await kinds()).getByRole('button', { name: 'Audio is encrypted 0 works' }),
    ).toHaveAttribute('aria-pressed', 'true')
  })

  it('keeps the last works under their own kind while another kind reads', async () => {
    const user = userEvent.setup()
    let finish: (value: FileHealthView) => void = () => undefined
    const held = new Promise<FileHealthView>((resolve) => {
      finish = resolve
    })
    const read = paged(3)
    renderRoute(
      entry,
      fileHealthHttp((kind: FileHealthKind | undefined, page) => (kind ? held : read(kind, page))),
    )
    await user.click(within(await kinds()).getByRole('button', { name: /^File paths disagree/ }))
    expect(await works('All')).toHaveAttribute('aria-busy', 'true')
    finish(await read('files_not_located', 1))
    expect(await works('File paths disagree')).not.toHaveAttribute('aria-busy')
  })

  it('says when nothing is found', async () => {
    renderRoute(entry, fileHealthHttp(paged(0)))
    expect(await screen.findByText('No work has a finding.')).toBeInTheDocument()
    expect(screen.queryByRole('list', { name: 'Findings' })).toBeNull()
  })

  it('names the next step when no library is connected', async () => {
    renderRoute(entry, fileHealthHttp(paged(0), []))
    expect(await screen.findByText(/No works yet\. Add a library in/)).toBeInTheDocument()
  })

  it('offers Reload when the read fails', async () => {
    const user = userEvent.setup()
    let fail = true
    renderRoute(
      entry,
      fileHealthHttp(async (kind, page) => {
        if (fail) throw new Error('synthetic')
        return await paged(1)(kind, page)
      }),
    )
    expect(await screen.findByRole('alert')).toBeInTheDocument()
    fail = false
    await user.click(screen.getByRole('button', { name: 'Reload' }))
    expect(await screen.findByText('Work 1')).toBeInTheDocument()
  })

  it('lists the files in the library folder under the works, on a read of their own', async () => {
    const user = userEvent.setup()
    let fail = true
    const http = {
      ...fileHealthHttp(paged(1)),
      getFileCensus: vi.fn<ReviewHttp['getFileCensus']>(async () => {
        if (fail) throw new Error('synthetic')
        return {
          schema_version: 'review-file-census-v1',
          page: 1,
          total: 0,
          listed: 0,
          mounts: [],
          files: [],
        }
      }),
    }
    renderRoute(entry, http)
    const files = await screen.findByRole('region', { name: 'Files in the library folder' })
    expect(await within(files).findByRole('alert')).toBeInTheDocument()
    // Its failure leaves the works as they are.
    const all = await works('All')
    expect(within(all).getByText('Work 1')).toBeInTheDocument()
    expect(all.compareDocumentPosition(files) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    fail = false
    await user.click(within(files).getByRole('button', { name: 'Reload' }))
    await waitFor(() => expect(within(files).queryByRole('alert')).toBeNull())
    expect(http.getFileHealth).toHaveBeenCalledTimes(1)
  })

  it.each<[number, string | null, ReviewHttp['getFileHealth']]>([
    [1_234, '1,234 files to check in the library folder', paged(1)],
    [1, '1 file to check in the library folder', paged(0)],
    [0, null, paged(1)],
  ])('links %i files to check from the top of the page', async (total, name, read) => {
    const user = userEvent.setup()
    const getFileCensus = vi.fn<ReviewHttp['getFileCensus']>(async () => ({
      schema_version: 'review-file-census-v1',
      page: 1,
      total,
      listed: total,
      mounts: [],
      files: [],
    }))
    renderRoute(entry, { ...fileHealthHttp(read), getFileCensus })
    const heading = await screen.findByRole('heading', { name: 'Files in the library folder' })
    await waitFor(() =>
      expect(screen.queryByText('Loading files in the library folder…')).toBeNull(),
    )
    const side = screen.getByRole('region', { name: 'File health' })
    const link = within(side).queryByRole('link')
    expect(link?.textContent ?? null).toBe(name)
    expect(getFileCensus).toHaveBeenCalledTimes(1)
    if (!link) return
    await user.click(link)
    expect(heading).toHaveFocus()
  })

  it.each<[string, ReviewHttp['getFileHealth']]>([
    ['no work has a finding', paged(0)],
    [
      'the works do not read',
      async () => {
        throw new Error('synthetic')
      },
    ],
  ])('shows the files in the library folder though %s', async (_, read) => {
    renderRoute(entry, fileHealthHttp(read))
    expect(
      await screen.findByRole('region', { name: 'Files in the library folder' }),
    ).toBeInTheDocument()
  })

  it('is read again when the library changes', () => {
    for (const topic of ['library', 'resync'] as const)
      expect(invalidationKeys({ sequence: 0, subject: null, topic })).toContainEqual([
        'file-health',
      ])
  })
})

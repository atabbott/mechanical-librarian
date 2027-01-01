import { act, cleanup, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import { ApiError, ReviewApiClient } from '../src/api/http'
import type { DuplicatesView, ReviewHttp } from '../src/api/http'
import { searchFold } from '../src/duplicates'
import { createHttp, idlePreparation, loadRouteModules, renderRoute } from './fixtures'
import {
  cartographer,
  duplicatesRead,
  group,
  groups,
  harbour,
  lanterns,
  member,
  strays,
} from './duplicatesFixtures'
import duplicatesCapture from './wire/get-library-duplicates.200.json'

beforeAll(loadRouteModules)
afterEach(cleanup)
afterEach(() => vi.unstubAllGlobals())

const library0 = {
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
const duplicatesHttp = (read: DuplicatesView | (() => Promise<DuplicatesView>)) => {
  const http = createHttp()
  return {
    ...http,
    getPreparation: vi.fn<ReviewHttp['getPreparation']>(async () => ({
      ...idlePreparation,
      libraries: [library0],
    })),
    getDuplicates: vi.fn<ReviewHttp['getDuplicates']>(
      typeof read === 'function' ? read : async () => read,
    ),
  }
}
const open = (http: ReviewHttp, entry = '/library?lens=all&view=duplicates') =>
  renderRoute(entry, http)
const cellsOf = (region: HTMLElement, header: string) =>
  Array.from(
    within(region).getByRole('rowheader', { name: header }).closest('tr')?.querySelectorAll('td') ??
      [],
  ).map((cell) => cell.textContent)
const list = () => screen.findByRole('list', { name: 'Works held more than once' })
/** The list column: heading, Match, search, selection, list and pager. */
const side = () => screen.findByRole('region', { name: 'Duplicates' })
/** The line that says what was copied, or that the browser refused. */
const copyNote = () => {
  const note = document.querySelector<HTMLElement>('.dup-batch-note')
  if (!note) throw new Error('the copy note')
  expect(note).toHaveAttribute('role', 'status')
  return note
}
/** Picks a Match level from its dropdown. */
const pickMatch = async (user: ReturnType<typeof userEvent.setup>, level: string) => {
  await user.click(screen.getByRole('combobox', { name: 'Match' }))
  await user.click(screen.getByRole('option', { name: level }))
}
const detail = (title: string) => screen.findByRole('region', { name: new RegExp(title, 'u') })
const clipboard = (writeText: (text: string) => Promise<void>) => {
  const spy = vi.fn(writeText)
  Object.defineProperty(navigator, 'clipboard', { value: { writeText: spy }, configurable: true })
  return spy
}
const phone = (matches: boolean) =>
  vi.stubGlobal(
    'matchMedia',
    (query: string) =>
      ({
        matches,
        media: query,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
      }) as unknown as MediaQueryList,
  )

describe('Library → Duplicates (#1342)', () => {
  it('reads the level it is given from the duplicates route, as a foreground or background read', async () => {
    const fetch = vi.fn<typeof globalThis.fetch>(async () => Response.json(duplicatesCapture.body))
    const client = new ReviewApiClient({
      csrf: { current: () => 'token', renew: async () => 'token' },
      fetch,
    })
    const signal = new AbortController().signal
    expect(await client.getDuplicates('title_and_creator_exact', signal, 'background')).toEqual(
      duplicatesCapture.body,
    )
    const [path, init] = fetch.mock.calls[0] ?? []
    expect(path).toBe('/api/v1/library/duplicates?match=title_and_creator_exact')
    expect(init?.signal).toBe(signal)
    expect(new Headers(init?.headers).get('X-ML-Work-Class')).toBe('background')
  })

  it('counts each tier from the groups shown and hides a tier with no works', async () => {
    open(duplicatesHttp(duplicatesRead()))
    expect(
      await screen.findByText(
        '6 works are held more than once, with 7 extra copies. Move the copies you do not want out of the library folder, then rescan the library in Audiobookshelf.',
      ),
    ).toBeVisible()
    const counts = document.querySelector<HTMLElement>('.dup-tier-counts')
    if (!counts) throw new Error('the tier counts')
    const rows = within(counts)
      .getAllByRole('listitem')
      .map((row) => row.textContent)
    // Counted per tier from the same groups the list shows.
    const expected = (['same_file', 'same_edition', 'same_work'] as const).map((tier) => {
      const inTier = groups.filter((g) => g.tier === tier)
      const extra = inTier.reduce((n, g) => n + g.members.length - 1, 0)
      return `${String(inTier.length)} works, ${String(extra)} extra copies`
    })
    expect(rows).toEqual([
      `Same file ${expected[0] ?? ''}`,
      `Same edition ${expected[1] ?? ''}`,
      `Same work ${expected[2] ?? ''}`,
    ])
    cleanup()
    // One work, one extra copy, and no empty tier (D2).
    open(duplicatesHttp(duplicatesRead({ groups: [harbour] })))
    expect(
      await screen.findByText(/^1 work is held more than once, with 1 extra copy\./u),
    ).toBeVisible()
    expect(screen.getByText('1 work, 1 extra copy')).toBeVisible()
    expect(screen.queryByText('Same edition')).toBeNull()
    expect(screen.queryByText('Same work')).toBeNull()
  })

  it('lists every group and compares the first one row by row, marking rows that differ in text', async () => {
    open(duplicatesHttp(duplicatesRead()))
    const works = await list()
    expect(
      within(works)
        .getAllByRole('button')
        .map((button) => button.textContent),
    ).toEqual([
      'Harbour of GlassIvo North. Same file, 2 copies',
      'The Salt RoadMara Venn. Same file, 2 copies',
      'A Field Guide to LanternsPetra Lund. Same edition, 3 copies',
      'Winter OrchardTomas Reyes. Same edition, 2 copies',
      'Night FerryHal Okafor. Same work, 2 copies',
      "The Cartographer's DaughterLena Moreau. Same work, 2 copiesChoose a copy to keep first",
    ])
    const first = await detail('Harbour of Glass')
    expect(within(first).getByRole('heading', { level: 2 })).toHaveTextContent(
      'Harbour of Glass by Ivo North',
    )
    expect(
      within(first).getByText(
        'The files are identical. Recommended because Audiobookshelf added it first.',
      ),
    ).toBeVisible()
    expect(within(first).getByRole('rowheader', { name: 'Running time' })).toBeVisible()
    expect(within(first).getAllByText('11 h 42 min')).toHaveLength(2)
    expect(within(first).getAllByText('412 MB')).toHaveLength(2)

    await userEvent.setup().click(within(works).getByRole('button', { name: /A Field Guide/u }))
    const lanternsDetail = await detail('A Field Guide to Lanterns')
    const headers = within(lanternsDetail)
      .getAllByRole('rowheader')
      .map((header) => header.textContent)
    // "differs" is text in the row header, never CSS content.
    expect(headers).toEqual([
      'Library',
      'Format differs',
      'Size differs',
      'ISBN or ASIN differs',
      'Publisher differs',
      'Year differs',
      'Language',
      'Path',
    ])
    const format = cellsOf(lanternsDetail, 'Format differs')
    expect(format).toEqual(['EPUB', 'EPUB', 'AZW3'])
    const size = cellsOf(lanternsDetail, 'Size differs')
    expect(size).toEqual(['6.4 MB', '2.1 MB', '3.0 MB'])
    const publisher = cellsOf(lanternsDetail, 'Publisher differs')
    expect(publisher).toEqual(['Larkspur', 'None', 'None'])
    expect(within(lanternsDetail).getByText('Rows that differ between copies are marked.'))
  })

  it('says each keep rule in its words and a format with its name', async () => {
    const user = userEvent.setup()
    const tie = group('t', 'Even Odds', {
      reason: 'tie',
      recommended: null,
      members: [member('t1'), member('t2')],
    })
    const byFormat = group('f', 'Format Wins', {
      reason: 'format',
      format_reason: 'epub',
      members: [member('f1'), member('f2', { format: 'azw3' })],
    })
    const sameNone = group('n', 'Twin Files', {
      tier: 'same_file',
      reason: 'identical_none',
      recommended: null,
      members: [member('n1'), member('n2')],
    })
    open(duplicatesHttp(duplicatesRead({ groups: [...groups, tie, byFormat, sameNone] })))
    const works = await list()
    const lines: Record<string, string> = {
      'Night Ferry': 'Recommended because it runs longer.',
      'Winter Orchard': 'Recommended because it is the larger file.',
      "The Cartographer's Daughter":
        'The copies are in different languages, so none is recommended.',
      'Even Odds': 'The details do not favour one copy, so none is recommended.',
      'Format Wins': 'Recommended because EPUB is the preferred format.',
      'Twin Files': 'The files are identical, so either copy can go.',
    }
    for (const [title, line] of Object.entries(lines)) {
      await user.click(within(works).getByRole('button', { name: new RegExp(`^${title}`, 'u') }))
      expect(within(await detail(title)).getByText(line)).toBeVisible()
    }
    // D1: the running-time tail is not said; the rows state it.
    await user.click(within(works).getByRole('button', { name: /^Night Ferry/u }))
    expect(screen.queryByText(/shorter/u)).toBeNull()
    expect(within(await detail('Night Ferry')).getByText('MP3, 75 files')).toBeVisible()
  })

  it('says Not read for a copy never read, and never marks a row differing on it', async () => {
    const user = userEvent.setup()
    const unread = group('u', 'Unread Copy', {
      reason: 'unread',
      recommended: null,
      members: [
        member('u1', { isbn: '9780857521880', publisher: 'Larkspur', year: '2019' }),
        member('u2', { isbn: '9780857521880' }),
        member('u3', { format: 'azw3', language: null, size_bytes: 3_000_000, read: false }),
      ],
    })
    open(duplicatesHttp(duplicatesRead({ groups: [unread] })))
    const region = await detail('Unread Copy')
    expect(
      within(region).getByText(
        'Mechanical Librarian has not read every copy, so none is recommended.',
      ),
    ).toBeVisible()
    expect(within(region).queryByRole('radio', { checked: true })).toBeNull()
    expect(cellsOf(region, 'ISBN or ASIN')).toEqual(['9780857521880', '9780857521880', 'Not read'])
    expect(cellsOf(region, 'Language')).toEqual(['English', 'English', 'Not read'])
    // The read copies' values decide a report row; the catalogue's rows
    // compare every copy.
    expect(cellsOf(region, 'Publisher differs')).toEqual(['Larkspur', 'None', 'Not read'])
    expect(cellsOf(region, 'Format differs')).toEqual(['EPUB', 'EPUB', 'AZW3'])
    expect(cellsOf(region, 'Size differs')).toEqual(['1.8 MB', '1.8 MB', '3.0 MB'])
    expect(within(region).queryByRole('rowheader', { name: /^Running time/u })).toBeNull()
    await user.click(screen.getByRole('radio', { name: 'Copy 1 Keep' }))
    expect(screen.getByRole('checkbox', { name: 'Select Unread Copy' })).toBeEnabled()
  })

  it('preselects the recommended Keep, none for a group with no recommendation', async () => {
    const user = userEvent.setup()
    open(duplicatesHttp(duplicatesRead()))
    const works = await list()
    await user.click(within(works).getByRole('button', { name: /^A Field Guide/u }))
    const keep = within(await detail('A Field Guide')).getByRole('group', { name: 'Keep' })
    const radios = within(keep).getAllByRole('radio')
    expect(radios.map((radio) => radio.getAttribute('name'))).toEqual(
      Array(3).fill(`keep-${lanterns.key}`),
    )
    expect(within(keep).getByRole('radio', { name: 'Copy 1 Keep' })).toBeChecked()
    expect(within(keep).getByRole('radio', { name: 'Copy 2 Keep' })).not.toBeChecked()
    expect(within(keep).getAllByText('Recommended')).toHaveLength(1)

    await user.click(within(works).getByRole('button', { name: /^The Cartographer/u }))
    const none = within(await detail('The Cartographer')).getByRole('group', { name: 'Keep' })
    expect(
      within(none)
        .getAllByRole('radio')
        .filter((radio) => (radio as HTMLInputElement).checked),
    ).toEqual([])
    expect(within(none).queryByText('Recommended')).toBeNull()
  })

  it('disables a work with no copy to keep until the owner picks one', async () => {
    const user = userEvent.setup()
    open(duplicatesHttp(duplicatesRead()))
    const works = await list()
    const box = within(works).getByRole('checkbox', { name: `Select ${cartographer.title}` })
    expect(box).toBeDisabled()
    expect(box).toHaveAccessibleDescription('Choose a copy to keep first')
    await user.click(within(works).getByRole('button', { name: /^The Cartographer/u }))
    await user.click(
      within(await detail('The Cartographer')).getByRole('radio', { name: 'Copy 2 Keep' }),
    )
    expect(box).toBeEnabled()
    expect(within(works).queryByText('Choose a copy to keep first')).toBeNull()
  })

  it('selects every work with a copy to keep and copies the other paths one per line', async () => {
    const user = userEvent.setup()
    const write = clipboard(async () => undefined)
    open(duplicatesHttp(duplicatesRead()))
    const batch = await side()
    await user.click(within(batch).getByRole('button', { name: 'Select all 5' }))
    expect(within(batch).getByText('5 works selected.')).toBeVisible()
    expect(within(batch).getByRole('button', { name: 'Clear selection' })).toBeVisible()
    await user.click(within(batch).getByRole('button', { name: 'Copy 6 paths' }))
    // Every copy of the chosen works except the one to keep, in list order.
    const paths = groups
      .filter((g) => g.recommended !== null)
      .flatMap((g) => g.members.filter((m) => m.key !== g.recommended).map((m) => m.path))
    expect(write).toHaveBeenCalledWith(paths.join('\n'))
    expect(paths).toHaveLength(6)
    expect(paths).not.toContain(lanterns.members[0]?.path)
    expect(copyNote()).toHaveTextContent(
      'Copied 6 paths, one per line. The copies to keep are not in the list.',
    )
    // A different keep changes the list; the copied line no longer claims it.
    const works = await list()
    await user.click(within(works).getByRole('button', { name: /^A Field Guide/u }))
    await user.click(
      within(await detail('A Field Guide')).getByRole('radio', { name: 'Copy 3 Keep' }),
    )
    expect(copyNote()).toBeEmptyDOMElement()
    await user.click(within(batch).getByRole('button', { name: 'Clear selection' }))
    expect(
      within(works)
        .getAllByRole('checkbox')
        .filter((box) => (box as HTMLInputElement).checked),
    ).toEqual([])
    // One work: the singular line.
    await user.click(within(works).getByRole('checkbox', { name: 'Select Harbour of Glass' }))
    expect(within(batch).getByText('1 work selected.')).toBeVisible()
    await user.click(within(batch).getByRole('button', { name: 'Copy 1 path' }))
    expect(write).toHaveBeenLastCalledWith('/audiobooks/_incoming/Harbour of Glass (1)')
    expect(copyNote()).toHaveTextContent('Copied 1 path. The copy to keep is not in the list.')
  })

  it('never claims a copy the browser refused, and lists the paths to copy by hand', async () => {
    const user = userEvent.setup()
    clipboard(async () => {
      throw new DOMException('denied', 'NotAllowedError')
    })
    open(duplicatesHttp(duplicatesRead({ groups: [harbour] })))
    const batch = await side()
    await user.click(
      within(await list()).getByRole('checkbox', { name: 'Select Harbour of Glass' }),
    )
    await user.click(within(batch).getByRole('button', { name: 'Copy 1 path' }))
    const status = copyNote()
    expect(status).toHaveTextContent(
      'The browser did not allow copying. Select the paths below and copy them.',
    )
    expect(screen.queryByText(/^Copied/u)).toBeNull()
    const paths = within(batch).getByRole('textbox', { name: /did not allow copying/u })
    expect(paths).toHaveAttribute('readonly')
    expect(paths).toHaveValue('/audiobooks/_incoming/Harbour of Glass (1)')

    const path = within(await detail('Harbour of Glass')).getByRole('button', {
      name: 'Copy path Copy 1',
    })
    await user.click(path)
    expect(path).toHaveTextContent('Not copied')
    expect(window.getSelection()?.toString()).toBe('/audiobooks/Ivo North/Harbour of Glass')
  })

  it('says Copied on one path the browser accepted', async () => {
    const user = userEvent.setup()
    const write = clipboard(async () => undefined)
    open(duplicatesHttp(duplicatesRead({ groups: [harbour] })))
    const path = within(await detail('Harbour of Glass')).getByRole('button', {
      name: 'Copy path Copy 2',
    })
    await user.click(path)
    expect(write).toHaveBeenCalledWith('/audiobooks/_incoming/Harbour of Glass (1)')
    expect(path).toHaveTextContent('Copied')
  })

  it('drops a keep choice when the work’s copies change', async () => {
    const user = userEvent.setup()
    let read = duplicatesRead()
    const http = duplicatesHttp(async () => read)
    const { queryClient } = open(http)
    const works = await list()
    await user.click(within(works).getByRole('button', { name: /^A Field Guide/u }))
    await user.click(
      within(await detail('A Field Guide')).getByRole('radio', { name: 'Copy 2 Keep' }),
    )
    // A live refetch with the same copies keeps the choice.
    await act(() => queryClient.invalidateQueries({ queryKey: ['duplicates'] }))
    expect(screen.getByRole('radio', { name: 'Copy 2 Keep' })).toBeChecked()
    // The third copy left: the choice starts over at the recommendation.
    read = duplicatesRead({
      groups: groups.map((g) => (g === lanterns ? { ...g, members: g.members.slice(0, 2) } : g)),
    })
    await act(() => queryClient.invalidateQueries({ queryKey: ['duplicates'] }))
    await waitFor(() => expect(screen.getByRole('radio', { name: 'Copy 1 Keep' })).toBeChecked())
    expect(screen.queryByRole('radio', { name: 'Copy 3 Keep' })).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Works' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it.each(['selection', 'Keep choice'])(
    'retires a resolved group’s %s on refresh without reviving it later',
    async (kind) => {
      const user = userEvent.setup()
      let read = duplicatesRead()
      const { queryClient, router } = open(duplicatesHttp(async () => read))
      const selection = await screen.findByRole('checkbox', { name: 'Select Harbour of Glass' })
      await user.click(
        kind === 'selection' ? selection : screen.getByRole('radio', { name: 'Copy 2 Keep' }),
      )
      read = duplicatesRead({ groups: groups.filter((g) => g !== harbour) })
      await act(() => queryClient.invalidateQueries({ queryKey: ['duplicates'] }))
      await waitFor(() => expect(selection).not.toBeInTheDocument())
      read = duplicatesRead()
      await act(() => queryClient.invalidateQueries({ queryKey: ['duplicates'] }))
      expect(
        await screen.findByRole('checkbox', { name: 'Select Harbour of Glass' }),
      ).not.toBeChecked()
      expect(screen.getByRole('radio', { name: 'Copy 1 Keep' })).toBeChecked()
      await user.click(screen.getByRole('button', { name: 'Works' }))
      await waitFor(() => expect(router.state.location.search.view).toBeUndefined())
    },
  )

  it('guards a choice hidden by another Match level until its own result removes it', async () => {
    const user = userEvent.setup()
    const http = duplicatesHttp(duplicatesRead())
    const { queryClient, router } = open(http)
    const selection = await screen.findByRole('checkbox', { name: 'Select Harbour of Glass' })
    await user.click(selection)
    const remaining = groups.filter((g) => g !== harbour)
    http.getDuplicates.mockResolvedValueOnce(
      duplicatesRead({ match: 'title_and_creator_exact', groups: remaining }),
    )
    await pickMatch(user, 'Same title and every author')
    await waitFor(() => expect(selection).not.toBeInTheDocument())
    const leave = screen.getByRole('button', { name: 'Works' })
    await user.click(leave)
    await user.click(await screen.findByRole('button', { name: 'Stay in Duplicates' }))
    await pickMatch(user, 'Same title and any author')
    expect(await screen.findByRole('checkbox', { name: 'Select Harbour of Glass' })).toBeChecked()
    http.getDuplicates.mockResolvedValue(duplicatesRead({ groups: remaining }))
    await act(() => queryClient.invalidateQueries({ queryKey: ['duplicates'] }))
    await waitFor(() =>
      expect(screen.queryByRole('checkbox', { name: 'Select Harbour of Glass' })).toBeNull(),
    )
    await user.click(leave)
    await waitFor(() => expect(router.state.location.search.view).toBeUndefined())
  })

  it('keeps a selection that could have fallen beyond the 5,000-group limit', async () => {
    const user = userEvent.setup()
    let read = duplicatesRead()
    const { queryClient } = open(duplicatesHttp(async () => read))
    await user.click(await screen.findByRole('checkbox', { name: 'Select Harbour of Glass' }))
    read = duplicatesRead({
      groups: Array.from({ length: 5000 }, (_, i) => ({ ...lanterns, key: String(i) })),
    })
    await act(() => queryClient.invalidateQueries({ queryKey: ['duplicates'] }))
    await waitFor(() =>
      expect(screen.queryByRole('checkbox', { name: 'Select Harbour of Glass' })).toBeNull(),
    )
    await user.click(screen.getByRole('button', { name: 'Works' }))
    expect(await screen.findByRole('dialog', { name: 'Leave Duplicates?' })).toBeVisible()
  })

  it.each(['recommendation withdrawn', 'chosen copy recommended'])(
    'drops an ineffective choice on refresh (%s)',
    async (change) => {
      const user = userEvent.setup()
      let read = duplicatesRead({ groups: [harbour] })
      const { queryClient, router } = open(duplicatesHttp(async () => read))
      const selection = await screen.findByRole('checkbox', { name: 'Select Harbour of Glass' })
      const withdraw = change === 'recommendation withdrawn'
      await user.click(withdraw ? selection : screen.getByRole('radio', { name: 'Copy 2 Keep' }))
      read = duplicatesRead({ groups: [{ ...harbour, recommended: withdraw ? null : 'g1b' }] })
      await act(() => queryClient.invalidateQueries({ queryKey: ['duplicates'] }))
      await waitFor(() => expect(selection).not.toBeChecked())
      await user.click(screen.getByRole('button', { name: 'Works' }))
      await waitFor(() => expect(router.state.location.search.view).toBeUndefined())
    },
  )

  it('links incomplete coverage at the count to the full comparison details', async () => {
    const user = userEvent.setup()
    open(
      duplicatesHttp(
        duplicatesRead({ comparison: 'in_progress', left_out: 1287, unread_files: 1 }),
      ),
    )
    const panel = await side()
    expect(within(panel).getByText('Comparison incomplete')).toBeVisible()
    expect(within(panel).getByText(/^1,287 items are in folders/u)).toBeVisible()
    await user.click(within(panel).getByRole('button', { name: 'View details' }))
    const notes = screen.getByRole('group', { name: 'Comparison details' })
    expect(notes).toHaveFocus()
    expect(vi.mocked(notes.scrollIntoView).mock.contexts).toContain(notes)
    expect(within(notes).getByText(/^1 file could not be read/u)).toBeVisible()
  })

  it.each(['selection', 'Keep choice'])(
    'guards a temporary %s when leaving Duplicates',
    async (kind) => {
      const user = userEvent.setup()
      const { router } = open(duplicatesHttp(duplicatesRead()))
      const panel = await side()
      expect(within(panel).getByText(/Your selections and Keep choices/u)).toBeVisible()
      const choice =
        kind === 'selection'
          ? within(panel).getByRole('checkbox', { name: `Select ${harbour.title}` })
          : within(await detail('Harbour')).getByRole('radio', { name: 'Copy 2 Keep' })
      await user.click(choice)
      const leave = screen.getByRole('button', { name: 'Works' })
      await user.click(leave)
      const dialog = await screen.findByRole('dialog', { name: 'Leave Duplicates?' })
      expect(within(dialog).getByRole('button', { name: 'Stay in Duplicates' })).toHaveFocus()
      await user.keyboard('{Escape}')
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
      expect(choice).toBeChecked()
      expect(router.state.location.search.view).toBe('duplicates')
      await user.click(leave)
      await user.click(await screen.findByRole('button', { name: 'Leave and clear choices' }))
      await waitFor(() => expect(router.state.location.search.view).toBeUndefined())
      await user.click(await screen.findByRole('button', { name: 'Duplicates' }))
      expect(
        within(await side()).getByRole('checkbox', { name: `Select ${harbour.title}` }),
      ).not.toBeChecked()
      expect(
        within(await detail('Harbour')).getByRole('radio', { name: 'Copy 1 Keep' }),
      ).toBeChecked()
    },
  )

  it.each(['nothing', 'a selection', 'a Keep without a recommendation'])(
    'restoring the recommended Keep leaves %s to guard',
    async (remaining) => {
      const user = userEvent.setup()
      const { router } = open(duplicatesHttp(duplicatesRead()))
      const works = await list()
      if (remaining === 'a selection') {
        await user.click(within(works).getByRole('checkbox', { name: `Select ${harbour.title}` }))
      } else if (remaining === 'a Keep without a recommendation') {
        await user.click(within(works).getByRole('button', { name: /^The Cartographer/u }))
        const other = await detail('The Cartographer')
        await user.click(within(other).getByRole('radio', { name: 'Copy 1 Keep' }))
        await user.click(within(works).getByRole('button', { name: /^Harbour/u }))
      }
      const panel = within(await detail('Harbour'))
      const recommended = panel.getByRole('radio', { name: 'Copy 1 Keep' })
      expect(recommended).toBeChecked()
      await user.click(panel.getByRole('radio', { name: 'Copy 2 Keep' }))
      expect(recommended).not.toBeChecked()
      await user.click(recommended)
      expect(recommended).toBeChecked()
      await user.click(screen.getByRole('button', { name: 'Works' }))
      if (remaining === 'nothing') {
        await waitFor(() => expect(router.state.location.search.view).toBeUndefined())
        expect(screen.queryByRole('dialog')).toBeNull()
      } else {
        expect(await screen.findByRole('dialog', { name: 'Leave Duplicates?' })).toBeVisible()
      }
    },
  )

  it('says pairs, resolved works and left-out works', async () => {
    open(
      duplicatesHttp(
        duplicatesRead({
          left_out: 1287,
          resolved: [
            { title: 'Paper Moons', authors: [] },
            { title: 'Quiet Tides', authors: [] },
            { title: 'Lamplight', authors: [] },
          ],
        }),
      ),
    )
    const pairs = await screen.findByRole('region', { name: 'Ebook and audiobook pairs' })
    expect(within(pairs).getByText('These are kept apart from the copies above.')).toBeVisible()
    expect(
      within(pairs)
        .getAllByRole('listitem')
        .map((item) => item.textContent),
    ).toEqual([
      'The Quiet Engine by June Asare: EPUB and M4B',
      'Small Hours by Ada Fenwick: EPUB and MP3',
    ])
    // The pairs region holds the pairs only. The notes after it: the items
    // not compared, counted with a thousands separator, then the resolved
    // line. The short coverage notice links here from the count.
    expect(within(pairs).queryByText(/Resolved/u)).toBeNull()
    const others = pairs.closest<HTMLElement>('.dup-others')
    if (!others) throw new Error('the notes')
    const notes = Array.from(others.querySelectorAll('ul, p')).map((node) => node.textContent)
    expect(notes.slice(1)).toEqual([
      'The Quiet Engine by June Asare: EPUB and M4BSmall Hours by Ada Fenwick: EPUB and MP3',
      '1,287 Audiobookshelf items are not compared because Mechanical Librarian can’t see their folders.',
      'Resolved since the last scan: Paper Moons, Quiet Tides and Lamplight now have one copy each.',
    ])
    // The summary sits under the comparison, above the notes.
    const summary = document.querySelector('.dup-summary-text')
    expect(summary?.textContent).toMatch(/^6 works are held more than once/u)
    expect(summary?.textContent).not.toMatch(/not compared/u)
    expect(
      summary && others.compareDocumentPosition(summary) & Node.DOCUMENT_POSITION_PRECEDING,
    ).toBeTruthy()
    cleanup()
    open(duplicatesHttp(duplicatesRead({ pairs: [], left_out: 1 })))
    expect(
      await screen.findByText('Resolved since the last scan: Paper Moons now has one copy.'),
    ).toBeVisible()
    expect(screen.queryByText('Ebook and audiobook pairs')).toBeNull()
    expect(
      screen.getByText(
        '1 Audiobookshelf item is not compared because Mechanical Librarian can’t see its folder.',
      ),
    ).toBeVisible()
  })

  it('says when no work is held twice, and when no library is connected', async () => {
    open(duplicatesHttp(duplicatesRead({ groups: [], pairs: [], resolved: [] })))
    expect(await screen.findByText('No work is held more than once.')).toBeVisible()
    expect(screen.queryByRole('group', { name: 'Several works at once' })).toBeNull()
    // The list column stays, so Match can move to a level that finds some.
    const column = await side()
    expect(within(column).getByText('No work is held more than once.')).toBeVisible()
    expect(within(column).getByRole('combobox', { name: 'Match' })).toBeVisible()
    expect(within(column).getByRole('searchbox', { name: 'Search title or author' })).toBeVisible()
    expect(screen.queryByText(/not listed yet/u)).toBeNull()
    cleanup()
    const http = createHttp()
    renderRoute('/library?lens=all&view=duplicates', http)
    const none = await screen.findByText(/No works yet\. Add a library in/u)
    expect(within(none).getByRole('link', { name: 'Settings' })).toHaveAttribute(
      'href',
      '/settings?group=libraries',
    )
    // The one line alone: no Match control and no notes on a library that
    // is not there.
    expect(screen.getByRole('heading', { name: 'Library', level: 1 })).toBeVisible()
    expect(screen.getByRole('group', { name: 'Library views' })).toBeVisible()
    expect(screen.queryByRole('combobox', { name: 'Match' })).toBeNull()
    expect(screen.queryByText(/not listed yet/u)).toBeNull()
    expect(document.querySelector('.dup-others')).toBeNull()
  })

  it('says it is loading, and a failed read with Reload', async () => {
    const user = userEvent.setup()
    open(duplicatesHttp(() => new Promise(() => undefined)))
    expect(await screen.findByText('Loading duplicates…')).toHaveAttribute('role', 'status')
    cleanup()
    const http = duplicatesHttp(duplicatesRead())
    http.getDuplicates.mockRejectedValueOnce(new ApiError(500, 'internal_error'))
    open(http)
    const alert = await screen.findByRole('alert')
    await user.click(within(alert).getByRole('button', { name: 'Reload' }))
    expect(await list()).toBeVisible()
    expect(http.getDuplicates).toHaveBeenCalledTimes(2)
  })

  it('reads the level the Match control names', async () => {
    const user = userEvent.setup()
    const http = duplicatesHttp(duplicatesRead())
    const { router } = open(http)
    const match = await screen.findByRole('combobox', { name: 'Match' })
    expect(match).toHaveTextContent('Same title and any author')
    expect(http.getDuplicates.mock.calls[0]?.[0]).toBe('title_and_creator')
    await pickMatch(user, 'Same title and every author')
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'all',
        view: 'duplicates',
        match: 'title_and_creator_exact',
      }),
    )
    await waitFor(() =>
      expect(http.getDuplicates.mock.calls.at(-1)?.[0]).toBe('title_and_creator_exact'),
    )
  })

  it('keeps a changed Keep and the selection across a Match switch and back', async () => {
    const user = userEvent.setup()
    let release: () => void = () => undefined
    const http = duplicatesHttp(async () => {
      // The other level's read is held, so its answer is pending a while.
      await new Promise<void>((resolve) => (release = resolve))
      return duplicatesRead()
    })
    http.getDuplicates.mockImplementationOnce(async () => duplicatesRead())
    open(http)
    const works = await list()
    await user.click(within(works).getByRole('button', { name: /^A Field Guide/u }))
    await user.click(
      within(await detail('A Field Guide')).getByRole('radio', { name: 'Copy 3 Keep' }),
    )
    await user.click(screen.getByRole('checkbox', { name: 'Select Night Ferry' }))
    await pickMatch(user, 'Same title and every author')
    // While the other level reads, the comparison stays as it was.
    await waitFor(() => expect(http.getDuplicates).toHaveBeenCalledTimes(2))
    // Only the Match control says the other level is loading, quietly.
    const control = screen.getByRole('combobox', { name: 'Match' }).closest('.dup-match')
    if (!(control instanceof HTMLElement)) throw new Error('the Match control')
    expect(within(control).getByRole('status')).toHaveTextContent('Loading duplicates…')
    expect(screen.getAllByText('Loading duplicates…')).toHaveLength(1)
    expect(screen.getByRole('checkbox', { name: 'Select Night Ferry' })).toBeChecked()
    act(() => release())
    await waitFor(() => expect(within(control).getByRole('status')).toHaveTextContent(''))
    await waitFor(() =>
      expect(http.getDuplicates.mock.calls.at(-1)?.[0]).toBe('title_and_creator_exact'),
    )
    await pickMatch(user, 'Same title and any author')
    act(() => release())
    await waitFor(() => expect(http.getDuplicates.mock.calls.at(-1)?.[0]).toBe('title_and_creator'))
    // The same copies make the same groups, so both choices hold.
    await user.click(within(await list()).getByRole('button', { name: /^A Field Guide/u }))
    expect(
      within(await detail('A Field Guide')).getByRole('radio', { name: 'Copy 3 Keep' }),
    ).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'Select Night Ferry' })).toBeChecked()
    expect(within(await side()).getByText('1 work selected.')).toBeVisible()
  })

  it('keeps the last level’s groups on screen and inert while another level reads (#2808)', async () => {
    const user = userEvent.setup()
    const write = clipboard(async () => undefined)
    const settle: { ok: (read: DuplicatesView) => void; fail: (error: Error) => void }[] = []
    const http = duplicatesHttp(() => new Promise((ok, fail) => settle.push({ ok, fail })))
    http.getDuplicates.mockImplementationOnce(async () => duplicatesRead())
    const { router } = open(http)
    await user.click(await screen.findByRole('checkbox', { name: 'Select Night Ferry' }))
    await pickMatch(user, 'Same title and every author')
    await waitFor(() => expect(settle).toHaveLength(1))
    const address = router.state.location.search
    const works = await list()
    const compared = await detail('Harbour of Glass')
    const selecting = screen.getByRole('group', { name: 'Several works at once' })
    for (const region of [works, compared, selecting])
      expect(region).toHaveAttribute('aria-busy', 'true')
    const kept = within(compared)
      .getAllByRole('radio')
      .map((radio) => (radio as HTMLInputElement).checked)
    const row = within(works).getByRole('button', { name: /^Night Ferry/u })
    const retained = [
      ...within(works).getAllByRole('checkbox'),
      ...within(works).getAllByRole('button'),
      ...within(selecting).getAllByRole('checkbox'),
      ...within(selecting).getAllByRole('button'),
      ...within(compared).getAllByRole('radio'),
      ...within(compared).getAllByRole('button', { name: /^Copy path Copy \d$/u }),
      screen.getByRole('button', { name: 'Copy 1 path' }),
      screen.getByRole('button', { name: 'Clear selection' }),
    ]
    for (const control of retained) {
      expect(control).toHaveAttribute('aria-disabled', 'true')
      await user.click(control)
    }
    row.focus()
    await user.keyboard('{Enter} ')
    expect(row).toHaveFocus()
    expect(write).not.toHaveBeenCalled()
    expect(router.state.location.search).toEqual(address)
    expect(screen.getByText('1 work selected.')).toBeVisible()
    expect(screen.getByRole('checkbox', { name: 'Select Night Ferry' })).toBeChecked()
    expect(
      within(compared)
        .getAllByRole('radio')
        .map((radio) => (radio as HTMLInputElement).checked),
    ).toEqual(kept)
    // Match and the search still answer, and going back shows that level’s
    // own groups at once, read again behind them.
    await user.type(screen.getByRole('searchbox', { name: 'Search title or author' }), 'ferry')
    await waitFor(async () => expect(within(await list()).getAllByRole('button')).toHaveLength(1))
    await user.clear(screen.getByRole('searchbox', { name: 'Search title or author' }))
    await pickMatch(user, 'Same title and any author')
    await waitFor(async () => expect(await list()).not.toHaveAttribute('aria-busy'))
    await user.click(screen.getByRole('button', { name: 'Copy 1 path' }))
    expect(write).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(settle).toHaveLength(2))
    act(() => settle[1]?.ok(duplicatesRead()))
    // A failed read is read again, and its answer can be acted on.
    await pickMatch(user, 'Same title and every author')
    await waitFor(() => expect(settle).toHaveLength(3))
    act(() => settle[2]?.fail(new ApiError(500, 'internal_error')))
    await user.click(
      within(await screen.findByRole('alert')).getByRole('button', { name: 'Reload' }),
    )
    await waitFor(() => expect(settle).toHaveLength(4))
    act(() => settle[3]?.ok(duplicatesRead()))
    const again = screen.findByRole('checkbox', { name: 'Select Night Ferry' })
    expect(await again).toBeChecked()
    await user.click(await again)
    expect(await again).not.toBeChecked()
  })

  it('on a phone keeps Match in the list column, the notes after it, and an open group alone', async () => {
    phone(true)
    const user = userEvent.setup()
    open(duplicatesHttp(duplicatesRead({ left_out: 2 })))
    const works = await list()
    expect(within(await side()).getByRole('combobox', { name: 'Match' })).toBeVisible()
    // The summary and notes follow the list column, outside the comparison.
    const notes = document.querySelector<HTMLElement>('.dup-page > .dup-below .dup-others')
    if (!notes) throw new Error('the notes')
    expect(document.querySelector('.workspace-detail .dup-below')).toBeNull()
    await user.click(within(works).getByRole('button', { name: /^Winter Orchard/u }))
    await detail('Winter Orchard')
    expect(document.querySelector('.dup-summary-text')).toBeNull()
    expect(document.querySelector('.dup-others')).toBeNull()
  })

  it('on a phone opens a group in the address, focuses it, and returns to its row', async () => {
    phone(true)
    const user = userEvent.setup()
    const { router } = open(duplicatesHttp(duplicatesRead()))
    const works = await list()
    const row = within(works).getByRole('button', { name: /^Winter Orchard/u })
    await user.click(row)
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'all',
        view: 'duplicates',
        group: 'g4',
      }),
    )
    const heading = within(await detail('Winter Orchard')).getByRole('heading', { level: 2 })
    await waitFor(() => expect(heading).toHaveFocus())
    expect(document.querySelector('.dup-compare')).toHaveClass('has-selection')
    await user.click(screen.getByRole('button', { name: 'All duplicates' }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', view: 'duplicates' }),
    )
    expect(document.querySelector('.dup-compare')).not.toHaveClass('has-selection')
    await waitFor(() =>
      expect(within(works).getByRole('button', { name: /^Winter Orchard/u })).toHaveFocus(),
    )
    // Back returns to the open group, and Back again to the list and its row.
    act(() => router.history.back())
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'all',
        view: 'duplicates',
        group: 'g4',
      }),
    )
    act(() => router.history.back())
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', view: 'duplicates' }),
    )
    await waitFor(() =>
      expect(within(works).getByRole('button', { name: /^Winter Orchard/u })).toHaveFocus(),
    )
  })

  it('opens the group the address names, and the first when it names none still listed', async () => {
    open(duplicatesHttp(duplicatesRead()), '/library?lens=all&view=duplicates&group=g5')
    expect(await detail('Night Ferry')).toBeVisible()
    expect(document.querySelector('.dup-compare')).toHaveClass('has-selection')
    cleanup()
    open(duplicatesHttp(duplicatesRead()), '/library?lens=all&view=duplicates&group=gone')
    expect(await detail('Harbour of Glass')).toBeVisible()
    expect(document.querySelector('.dup-compare')).not.toHaveClass('has-selection')
  })
})

// Thirty synthetic works, two copies each: page 1 holds 25, page 2 holds 5.
const many = Array.from({ length: 30 }, (_, i) => {
  const n = String(i + 1).padStart(2, '0')
  return group(`m${n}`, `Volume ${n}`, {
    authors: [i % 2 ? 'Odd Writer' : 'Even Writer'],
    members: [member(`m${n}a`), member(`m${n}b`, { path: `/books/extra/${n}` })],
  })
})

describe('files that hold a work’s bytes and are no work (#1344)', () => {
  it('says where each one is, offers no Keep for it and never compares it', async () => {
    open(duplicatesHttp(duplicatesRead({ groups: [strays] })))
    const region = await detail('The Glass Orchard')
    expect(
      within(region).getByText(
        'The files are identical. Recommended because it is the only copy that is a work in Audiobookshelf.',
      ),
    ).toBeVisible()
    // Only the work can be kept.
    expect(within(region).getAllByRole('radio')).toHaveLength(1)
    expect(within(region).getByRole('radio', { name: 'Copy 1 Keep' })).toBeChecked()
    const heads = Array.from(region.querySelectorAll('thead th')).map((th) => th.textContent)
    // The link is reported as a link: the copy to keep names it, and only
    // the link says removing it frees no space.
    expect(heads).toEqual([
      'Copy 1KeepRecommendedLink to the same file as Copy 4.',
      'Copy 2Not added to Audiobookshelf. Same file as Copy 1.',
      'Copy 3Extra file in a work. Same file as Copy 1.',
      'Copy 4, a linkNot added to Audiobookshelf.Link to the same file as Copy 1. Removing it frees no space.',
    ])
    // A link is no extra copy; the count names it apart.
    expect(within(region).getByText('3 copies, 1 link')).toBeVisible()
    // A copy that is no work states its library, format and size, and
    // nothing a report says, so no row differs on it and none reads Not read.
    expect(cellsOf(region, 'Library')).toEqual(['Ebooks', 'Ebooks', 'Ebooks', 'Ebooks'])
    expect(cellsOf(region, 'Size')).toEqual(['1.8 MB', '1.8 MB', '1.8 MB', '1.8 MB'])
    expect(cellsOf(region, 'Language')).toEqual(['English', '', '', ''])
    expect(within(region).queryByText('differs')).toBeNull()
    expect(within(region).queryByText('Not read')).toBeNull()
    expect(within(region).getByRole('button', { name: 'Copy path Copy 4, a link' })).toBeVisible()
    expect(cellsOf(region, 'Path').map((cell) => cell.replace(/Copy path$/u, ''))).toEqual([
      '/books/Noor Haddad/The Glass Orchard',
      '/books/Downloads/The Glass Orchard.epub',
      '/books/Noor Haddad/The Glass Orchard/The Glass Orchard (1).epub',
      '/books/Backup/The Glass Orchard.epub',
    ])
    expect(screen.queryByText(/not listed yet/u)).toBeNull()
  })

  it('still names the work’s copy when two files that are no work link to each other', async () => {
    const work = strays.members.map((m) => {
      if (m.key === 'g7a') return { ...m, link_to: null }
      if (m.key === 'g7b') return { ...m, link_to: 'g7d' }
      return m.key === 'g7d' ? { ...m, link_to: 'g7b' } : m
    })
    open(duplicatesHttp(duplicatesRead({ groups: [{ ...strays, members: work }] })))
    const region = await detail('The Glass Orchard')
    const heads = Array.from(region.querySelectorAll('thead th')).map((th) => th.textContent)
    // Removing both does free the space, so only the link says it does not.
    expect([heads[1], heads[3]]).toEqual([
      'Copy 2Not added to Audiobookshelf. Same file as Copy 1.Link to the same file as Copy 4.',
      'Copy 4, a linkNot added to Audiobookshelf. Same file as Copy 1.Link to the same file as Copy 2. Removing it frees no space.',
    ])
  })

  it('copies the files to move, the one inside the work to keep included', async () => {
    const user = userEvent.setup()
    const write = clipboard(async () => undefined)
    open(duplicatesHttp(duplicatesRead({ groups: [strays] })))
    await user.click(
      within(await list()).getByRole('checkbox', { name: 'Select The Glass Orchard' }),
    )
    await user.click(screen.getByRole('button', { name: 'Copy 3 paths' }))
    expect(write).toHaveBeenCalledExactlyOnceWith(
      [
        '/books/Downloads/The Glass Orchard.epub',
        '/books/Noor Haddad/The Glass Orchard/The Glass Orchard (1).epub',
        '/books/Backup/The Glass Orchard.epub',
      ].join('\n'),
    )
  })
})

describe('how far the comparison is, and what it leaves out (#1344)', () => {
  it('says the files are not all compared yet, and an empty list says so far', async () => {
    open(duplicatesHttp(duplicatesRead({ groups: [], comparison: 'in_progress' })))
    expect(
      await screen.findByText('No work is held more than once in the files compared so far.'),
    ).toBeVisible()
    expect(
      screen.getByText(
        'Mechanical Librarian has not finished comparing the files in the library folders. Copies it has not compared yet are not listed.',
      ),
    ).toBeVisible()
  })

  it('says nothing of the comparison once it is finished or when no folder is walked', async () => {
    for (const comparison of ['finished', 'none'] as const) {
      open(duplicatesHttp(duplicatesRead({ groups: [], comparison })))
      expect(await screen.findByText('No work is held more than once.')).toBeVisible()
      expect(screen.queryByText(/has not finished comparing/u)).toBeNull()
      cleanup()
    }
  })

  it('counts the files not read and the items with no main file apart', async () => {
    open(
      duplicatesHttp(
        duplicatesRead({
          comparison: 'not_started',
          unread_files: 2,
          no_main_file: 1,
          left_out: 3,
        }),
      ),
    )
    expect(within(await side()).getByText('1 item has no main file.')).toBeVisible()
    expect(
      await screen.findByText('2 files could not be read, so they are not compared.'),
    ).toBeVisible()
    expect(
      screen.getByText(
        '1 Audiobookshelf item holds several books and none is its main file, so it is not compared.',
      ),
    ).toBeVisible()
    expect(
      screen.getByText(
        '3 Audiobookshelf items are not compared because Mechanical Librarian can’t see their folders.',
      ),
    ).toBeVisible()
    expect(screen.getByText(/has not finished comparing/u)).toBeVisible()
    cleanup()
    open(duplicatesHttp(duplicatesRead({ unread_files: 1, no_main_file: 4 })))
    expect(within(await side()).getByText('4 items have no main file.')).toBeVisible()
    expect(
      await screen.findByText('1 file could not be read, so it is not compared.'),
    ).toBeVisible()
    expect(
      screen.getByText(
        '4 Audiobookshelf items hold several books and none is their main file, so they are not compared.',
      ),
    ).toBeVisible()
  })

  it('counts a link apart from the extra copies, and copies past those shown', async () => {
    const more = { ...strays, files_not_shown: 12 }
    open(duplicatesHttp(duplicatesRead({ groups: [more] })))
    expect(
      await screen.findByText(/^1 work is held more than once, with 14 extra copies and 1 link\./u),
    ).toBeVisible()
    expect(screen.getByText('1 work, 14 extra copies, 1 link')).toBeVisible()
    const region = await detail('The Glass Orchard')
    expect(
      within(region).getByText('12 more copies are not shown, and their paths are not copied.'),
    ).toBeVisible()
    expect(within(region).getByText('15 copies, 1 link')).toBeVisible()
  })

  it.each([
    [1, 1, '1 more link is not shown, and its path is not copied.', '3 copies, 2 links'],
    [
      3,
      2,
      '3 more copies and links are not shown, and their paths are not copied.',
      '4 copies, 3 links',
    ],
  ])(
    'counts %i files not shown, %i of them links, apart from the copies',
    async (files_not_shown, links_not_shown, note, heading) => {
      const more = { ...strays, files_not_shown, links_not_shown }
      open(duplicatesHttp(duplicatesRead({ groups: [more] })))
      const region = await detail('The Glass Orchard')
      expect(within(region).getByText(note)).toBeVisible()
      expect(within(region).getByText(heading)).toBeVisible()
    },
  )
})

describe('works of one file, links alone, and copies not in the answer (#1344)', () => {
  const twoTitles = group('g8', 'The Tide Clock', {
    authors: ['Mira Holt'],
    tier: 'same_file',
    reason: 'added_first',
    members: [
      member('g8a', { title: 'The Tide Clock', authors: ['Mira Holt'] }),
      member('g8b', { title: 'Tide Clock: A Novel', authors: ['M. Holt'] }),
    ],
  })

  it('shows Title and Author rows only when the works differ, marked as differing', async () => {
    open(duplicatesHttp(duplicatesRead({ groups: [twoTitles] })))
    const region = await detail('The Tide Clock')
    expect(within(region).getByRole('row', { name: /^Title differs/u })).toHaveTextContent(
      'The Tide ClockTide Clock: A Novel',
    )
    expect(within(region).getByRole('row', { name: /^Author differs/u })).toHaveTextContent(
      'Mira HoltM. Holt',
    )
    cleanup()
    open(duplicatesHttp(duplicatesRead({ groups: [harbour] })))
    const same = await detail('Harbour of Glass')
    expect(within(same).queryByRole('row', { name: /^Title/u })).toBeNull()
    expect(within(same).queryByRole('row', { name: /^Author/u })).toBeNull()
  })

  it('finds a group by the title or author of any of its works', async () => {
    const user = userEvent.setup()
    open(duplicatesHttp(duplicatesRead({ groups: [twoTitles, harbour] })))
    await user.type(
      await screen.findByRole('searchbox', { name: 'Search title or author' }),
      'novel',
    )
    const titles = within(await list())
      .getAllByRole('button')
      .map((b) => b.querySelector('.dup-list-title')?.textContent)
    expect(titles).toEqual(['The Tide Clock'])
  })

  it('counts links alone without "0 extra copies"', async () => {
    const linked = (key: string, title: string) =>
      group(key, title, {
        tier: 'same_file',
        reason: 'added_first',
        members: [
          member(`${key}a`, { link_to: `${key}b` }),
          member(`${key}b`, { link_to: `${key}a` }),
        ],
      })
    open(duplicatesHttp(duplicatesRead({ groups: [linked('l1', 'Alder'), linked('l2', 'Birch')] })))
    expect(
      await screen.findByText(/^2 works are held more than once, with 2 links\./u),
    ).toBeVisible()
    expect(screen.getByText('2 works, 2 links')).toBeVisible()
    expect(screen.getByText('2 works · 2 links')).toBeVisible()
    expect(screen.queryByText(/0 extra/u)).toBeNull()
  })

  it('shows the size of a copy that is no work when the work states none', async () => {
    const loose = group('g8', 'Lantern Street', {
      tier: 'same_file',
      reason: 'only_item',
      members: [
        member('g8a', { size_bytes: null }),
        member('g8b', {
          placement: 'not_added',
          read: false,
          language: null,
          size_bytes: 3_000_000,
          same_as: 'g8a',
        }),
      ],
    })
    open(duplicatesHttp(duplicatesRead({ groups: [loose] })))
    const region = await detail('Lantern Street')
    expect(within(region).getByRole('row', { name: /^Size None 3\.0 MB$/u })).toBeVisible()
  })

  it('names no copy a file is the same as when that copy is not in the answer', async () => {
    const away = group('g9', 'Lantern Street', {
      tier: 'same_file',
      reason: 'only_item',
      members: [
        member('g9a'),
        member('g9b', { placement: 'not_added', read: false, language: null, same_as: 'gone' }),
      ],
    })
    open(duplicatesHttp(duplicatesRead({ groups: [away] })))
    const region = await detail('Lantern Street')
    expect(within(region).getByText('Not added to Audiobookshelf.')).toBeVisible()
    expect(within(region).queryByText(/Same file as/u)).toBeNull()
  })
})

describe('folders that hold a copy to keep (#2807)', () => {
  const shared = (n: string, paths: string[]) =>
    group(n, `Work ${n}`, {
      recommended: `${n}0`,
      members: paths.map((path, i) => member(`${n}${String(i)}`, { path })),
    })
  const select = async (user: ReturnType<typeof userEvent.setup>, ...titles: string[]) => {
    for (const title of titles)
      await user.click(within(await list()).getByRole('checkbox', { name: `Select ${title}` }))
  }

  it('leaves a shared folder out of the copied list, the count and the list by hand', async () => {
    const user = userEvent.setup()
    const write = clipboard(async () => {
      throw new DOMException('denied', 'NotAllowedError')
    })
    const groups = [
      shared('a', ['/books/same', '/books/same', '/books/other']),
      // This folder holds the copy to keep; the last one only starts alike.
      shared('b', ['/books/outer/inner', '/books/outer/', '/books/outer/inn']),
    ]
    open(duplicatesHttp(duplicatesRead({ groups })))
    await select(user, 'Work a')
    expect(
      screen.getByText(
        '1 folder is not in the list, because moving it would also move a copy to keep. Look at the files in that folder yourself.',
      ),
    ).toBeVisible()
    await select(user, 'Work b')
    const button = screen.getByRole('button', { name: 'Copy 2 paths' })
    expect(button).toHaveAccessibleDescription(
      '2 folders are not in the list, because moving them would also move a copy to keep. Look at the files in those folders yourself.',
    )
    await user.click(button)
    const safe = '/books/other\n/books/outer/inn'
    expect(write).toHaveBeenCalledExactlyOnceWith(safe)
    expect(screen.getByRole('textbox', { name: /did not allow copying/u })).toHaveValue(safe)
  })

  it('still protects the copy to keep of a work the search hides', async () => {
    const user = userEvent.setup()
    const write = clipboard(async () => undefined)
    const groups = [
      {
        ...shared('a', ['/books/a', '/books/Inbox', '/books//old/a/', '/books/old/a']),
        title: 'Harbour',
      },
      shared('b', ['/books/Inbox/b', '/books/old/b']),
    ]
    open(duplicatesHttp(duplicatesRead({ groups })))
    await user.type(
      await screen.findByRole('searchbox', { name: 'Search title or author' }),
      'harbour',
    )
    await waitFor(async () => expect(within(await list()).getAllByRole('button')).toHaveLength(1))
    await select(user, 'Harbour')
    await user.click(screen.getByRole('button', { name: 'Copy 1 path' }))
    expect(write).toHaveBeenCalledExactlyOnceWith('/books/old/a')
    expect(screen.getByText(/^1 folder is not in the list/u)).toBeVisible()
  })

  it('offers no copy when every folder holds a copy to keep', async () => {
    const user = userEvent.setup()
    const write = clipboard(async () => undefined)
    open(
      duplicatesHttp(
        duplicatesRead({
          groups: [
            shared('a', ['/books/same', '/books/same']),
            shared('b', ['/books/b', '/books/both', '/books/b']),
          ],
        }),
      ),
    )
    await select(user, 'Work a')
    const button = screen.getByRole('button', { name: 'Copy paths' })
    expect(button).toHaveAttribute('aria-disabled', 'true')
    expect(button).toHaveAccessibleDescription(
      'No paths to copy, because moving the folder would also move a copy to keep. Look at the files in that folder yourself.',
    )
    await user.click(button)
    expect(write).not.toHaveBeenCalled()
    expect(copyNote()).toBeEmptyDOMElement()
    // Another work's safe folder can still be copied.
    await select(user, 'Work b')
    await user.click(screen.getByRole('button', { name: 'Copy 1 path' }))
    expect(write).toHaveBeenCalledExactlyOnceWith('/books/both')
  })

  it('checks the copies to keep on every page, and again when Keep changes', async () => {
    const user = userEvent.setup()
    const write = clipboard(async () => undefined)
    const first = shared('a', ['/books/a', '/books/shared'])
    const last = shared('z', ['/books/z', '/books/shared'])
    open(duplicatesHttp(duplicatesRead({ groups: [first, ...many, last] })))
    await select(user, 'Work a')
    expect(screen.getByRole('button', { name: 'Copy 1 path' })).toBeVisible()
    await user.click(screen.getByRole('button', { name: /Next/u }))
    await user.click(within(await list()).getByRole('button', { name: /^Work z/u }))
    await user.click(within(await detail('Work z')).getByRole('radio', { name: 'Copy 2 Keep' }))
    // The folder to move for one work is now the one to keep for the other.
    const button = screen.getByRole('button', { name: 'Copy paths' })
    await user.click(button)
    expect(write).not.toHaveBeenCalled()
    await user.click(within(await detail('Work z')).getByRole('radio', { name: 'Copy 1 Keep' }))
    await user.click(screen.getByRole('button', { name: 'Copy 1 path' }))
    expect(write).toHaveBeenCalledExactlyOnceWith('/books/shared')
  })
})

describe('the form a search is compared in (#2794)', () => {
  it.each([
    ['Die Räuber', 'rauber'],
    ['Das Schloß', 'SCHLOSS'],
    ["L'Été", "l'ete"],
    ['Œuvres', 'oeuvres'],
    ['Smørrebrød', 'smorrebrod'],
    ['Tháp đá', 'thap da'],
    ['Łódź', 'lodz'],
    ['Kızıl Şehir', 'KIZIL SEHIR'],
    ['İstanbul', 'istanbul'],
    ['ΣΊΣΥΦΟΣ', 'σισυφος'],
    ['Полёт', 'полет'],
    ['كَلِيلَة', 'كليلة'],
    ['שִׁיר', 'שיר'],
    ['Räu\u00adber', 'rauber'],
  ])('finds %s by %s, in either Unicode form', (stored, typed) => {
    for (const form of ['NFC', 'NFD'] as const)
      expect(searchFold(stored.normalize(form))).toContain(searchFold(typed))
  })

  it('still tells apart a mark that makes another letter', () => {
    expect(searchFold('ガラス')).not.toBe(searchFold('カラス'))
    expect(searchFold('أمل')).not.toBe(searchFold('امل'))
    expect(searchFold('की')).not.toBe(searchFold('क'))
    expect(searchFold('돌')).not.toBe(searchFold('도'))
    expect(searchFold('Räuber')).not.toBe(searchFold('Raeuber'))
  })
})

describe('Library → Duplicates search, pages and selection (#2194)', () => {
  it('lists 25 works a page, keeps the page in the address, and opens a named group on its page', async () => {
    const user = userEvent.setup()
    const { router } = open(duplicatesHttp(duplicatesRead({ groups: many })))
    const titles = async () =>
      within(await list())
        .getAllByRole('button')
        .map((button) => button.querySelector('.dup-list-title')?.textContent)
    expect(await titles()).toHaveLength(25)
    expect(within(await side()).getByText('30 works · 30 extra copies')).toBeVisible()
    expect(within(await side()).getByText('Page 1')).toBeVisible()
    expect(screen.queryByRole('button', { name: /Previous/u })).toBeNull()
    await user.click(screen.getByRole('button', { name: /Next/u }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', view: 'duplicates', page: 2 }),
    )
    // Next is gone on the last page; focus moves to the page's first work.
    await waitFor(async () =>
      expect(within(await list()).getByRole('button', { name: /^Volume 26/u })).toHaveFocus(),
    )
    expect(await titles()).toEqual([
      'Volume 26',
      'Volume 27',
      'Volume 28',
      'Volume 29',
      'Volume 30',
    ])
    expect(screen.queryByRole('button', { name: /Next/u })).toBeNull()
    await user.click(screen.getByRole('button', { name: /Previous/u }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', view: 'duplicates' }),
    )
    cleanup()
    open(
      duplicatesHttp(duplicatesRead({ groups: many })),
      '/library?lens=all&view=duplicates&group=m28',
    )
    expect(await detail('Volume 28')).toBeVisible()
    expect(within(await side()).getByText('Page 2')).toBeVisible()
    cleanup()
    // A page past the last shows the last.
    open(
      duplicatesHttp(duplicatesRead({ groups: many })),
      '/library?lens=all&view=duplicates&page=9',
    )
    expect(within(await side()).getByText('Page 2')).toBeVisible()
  })

  it('selects this page, or every work on every page, and says how many are on other pages', async () => {
    const user = userEvent.setup()
    const write = clipboard(async () => undefined)
    open(duplicatesHttp(duplicatesRead({ groups: many })))
    const column = await side()
    const selection = within(column).getByRole('group', { name: 'Several works at once' })
    await user.click(within(selection).getByRole('checkbox', { name: 'Select this page' }))
    expect(within(column).getByText('25 works selected.')).toBeVisible()
    await user.click(screen.getByRole('button', { name: /Next/u }))
    // Seen from page 2, the 25 are all elsewhere; this page is not selected.
    await waitFor(() =>
      expect(
        within(column).getByText('25 works selected, 25 of them on other pages.'),
      ).toBeVisible(),
    )
    expect(within(selection).getByRole('checkbox', { name: 'Select this page' })).not.toBeChecked()
    await user.click(within(selection).getByRole('button', { name: 'Select all 30' }))
    expect(within(column).getByText('30 works selected, 25 of them on other pages.')).toBeVisible()
    expect(within(selection).getByRole('checkbox', { name: 'Select this page' })).toBeChecked()
    // Every copy not kept, on every page, one per line.
    await user.click(within(column).getByRole('button', { name: 'Copy 30 paths' }))
    expect(write).toHaveBeenCalledWith(many.map((g) => g.members[1]?.path).join('\n'))
    // Clearing this page leaves the other page's selection.
    await user.click(within(selection).getByRole('checkbox', { name: 'Select this page' }))
    expect(within(column).getByText('25 works selected, 25 of them on other pages.')).toBeVisible()
    await user.click(within(column).getByRole('button', { name: 'Clear selection' }))
    expect(within(column).queryByText(/selected/u)).toBeNull()
    expect(within(selection).getByRole('checkbox', { name: 'Select this page' })).toHaveFocus()
  })

  it('searches title and author, puts the search in the address, and selects only what matches', async () => {
    const user = userEvent.setup()
    const write = clipboard(async () => undefined)
    const { router } = open(duplicatesHttp(duplicatesRead({ groups: many })))
    const column = await side()
    await user.type(
      within(column).getByRole('searchbox', { name: 'Search title or author' }),
      'odd 1',
    )
    await waitFor(() =>
      expect(
        within(column)
          .getAllByRole('checkbox', { name: /^Select Volume/u })
          .map((box) => box.getAttribute('aria-label')),
      ).toEqual([
        'Select Volume 10',
        'Select Volume 12',
        'Select Volume 14',
        'Select Volume 16',
        'Select Volume 18',
      ]),
    )
    await waitFor(() => expect(router.state.location.search).toMatchObject({ q: 'odd 1' }))
    expect(screen.queryByRole('button', { name: /Next/u })).toBeNull()
    await user.click(within(column).getByRole('button', { name: 'Select all 5' }))
    await user.click(within(column).getByRole('button', { name: 'Copy 5 paths' }))
    expect(write).toHaveBeenCalledWith(
      ['10', '12', '14', '16', '18'].map((n) => `/books/extra/${n}`).join('\n'),
    )
    // A search that names nothing says so, and Clear search brings the list back.
    const box = within(column).getByRole('searchbox', { name: 'Search title or author' })
    await user.clear(box)
    await user.type(box, 'nobody')
    expect(await within(column).findByText('No works match this search.')).toBeVisible()
    await user.click(within(column).getByRole('button', { name: 'Clear search' }))
    expect(box).toHaveValue('')
    expect(box).toHaveFocus()
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', view: 'duplicates' }),
    )
    expect(within(await list()).getAllByRole('checkbox')).toHaveLength(25)
  })

  it.each([
    ['Die Räuber'.normalize('NFD'), 'räuber'.normalize('NFC')],
    ['Die Räuber'.normalize('NFC'), 'RÄUBER'.normalize('NFD')],
    ['İstanbul', 'istanbul'],
    ['Kızıl', 'KIZIL'],
  ])('finds %s by typing %s (#2556)', async (title, typed) => {
    const user = userEvent.setup()
    open(
      duplicatesHttp(
        duplicatesRead({
          groups: [...many, group('typed', title, { members: [member('typed')] })],
        }),
      ),
    )
    const column = await side()
    await user.type(
      within(column).getByRole('searchbox', { name: 'Search title or author' }),
      typed,
    )
    await waitFor(() =>
      expect(within(column).getAllByRole('checkbox', { name: /^Select (?!this)/u })).toHaveLength(
        1,
      ),
    )
    expect(within(column).getByRole('checkbox', { name: `Select ${title}` })).toBeVisible()
  })

  it('keeps focus in the search box when a search hides the open group and lets it back', async () => {
    const user = userEvent.setup()
    open(
      duplicatesHttp(duplicatesRead({ groups: many })),
      '/library?lens=all&view=duplicates&group=m04',
    )
    expect(await detail('Volume 04')).toBeVisible()
    const box = within(await side()).getByRole('searchbox', { name: 'Search title or author' })
    await user.click(box)
    await user.type(box, 'Volume 0x')
    expect(await within(await side()).findByText('No works match this search.')).toBeVisible()
    await user.type(box, '{Backspace}4')
    expect(await detail('Volume 04')).toBeVisible()
    expect(box).toHaveFocus()
  })

  it('keeps a search the address has not caught up with when a group or page opens', async () => {
    const user = userEvent.setup()
    const { router } = open(duplicatesHttp(duplicatesRead({ groups: many })))
    const box = within(await side()).getByRole('searchbox', { name: 'Search title or author' })
    // Typed and picked inside the search's short wait, before the address moves.
    await user.type(box, 'Volume 12')
    await user.click(within(await list()).getByRole('button', { name: /Volume 12/u }))
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ q: 'Volume 12', group: 'm12' }),
    )
    expect(box).toHaveValue('Volume 12')
    expect(await detail('Volume 12')).toBeVisible()
  })

  it('goes back from a group to the page that listed it', async () => {
    phone(true)
    const user = userEvent.setup()
    const { router } = open(
      duplicatesHttp(duplicatesRead({ groups: many })),
      '/library?lens=all&view=duplicates&group=m28',
    )
    expect(await detail('Volume 28')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'All duplicates' }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', view: 'duplicates', page: 2 }),
    )
    const works = await list()
    await waitFor(() =>
      expect(within(works).getByRole('button', { name: /^Volume 28/u })).toHaveFocus(),
    )
  })
})

import { act, cleanup, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import { ApiError, ReviewApiClient } from '../src/api/http'
import type {
  GenreChange,
  GenreListView,
  GenreMeaning,
  GenreName,
  GenreRow,
  GenreSearchView,
  GenreUnknownName,
  ReviewHttp,
} from '../src/api/http'
import { invalidationKeys } from '../src/liveInvalidation'
import { normalizeLibrarySearch } from '../src/router'
import {
  createHttp,
  focusSettled,
  idlePreparation,
  loadRouteModules,
  renderRoute,
} from './fixtures'

beforeAll(loadRouteModules)
afterEach(cleanup)
afterEach(() => vi.unstubAllGlobals())

// Synthetic genres and names only. A token or id stands for the name or genre
// it was made from, as the server's do.
const hex = (text: string) => {
  let out = ''
  for (const char of text) out += char.codePointAt(0)?.toString(16) ?? ''
  return out.padEnd(64, '0').slice(0, 64)
}
const genreRow = (name: string, works: number, state: GenreRow['state'] = 'starter'): GenreRow => ({
  id: hex(`g-${name}`),
  name,
  starter_name: state === 'added' ? null : name,
  state,
  works,
})
const means = (...genres: string[]): GenreMeaning => ({
  kind: 'genres',
  genres: genres.map((name) => hex(`g-${name}`)),
})
const nameRow = (
  name: string,
  meaning: GenreMeaning,
  works: number,
  mine = false,
  starter: GenreMeaning | null = meaning,
): GenreName => ({ token: hex(`n-${name}`), name, meaning, starter, mine, works })
const unknownRow = (name: string, held: number, offered: number): GenreUnknownName => ({
  token: hex(`n-${name}`),
  name,
  held,
  offered,
})

/** A small library list the fake server below changes as the real one would. */
const startingList = (): GenreListView => ({
  schema_version: 'review-genre-list-v1',
  library: 'books',
  libraries: [{ library: 'books', label: 'Books' }],
  revision: 4,
  owner_rows: 1,
  genres: [
    genreRow('Horror', 53),
    genreRow('Western', 15),
    genreRow('Fantasy', 352),
    genreRow('Humor', 42, 'renamed'),
  ].map((genre) => (genre.name === 'Humor' ? { ...genre, starter_name: 'Humour' } : genre)),
  names: [
    nameRow('Horror Tales', means('Horror'), 3),
    nameRow('Ghosts', means('Horror'), 4),
    nameRow('Weird Tales', means('Horror', 'Fantasy'), 2),
    nameRow('Gothic', means('Horror'), 7, true, null),
    nameRow('Audiobook', { kind: 'left_out', reason: 'format' }, 1830),
    nameRow('Fiction', { kind: 'left_out', reason: 'too_broad' }, 2511),
    nameRow('Must Read', { kind: 'left_out', reason: 'yours' }, 14, true, null),
  ],
  unknown: {
    total: 3,
    names: [
      unknownRow('Weird West', 9, 2),
      unknownRow('Dark Academia', 1, 0),
      unknownRow('رواية تاريخية', 0, 4),
    ],
    cursor: null,
  },
})

const genreId = (name: string) => hex(`g-${name}`)
const token = (name: string) => hex(`n-${name}`)

function genresHttp(list = startingList()) {
  const http = createHttp()
  let current = structuredClone(list)
  const apply = (change: GenreChange) => {
    const next = structuredClone(current) as GenreListView & {
      names: GenreName[]
      genres: GenreRow[]
      unknown: { names: GenreUnknownName[]; total: number }
    }
    const tokenOf = change.name_token ?? (change.name ? token(change.name) : '')
    const unknown = next.unknown.names.find((name) => name.token === tokenOf)
    const textOf = change.name ?? unknown?.name ?? next.names.find((n) => n.token === tokenOf)?.name
    let row = next.names.find((name) => name.token === tokenOf)
    const ensure = () => {
      if (!row) {
        row = {
          token: tokenOf,
          name: textOf ?? '',
          meaning: { kind: 'unknown' },
          starter: null,
          mine: false,
          works: unknown ? unknown.held + unknown.offered : 0,
        }
        next.names.push(row)
      }
      next.unknown.names = next.unknown.names.filter((name) => name.token !== tokenOf)
      next.unknown.total = next.unknown.names.length
      return row
    }
    if (change.change === 'map_name')
      Object.assign(ensure(), { meaning: { kind: 'genres', genres: change.genres }, mine: true })
    else if (change.change === 'leave_out')
      Object.assign(ensure(), { meaning: { kind: 'left_out', reason: 'yours' }, mine: true })
    else if (change.change === 'make_unknown')
      Object.assign(ensure(), { meaning: { kind: 'unknown' }, mine: true })
    else if (change.change === 'undo_name' && row) {
      if (row.starter) Object.assign(row, { meaning: row.starter, mine: false })
      else {
        next.names = next.names.filter((name) => name.token !== tokenOf)
        next.unknown.names.unshift(unknownRow(row.name, row.works, 0))
        next.unknown.total = next.unknown.names.length
      }
    } else if (change.change === 'add_genre') {
      // As the server answers: the new genre, and no name row for its own name.
      const name = textOf ?? ''
      next.genres.push(genreRow(name, row?.works ?? unknown?.held ?? 0, 'added'))
      next.names = next.names.filter((item) => item.token !== tokenOf)
      next.unknown.names = next.unknown.names.filter((item) => item.token !== tokenOf)
      next.unknown.total = next.unknown.names.length
    } else if (change.change === 'rename_genre') {
      const genre = next.genres.find((item) => item.id === change.genre_id)
      if (genre) Object.assign(genre, { name: change.name, state: 'renamed' })
    } else if (change.change === 'remove_genre') {
      const genre = next.genres.find((item) => item.id === change.genre_id)
      if (genre) Object.assign(genre, { state: 'removed' })
    } else if (change.change === 'undo_genre') {
      const genre = next.genres.find((item) => item.id === change.genre_id)
      if (genre) Object.assign(genre, { name: genre.starter_name, state: 'starter' })
    }
    current = { ...next, revision: next.revision + 1 }
  }
  const search = (q: string): GenreSearchView => {
    const needle = q.toLowerCase()
    const names = [
      ...current.names,
      ...current.unknown.names.map((name) => ({
        ...name,
        meaning: { kind: 'unknown' as const },
        starter: null,
        mine: false,
        works: name.held + name.offered,
      })),
    ].filter((name) => name.name.toLowerCase().includes(needle))
    return {
      schema_version: 'review-genre-search-v1',
      library: 'books',
      revision: current.revision,
      genres: current.genres
        .filter((genre) => genre.name.toLowerCase().includes(needle))
        .map((genre) => genre.id),
      names: names.map(({ token, name, meaning, mine, works }) => ({
        token,
        name,
        meaning,
        mine,
        works,
      })),
      names_total: names.length,
      exact_genre_id:
        current.genres.find(
          (genre) => genre.state !== 'removed' && genre.name.toLowerCase() === needle,
        )?.id ?? null,
      exact_token: names.find((name) => name.name.toLowerCase() === needle)?.token ?? null,
    }
  }
  return {
    ...http,
    getPreparation: vi.fn<ReviewHttp['getPreparation']>(async () => ({
      ...idlePreparation,
      libraries: [
        {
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
        },
      ],
    })),
    getGenreList: vi.fn<ReviewHttp['getGenreList']>(async () => structuredClone(current)),
    getGenreUnknown: vi.fn<ReviewHttp['getGenreUnknown']>(async () => ({
      schema_version: 'review-genre-unknown-v1' as const,
      library: 'books',
      revision: current.revision,
      total: current.unknown.total,
      names: [],
      cursor: null,
    })),
    searchGenres: vi.fn<ReviewHttp['searchGenres']>(async (at) => search(at.q)),
    getGenreWorks: vi.fn<ReviewHttp['getGenreWorks']>(async (at) => {
      const held = current.unknown.names.find((name) => name.token === at.name)?.held
      const total = held ?? (at.name === token('Weird West') ? 9 : 2)
      const offset = ((at.page ?? 1) - 1) * 4
      return {
        schema_version: 'review-genre-works-v2' as const,
        library: 'books',
        total,
        works: [
          {
            connection: 'primary',
            item_id: 'item-1',
            title: 'The Lantern Keeper',
            authors: ['Ada Marsh'],
            review_case_id: `review_case_${'a'.repeat(64)}`,
            work_id: `library_work_${'b'.repeat(64)}`,
          },
          {
            connection: 'primary',
            item_id: 'item-2',
            title: 'Harbour Lights',
            authors: ['Ben Rowe'],
            review_case_id: null,
            work_id: `library_work_${'c'.repeat(64)}`,
          },
          ...Array.from({ length: Math.max(0, total - 2) }, (_, i) => ({
            connection: 'primary',
            item_id: `item-${String(i + 3)}`,
            title: `Work ${String(i + 3)}`,
            authors: [],
            review_case_id: null,
            work_id: `library_work_${hex(String(i + 3))}`,
          })),
        ].slice(offset, Math.min(total, offset + 4)),
        apply: null,
      }
    }),
    changeGenreList: vi.fn<ReviewHttp['changeGenreList']>(async (change) => {
      apply(change)
      return {
        schema_version: 'genre-list-change-v1' as const,
        library: 'books',
        revision: current.revision,
        replayed: false,
        restarted: 2,
      }
    }),
  }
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
const entry = '/library?lens=all&view=genres'
const open = (value: string) => `${entry}&open=${value}`
const list = (name: string) => screen.findByRole('list', { name })
const detail = (name: string | RegExp) => screen.findByRole('region', { name })
const pick = async (user: ReturnType<typeof userEvent.setup>, label: string, option: string) => {
  await user.click(await screen.findByRole('combobox', { name: label }))
  await user.click(await screen.findByRole('option', { name: option }))
}

describe('Library → Genres route (#1347)', () => {
  it('keeps the library and one open row by token, id or reason, and nothing else', () => {
    const name = token('Weird West')
    expect(
      normalizeLibrarySearch({
        lens: 'all',
        view: 'genres',
        library: 'books',
        open: `name:${name}`,
        q: 'Weird West',
        group: name,
        cursor: 'c',
      }),
    ).toEqual({ lens: 'all', view: 'genres', library: 'books', open: `name:${name}` })
    for (const value of [`genre:${genreId('Horror')}`, 'left:too_broad', 'new'])
      expect(normalizeLibrarySearch({ lens: 'all', view: 'genres', open: value })).toEqual({
        lens: 'all',
        view: 'genres',
        open: value,
      })
    for (const value of ['name:Weird West', `genre:${'A'.repeat(64)}`, 'left:mine', 'news'])
      expect(normalizeLibrarySearch({ lens: 'all', view: 'genres', open: value })).toEqual({
        lens: 'all',
        view: 'genres',
      })
    expect(
      normalizeLibrarySearch({ lens: 'all', view: 'genres', library: 'x'.repeat(129) }),
    ).toEqual({ lens: 'all', view: 'genres' })
  })

  it('reads with closed parameters and sends a change with its key, decoded by the generated decoders', async () => {
    const view = startingList()
    const answers: Record<string, unknown> = {
      '/api/v1/library/genres': view,
      '/api/v1/library/genres/unknown': {
        schema_version: 'review-genre-unknown-v1',
        library: 'books',
        revision: 4,
        total: 3,
        names: view.unknown.names,
        cursor: null,
      },
      '/api/v1/library/genres/search': {
        schema_version: 'review-genre-search-v1',
        library: 'books',
        revision: 4,
        genres: [genreId('Horror')],
        names: [],
        names_total: 0,
        exact_genre_id: genreId('Horror'),
        exact_token: null,
      },
      '/api/v1/library/genres/works': {
        schema_version: 'review-genre-works-v2',
        library: 'books',
        total: 0,
        works: [],
        apply: null,
      },
      '/api/v1/library/genres/changes': {
        schema_version: 'genre-list-change-v1',
        library: 'books',
        revision: 5,
        replayed: false,
        restarted: 2,
      },
    }
    const fetch = vi.fn<typeof globalThis.fetch>(async (path) =>
      Response.json(answers[(path as string).split('?')[0] ?? '']),
    )
    const client = new ReviewApiClient({
      csrf: { current: () => 'token', renew: async () => 'token' },
      buildIdentity: 'a'.repeat(64),
      fetch,
    })
    const signal = new AbortController().signal
    expect(await client.getGenreList(undefined, signal, 'background')).toEqual(view)
    await client.getGenreList('books', signal)
    await client.getGenreUnknown({ library: 'books', cursor: 'next' }, signal)
    expect((await client.searchGenres({ library: 'books', q: 'hor ror' }, signal)).genres).toEqual([
      genreId('Horror'),
    ])
    await client.getGenreWorks({ library: 'books', name: token('Ghosts') }, signal)
    await client.getGenreWorks({ library: 'books', name: token('Ghosts'), page: 2 }, signal)
    const change = {
      library: 'books',
      revision: 4,
      change: 'map_name' as const,
      name_token: token('Weird West'),
      genres: [genreId('Western')],
      replace: false,
    }
    expect((await client.changeGenreList(change, 'key-0001-0001-0001', signal)).revision).toBe(5)
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([
      '/api/v1/library/genres',
      '/api/v1/library/genres?library=books',
      '/api/v1/library/genres/unknown?library=books&cursor=next',
      '/api/v1/library/genres/search?library=books&q=hor+ror',
      `/api/v1/library/genres/works?library=books&name=${token('Ghosts')}`,
      `/api/v1/library/genres/works?library=books&name=${token('Ghosts')}&page=2`,
      '/api/v1/library/genres/changes',
    ])
    expect(new Headers(fetch.mock.calls[0]?.[1]?.headers).get('X-ML-Work-Class')).toBe('background')
    const posted = fetch.mock.calls[6]?.[1]
    expect(posted?.method).toBe('POST')
    expect(JSON.parse(posted?.body as string)).toEqual(change)
    const headers = new Headers(posted?.headers)
    expect(headers.get('idempotency-key')).toBe('key-0001-0001-0001')
    expect(headers.get('x-csrf-token')).toBe('token')
  })

  it('lists unknown names first, then the genres and the left-out reasons, with no picker for one library', async () => {
    const http = genresHttp()
    renderRoute(entry, http)
    const unknown = await list('Unknown names')
    expect(
      within(unknown)
        .getAllByRole('button')
        .map((row) => row.textContent),
    ).toEqual(['Weird West11 works', 'Dark Academia1 work', 'رواية تاريخية4 works'])
    expect(screen.getByText('3 unknown names')).toBeVisible()
    expect(
      within(await list('Genres'))
        .getAllByRole('button')
        .map((row) => row.textContent),
    ).toEqual([
      'Fantasy352 works',
      'Horror53 works',
      'Humor Your change42 works',
      'Western15 works',
    ])
    expect(
      within(await list('Left out'))
        .getAllByRole('button')
        .map((row) => row.textContent),
    ).toEqual(['Left out by you1 name', 'Format1 name', 'Too broad1 name'])
    expect(screen.queryByRole('combobox', { name: 'Library' })).toBeNull()
    expect(screen.getByText('Choose a name or a genre.')).toBeVisible()
    expect(document.body.textContent).not.toMatch(/Apply|after applying|books?\b/u)
    expect(http.getGenreList).toHaveBeenCalledWith(undefined, expect.any(AbortSignal), 'foreground')
  })

  it('offers the library choice with two libraries and names the chosen one in the address', async () => {
    const user = userEvent.setup()
    const http = genresHttp({
      ...startingList(),
      libraries: [
        { library: 'books', label: 'Books' },
        { library: 'audiobooks', label: 'Audiobooks' },
      ],
    })
    let answer: (view: GenreListView) => void = () => undefined
    const { router } = renderRoute(entry, http)
    const picker = await screen.findByRole('combobox', { name: 'Library' })
    http.getGenreList.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve
        }),
    )
    await pick(user, 'Library', 'Audiobooks')
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'all',
        view: 'genres',
        library: 'audiobooks',
      }),
    )
    // While the other library reads, the picker stays, with focus on it.
    expect(screen.queryByText('Loading genres…')).toBeNull()
    expect(picker).toBeInTheDocument()
    await waitFor(() => expect(picker).toHaveFocus())
    expect(picker).toHaveTextContent('Audiobooks')
    act(() =>
      answer({
        ...startingList(),
        library: 'audiobooks',
        libraries: [
          { library: 'books', label: 'Books' },
          { library: 'audiobooks', label: 'Audiobooks' },
        ],
      }),
    )
    await waitFor(() => expect(picker).toHaveFocus())
    await waitFor(() =>
      expect(http.getGenreList).toHaveBeenCalledWith(
        'audiobooks',
        expect.any(AbortSignal),
        'foreground',
      ),
    )
  })

  it('maps an unknown name to two genres, then shows the answer, the works that still hold it and the way on', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    const { router } = renderRoute(entry, http)
    await user.click(
      within(await list('Unknown names')).getByRole('button', { name: /^Weird West/u }),
    )
    const heading = await screen.findByRole('heading', { level: 2, name: 'Weird West' })
    await waitFor(() => expect(heading).toHaveFocus())
    expect(router.state.location.search).toEqual({
      lens: 'all',
      view: 'genres',
      open: `name:${token('Weird West')}`,
    })
    expect(
      within(await list('Unknown names')).getByRole('button', { name: /^Weird West/u }),
    ).toHaveAttribute('aria-current', 'true')
    expect(screen.getByText('On 9 works. Sources offer it for 2 more.')).toBeVisible()
    const map = screen.getByRole('button', { name: 'Map to a genre' })
    expect(map).toHaveAttribute('aria-disabled', 'true')
    await user.click(map)
    expect(http.changeGenreList).not.toHaveBeenCalled()
    expect(screen.getByRole('combobox', { name: 'Second genre' })).toBeDisabled()
    await pick(user, 'Genre', 'Western')
    await pick(user, 'Second genre', 'Fantasy')
    await user.click(screen.getByRole('button', { name: 'Map to Western and Fantasy' }))
    expect(http.changeGenreList).toHaveBeenCalledWith(
      {
        library: 'books',
        revision: 4,
        change: 'map_name',
        name_token: token('Weird West'),
        genres: [genreId('Western'), genreId('Fantasy')],
        replace: false,
      },
      expect.any(String),
    )
    const state = await screen.findByText('Means Western and Fantasy')
    await waitFor(() => expect(state.closest('p')).toHaveFocus())
    expect(within(state.closest('p') as HTMLElement).getByText('Your change')).toBeVisible()
    expect(await screen.findByText('No work has changed. 9 still hold Weird West.')).toBeVisible()
    expect(screen.getByText('Works that hold Weird West')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Show 4 more works' })).toBeVisible()
    expect(screen.getByRole('link', { name: 'Harbour Lights' })).toHaveAttribute(
      'href',
      `/library?lens=all&q=Harbour+Lights&work=library_work_${'c'.repeat(64)}`,
    )
    expect(document.body.textContent).not.toMatch(/Apply|reaches 200/u)
    await user.click(screen.getByRole('button', { name: 'Next unknown name' }))
    const nextHeading = await screen.findByRole('heading', { level: 2, name: 'Dark Academia' })
    await waitFor(() => expect(nextHeading).toHaveFocus())
    expect(screen.getByText('On 1 work.')).toBeVisible()
  })

  it('retries a failed work list even before the name has an answer', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    http.getGenreWorks.mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    renderRoute(open(`name:${token('Weird West')}`), http)
    const failure = await screen.findByRole('alert')
    await user.click(within(failure).getByRole('button', { name: 'Try again' }))
    expect(await screen.findByRole('link', { name: 'Work 4' })).toBeVisible()
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Weird West' })).toHaveFocus())
    expect(http.changeGenreList).not.toHaveBeenCalled()
  })

  it('expands a name by page, keeps earlier links on failure and returns to the first four', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    renderRoute(open(`name:${token('Weird West')}`), http)
    const expand = await screen.findByRole('button', { name: 'Show 4 more works' })
    expect(expand).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByRole('link', { name: 'Work 5' })).toBeNull()
    http.getGenreWorks.mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    await user.click(expand)
    expect(await screen.findByText('Could not load more works.')).toBeVisible()
    expect(screen.getByRole('link', { name: 'Work 4' })).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByRole('link', { name: 'Work 5' })).toHaveFocus()
    expect(screen.getByRole('link', { name: 'Work 8' })).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Show 1 more work' }))
    expect(await screen.findByRole('link', { name: 'Work 9' })).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Show fewer works' }))
    expect(screen.queryByRole('link', { name: 'Work 5' })).toBeNull()
    expect(screen.getByRole('link', { name: 'Work 4' })).toBeVisible()
    expect(http.changeGenreList).not.toHaveBeenCalled()
  })

  it('keeps the open list and focus while a write takes works off the name', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    const { queryClient } = renderRoute(open(`name:${token('Weird West')}`), http)
    await user.click(await screen.findByRole('button', { name: 'Show 4 more works' }))
    await waitFor(() => expect(screen.getByRole('link', { name: 'Work 5' })).toHaveFocus())
    // Work 9 no longer holds the name, and the two lists answer apart.
    const read = http.getGenreWorks.getMockImplementation()
    if (!read) throw new Error('the fixture answers')
    let release: () => void = () => undefined
    const held = new Promise<void>((resolve) => (release = resolve))
    http.getGenreWorks.mockImplementation(async (at) => {
      if (at.page) await held
      const page = await read(at)
      return { ...page, total: 8, works: page.works.slice(0, 4) }
    })
    const keys = invalidationKeys({ sequence: 1, subject: null, topic: 'activity' })
    const reread = Promise.all(keys.map((queryKey) => queryClient.invalidateQueries({ queryKey })))
    await waitFor(() => expect(http.getGenreWorks).toHaveBeenCalledTimes(4))
    expect(screen.getByRole('link', { name: 'Work 5' })).toHaveFocus()
    expect(screen.queryByText('The works holding this name have changed.')).toBeNull()
    release()
    await act(() => reread)
    expect(await screen.findByRole('button', { name: 'Show fewer works' })).toBeVisible()
    expect(screen.getByRole('link', { name: 'Work 5' })).toHaveFocus()
    expect(screen.getByRole('link', { name: 'Work 8' })).toBeVisible()
    expect(screen.queryByText('The works holding this name have changed.')).toBeNull()
  })

  it('keeps the open links when the works behind them cannot be read again', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    const { queryClient } = renderRoute(open(`name:${token('Weird West')}`), http)
    await user.click(await screen.findByRole('button', { name: 'Show 4 more works' }))
    expect(await screen.findByRole('link', { name: 'Work 8' })).toBeVisible()
    const read = http.getGenreWorks.getMockImplementation()
    if (!read) throw new Error('the fixture answers')
    let refused = true
    http.getGenreWorks.mockImplementation(async (at) => {
      if (at.page && refused) throw new ApiError(503, 'unavailable')
      const page = await read(at)
      return { ...page, total: 8, works: page.works.slice(0, 4) }
    })
    const keys = invalidationKeys({ sequence: 1, subject: null, topic: 'activity' })
    await act(() =>
      Promise.all(keys.map((queryKey) => queryClient.invalidateQueries({ queryKey }))),
    )
    expect(await screen.findByText('Could not load more works.')).toBeVisible()
    expect(screen.getByRole('link', { name: 'Work 8' })).toBeVisible()
    expect(screen.queryByText('The works holding this name have changed.')).toBeNull()
    refused = false
    await user.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(screen.queryByText('Could not load more works.')).toBeNull())
    expect(screen.getByRole('link', { name: 'Work 8' })).toBeVisible()
    expect(screen.queryByText('The works holding this name have changed.')).toBeNull()
  })

  it('offers to read the works again when a page no longer follows the first', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    renderRoute(open(`name:${token('Weird West')}`), http)
    const expand = await screen.findByRole('button', { name: 'Show 4 more works' })
    const read = http.getGenreWorks.getMockImplementation()
    if (!read) throw new Error('the fixture answers')
    http.getGenreWorks.mockImplementationOnce(async (at) => ({ ...(await read(at)), total: 8 }))
    await user.click(expand)
    expect(await screen.findByText('The works holding this name have changed.')).toBeVisible()
    expect(screen.queryByRole('link', { name: 'Work 5' })).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Reload works' }))
    expect(await screen.findByRole('link', { name: 'Work 5' })).toBeVisible()
    expect(screen.queryByText('The works holding this name have changed.')).toBeNull()
  })

  it('changes and undoes an answer, focusing the first picker', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    renderRoute(open(`name:${token('Gothic')}`), http)
    expect(await screen.findByText('Means Horror')).toBeVisible()
    // A name the starter list does not hold has no starter line.
    expect(screen.queryByText(/Starter list/u)).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Change' }))
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Genre' })).toHaveFocus())
    cleanup()
    const again = genresHttp()
    renderRoute(open(`name:${token('Gothic')}`), again)
    await user.click(await screen.findByRole('button', { name: 'Undo' }))
    expect(again.changeGenreList).toHaveBeenCalledWith(
      expect.objectContaining({ change: 'undo_name', name_token: token('Gothic') }),
      expect.any(String),
    )
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Genre' })).toHaveFocus())
  })

  it('answers a starter name with replace, and leaves a name out or adds it as a genre', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    renderRoute(open(`name:${token('Ghosts')}`), http)
    expect(await screen.findByText('Means Horror')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Leave out' }))
    expect(http.changeGenreList).toHaveBeenLastCalledWith(
      expect.objectContaining({ change: 'leave_out', name_token: token('Ghosts') }),
      expect.any(String),
    )
    const state = await within(await detail('Ghosts')).findByText('Left out')
    await waitFor(() => expect(state.closest('p')).toHaveFocus())
    expect(screen.getByText('Starter list: means Horror')).toBeVisible()
    cleanup()
    const left = genresHttp()
    renderRoute(open(`name:${token('Audiobook')}`), left)
    expect(await screen.findByText('Left out: format')).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Leave out' })).toBeNull()
    await pick(user, 'Genre', 'Fantasy')
    await user.click(screen.getByRole('button', { name: 'Map to Fantasy' }))
    expect(left.changeGenreList).toHaveBeenLastCalledWith(
      expect.objectContaining({ change: 'map_name', replace: true }),
      expect.any(String),
    )
    cleanup()
    const added = genresHttp()
    const { router } = renderRoute(open(`name:${token('Dark Academia')}`), added)
    await user.click(await screen.findByRole('button', { name: 'Add as a genre' }))
    expect(added.changeGenreList).toHaveBeenLastCalledWith(
      expect.objectContaining({ change: 'add_genre', name_token: token('Dark Academia') }),
      expect.any(String),
    )
    // The name has no row of its own now: the new genre opens, its heading
    // focused, with Remove to take it back.
    const genre = await screen.findByRole('heading', { level: 2, name: /^Dark Academia/u })
    expect(genre).toHaveTextContent(/^Dark Academia\s*Added by you$/u)
    await waitFor(() => expect(genre).toHaveFocus())
    expect(router.state.location.search).toEqual({
      lens: 'all',
      view: 'genres',
      open: `genre:${genreId('Dark Academia')}`,
    })
    expect(screen.getByRole('button', { name: 'Remove' })).toBeVisible()
    expect(screen.queryByText('Choose a name or a genre.')).toBeNull()
  })

  it('opens a genre with its names, renames it with Enter and cancels with Escape', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    renderRoute(open(`genre:${genreId('Horror')}`), http)
    expect(await screen.findByRole('heading', { level: 2, name: 'Horror' })).toBeVisible()
    // Entering the view, as every Library view does, focuses Library's heading.
    await focusSettled()
    await waitFor(() =>
      expect(screen.getByRole('heading', { level: 1, name: 'Library' })).toHaveFocus(),
    )
    expect(within(await detail('Horror')).getByText('53 works')).toBeVisible()
    const names = screen.getByRole('list', { name: 'Names that mean Horror' })
    expect(document.getElementById(names.getAttribute('aria-labelledby') ?? '')).toHaveTextContent(
      'Names that mean Horror',
    )
    expect(
      within(names)
        .getAllByRole('listitem')
        .map((row) => row.textContent),
    ).toEqual([
      'Horror Tales3 worksRemove',
      'Ghosts4 worksRemove',
      'Weird Tales2 works · Also means FantasyRemove',
      'Gothic7 worksYour changeUndo',
    ])
    const rename = screen.getByRole('button', { name: 'Rename' })
    await user.click(rename)
    const field = screen.getByRole('textbox', { name: 'Genre name' })
    expect(field).toHaveFocus()
    expect(field).toHaveAttribute('dir', 'auto')
    expect(field).not.toHaveAttribute('maxlength')
    expect([
      (field as HTMLInputElement).selectionStart,
      (field as HTMLInputElement).selectionEnd,
    ]).toEqual([0, 6])
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.getByRole('button', { name: 'Rename' })).toHaveFocus())
    expect(http.changeGenreList).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Rename' }))
    await user.keyboard('Horror and Ghosts{Enter}')
    expect(http.changeGenreList).toHaveBeenCalledWith(
      expect.objectContaining({
        change: 'rename_genre',
        genre_id: genreId('Horror'),
        name: 'Horror and Ghosts',
      }),
      expect.any(String),
    )
    const renamed = await screen.findByRole('heading', { level: 2, name: /Horror and Ghosts/u })
    await waitFor(() => expect(renamed).toHaveFocus())
    expect(within(renamed).getByText('Your change')).toBeVisible()
    expect(screen.getByText('53 works · Starter list: Horror')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Undo' })).toBeVisible()
  })

  it('says a typed genre name is already a genre and does not send it', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    renderRoute(open(`genre:${genreId('Horror')}`), http)
    await user.click(await screen.findByRole('button', { name: 'Rename' }))
    await user.keyboard('{Control>}a{/Control}western')
    expect(await screen.findByText('western is already a genre.')).toBeVisible()
    await user.keyboard('{Enter}')
    expect(http.changeGenreList).not.toHaveBeenCalled()
  })

  it('asks before removing a genre, with Escape as Cancel, and counts the names left with no genre', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    renderRoute(open(`genre:${genreId('Horror')}`), http)
    await user.click(await screen.findByRole('button', { name: 'Remove' }))
    const confirm = screen.getByRole('group', { name: 'Remove genre' })
    expect(confirm).toHaveFocus()
    expect(confirm).toHaveTextContent(
      'Remove Horror? Its 3 names become unknown. Works keep the genres they hold.',
    )
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.getByRole('button', { name: 'Remove' })).toHaveFocus())
    await user.click(screen.getByRole('button', { name: 'Remove' }))
    await user.click(screen.getByRole('button', { name: 'Remove genre' }))
    expect(http.changeGenreList).toHaveBeenCalledWith(
      expect.objectContaining({ change: 'remove_genre', genre_id: genreId('Horror') }),
      expect.any(String),
    )
    const heading = await screen.findByRole('heading', { level: 2, name: /Removed by you/u })
    await waitFor(() => expect(heading).toHaveFocus())
    expect(screen.queryByRole('button', { name: 'Rename' })).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Undo' }))
    expect(http.changeGenreList).toHaveBeenLastCalledWith(
      expect.objectContaining({ change: 'undo_genre' }),
      expect.any(String),
    )
  })

  it('removes a starter name, undoes one of the owner’s, and adds a typed name or moves it', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    renderRoute(open(`genre:${genreId('Horror')}`), http)
    await user.click(await screen.findByRole('button', { name: 'Remove Ghosts' }))
    expect(http.changeGenreList).toHaveBeenLastCalledWith(
      expect.objectContaining({ change: 'make_unknown', name_token: token('Ghosts') }),
      expect.any(String),
    )
    await user.click(await screen.findByRole('button', { name: 'Undo Gothic' }))
    expect(http.changeGenreList).toHaveBeenLastCalledWith(
      expect.objectContaining({ change: 'undo_name', name_token: token('Gothic') }),
      expect.any(String),
    )
    const add = screen.getByRole('textbox', { name: 'Add a name' })
    await user.type(add, 'Fiction')
    expect(await screen.findByText('Fiction: left out: too broad now.')).toBeVisible()
    await user.keyboard('{Enter}')
    expect(http.changeGenreList).toHaveBeenCalledTimes(2)
    await user.click(screen.getByRole('button', { name: 'Move it to Horror' }))
    expect(http.changeGenreList).toHaveBeenLastCalledWith(
      expect.objectContaining({
        change: 'map_name',
        name: 'Fiction',
        genres: [genreId('Horror')],
        replace: true,
      }),
      expect.any(String),
    )
    await waitFor(() => expect(add).toHaveValue(''))
    await user.type(add, 'Folk Horror{Enter}')
    await waitFor(() =>
      expect(http.changeGenreList).toHaveBeenLastCalledWith(
        expect.objectContaining({ change: 'map_name', name: 'Folk Horror', replace: false }),
        expect.any(String),
      ),
    )
  })

  it('adds a genre, says first what a known name means now, and opens the new genre', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    const { router } = renderRoute(entry, http)
    await user.click(await screen.findByRole('button', { name: 'Add a genre' }))
    const heading = await screen.findByRole('heading', { level: 2, name: 'Add a genre' })
    await waitFor(() => expect(heading).toHaveFocus())
    const field = screen.getByRole('textbox', { name: 'Genre name' })
    await user.type(field, 'fantasy')
    expect(await screen.findByText('fantasy is already a genre.')).toBeVisible()
    await user.keyboard('{Enter}')
    expect(http.changeGenreList).not.toHaveBeenCalled()
    await user.clear(field)
    await user.type(field, 'Ghosts')
    expect(await screen.findByText('Ghosts: means Horror now.')).toBeVisible()
    await user.keyboard('{Enter}')
    expect(http.changeGenreList).toHaveBeenCalledWith(
      expect.objectContaining({ change: 'add_genre', name: 'Ghosts' }),
      expect.any(String),
    )
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'all',
        view: 'genres',
        open: `genre:${genreId('Ghosts')}`,
      }),
    )
    expect(await screen.findByRole('heading', { level: 2, name: /Ghosts/u })).toHaveTextContent(
      /^Ghosts\s*Added by you$/u,
    )
  })

  it('searches genres and names, says when nothing matches, and Clear search returns to the field', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    renderRoute(entry, http)
    const field = await screen.findByRole('searchbox', { name: 'Search genres and names' })
    await user.type(field, 'hor')
    const names = await list('Names')
    expect(
      within(names)
        .getAllByRole('button')
        .map((row) => row.textContent),
    ).toEqual(['Horror Tales' + 'Means Horror'])
    expect(within(await list('Genres')).getAllByRole('button')).toHaveLength(1)
    expect(screen.queryByRole('list', { name: 'Unknown names' })).toBeNull()
    await user.clear(field)
    await user.type(field, 'zeppelin')
    expect(await screen.findByText('No genre or name matches “zeppelin”.')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Clear search' }))
    expect(field).toHaveFocus()
    expect(await list('Unknown names')).toBeVisible()
  })

  it('opens a left-out reason, whose names open to be mapped', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    renderRoute(entry, http)
    await user.click(within(await list('Left out')).getByRole('button', { name: /^Format/u }))
    const heading = await screen.findByRole('heading', { level: 2, name: 'Left out: format' })
    await waitFor(() => expect(heading).toHaveFocus())
    await user.click(screen.getByRole('button', { name: 'Audiobook' }))
    expect(await screen.findByRole('heading', { level: 2, name: 'Audiobook' })).toBeVisible()
    expect(screen.getByText('Left out: format')).toBeVisible()
  })

  it('says another window changed the list, saves nothing, and reloads it', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    http.changeGenreList.mockRejectedValueOnce(new ApiError(409, 'genre_list_changed'))
    renderRoute(open(`name:${token('Dark Academia')}`), http)
    const leave = await screen.findByRole('button', { name: 'Leave out' })
    await user.click(leave)
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(
      'The genre list changed in another window. Nothing was saved.Reload genres',
    )
    expect(leave).toHaveFocus()
    const reads = http.getGenreList.mock.calls.length
    await user.click(within(alert).getByRole('button', { name: 'Reload genres' }))
    await waitFor(() => expect(http.getGenreList.mock.calls.length).toBe(reads + 1))
    expect(screen.queryByRole('alert')).toBeNull()
    // Focus returns to the control that was refused.
    await waitFor(() => expect(leave).toHaveFocus())
    cleanup()
    // A typed name is kept, and its field has focus again.
    const typed = genresHttp()
    typed.changeGenreList.mockRejectedValueOnce(new ApiError(409, 'genre_list_changed'))
    renderRoute(open(`genre:${genreId('Horror')}`), typed)
    await user.click(await screen.findByRole('button', { name: 'Rename' }))
    await user.keyboard('Dread{Enter}')
    await user.click(
      within(await screen.findByRole('alert')).getByRole('button', { name: 'Reload genres' }),
    )
    const field = screen.getByRole('textbox', { name: 'Genre name' })
    await waitFor(() => expect(field).toHaveFocus())
    expect(field).toHaveValue('Dread')
  })

  it('reloads to the detail’s heading when the refused control is gone', async () => {
    const user = userEvent.setup()
    // Another window leaves the name out first: Leave out is gone after the reload.
    const http = genresHttp()
    const send = http.changeGenreList.getMockImplementation()
    const elsewhere = (change: GenreChange) => async () => {
      await send?.(change, 'elsewhere')
      throw new ApiError(409, 'genre_list_changed')
    }
    http.changeGenreList.mockImplementationOnce(
      elsewhere({
        library: 'books',
        revision: 0,
        replace: false,
        change: 'leave_out',
        name_token: token('Dark Academia'),
      }),
    )
    renderRoute(open(`name:${token('Dark Academia')}`), http)
    await user.click(await screen.findByRole('button', { name: 'Leave out' }))
    await user.click(
      within(await screen.findByRole('alert')).getByRole('button', { name: 'Reload genres' }),
    )
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Leave out' })).toBeNull())
    await waitFor(() =>
      expect(screen.getByRole('heading', { level: 2, name: 'Dark Academia' })).toHaveFocus(),
    )
    cleanup()
    // Another window takes the name off the genre: its row is gone after the reload.
    const genre = genresHttp()
    const sendGenre = genre.changeGenreList.getMockImplementation()
    genre.changeGenreList.mockImplementationOnce(async () => {
      await sendGenre?.(
        {
          library: 'books',
          revision: 0,
          replace: false,
          change: 'make_unknown',
          name_token: token('Ghosts'),
        },
        'elsewhere',
      )
      throw new ApiError(409, 'genre_list_changed')
    })
    renderRoute(open(`genre:${genreId('Horror')}`), genre)
    await user.click(await screen.findByRole('button', { name: 'Remove Ghosts' }))
    await user.click(
      within(await screen.findByRole('alert')).getByRole('button', { name: 'Reload genres' }),
    )
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Remove Ghosts' })).toBeNull())
    await waitFor(() =>
      expect(screen.getByRole('heading', { level: 2, name: /^Horror/u })).toHaveFocus(),
    )
  })

  it('keeps focus on the library picker when a switch closes what was open', async () => {
    const user = userEvent.setup()
    const libraries = [
      { library: 'books', label: 'Books' },
      { library: 'audiobooks', label: 'Audiobooks' },
    ]
    const http = genresHttp({ ...startingList(), libraries })
    const { router } = renderRoute(`${open(`genre:${genreId('Horror')}`)}&library=books`, http)
    expect(await screen.findByRole('heading', { level: 2, name: /^Horror/u })).toBeVisible()
    http.getGenreList.mockImplementation(async () => ({
      ...startingList(),
      library: 'audiobooks',
      libraries,
    }))
    await pick(user, 'Library', 'Audiobooks')
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'all',
        view: 'genres',
        library: 'audiobooks',
      }),
    )
    const picker = screen.getByRole('combobox', { name: 'Library' })
    await waitFor(() => expect(picker).toHaveTextContent('Audiobooks'))
    // Two timer turns, as any later focus move would wait.
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)))
    expect(picker).toHaveFocus()
    cleanup()
    // An open name too.
    const named = genresHttp({ ...startingList(), libraries })
    renderRoute(`${open(`name:${token('Dark Academia')}`)}&library=books`, named)
    expect(await screen.findByRole('heading', { level: 2, name: 'Dark Academia' })).toBeVisible()
    await pick(user, 'Library', 'Audiobooks')
    const again = screen.getByRole('combobox', { name: 'Library' })
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)))
    expect(again).toHaveFocus()
  })

  it('clears a refusal left beside one control once a change starts from another', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    http.changeGenreList
      .mockRejectedValueOnce(new ApiError(422, 'name_unsafe'))
      .mockRejectedValueOnce(new ApiError(422, 'name_too_long'))
    renderRoute(open(`genre:${genreId('Horror')}`), http)
    await user.click(await screen.findByRole('button', { name: 'Rename' }))
    await user.keyboard('{Control>}a{/Control}https://example.invalid{Enter}')
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Use a name without a web address, a file path or hidden characters.',
    )
    await user.type(screen.getByRole('textbox', { name: 'Add a name' }), 'Folk Horror Tales{Enter}')
    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent('Use a name of 512 characters or fewer.'),
    )
    expect(screen.getAllByRole('alert')).toHaveLength(1)
  })

  it('says an answer was not saved and tries the same change again under the same key', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    http.changeGenreList.mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    renderRoute(open(`name:${token('Dark Academia')}`), http)
    await user.click(await screen.findByRole('button', { name: 'Leave out' }))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('The answer for Dark Academia was not saved.Try again')
    await user.click(within(alert).getByRole('button', { name: 'Try again' }))
    expect(http.changeGenreList).toHaveBeenCalledTimes(2)
    const [first, second] = http.changeGenreList.mock.calls
    expect(second).toEqual(first)
    expect(await within(await detail('Dark Academia')).findByText('Left out')).toBeVisible()
  })

  it('opens the added genre when Try again adds it, as the first press would', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    http.changeGenreList.mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    renderRoute(open(`name:${token('Dark Academia')}`), http)
    await user.click(await screen.findByRole('button', { name: 'Add as a genre' }))
    await user.click(await screen.findByRole('button', { name: 'Try again' }))
    const genre = await screen.findByRole('heading', { level: 2, name: /^Dark Academia/u })
    await waitFor(() => expect(genre).toHaveTextContent(/^Dark Academia\s*Added by you$/u))
    await waitFor(() => expect(genre).toHaveFocus())
  })

  it('offers no Try again for a name that can never be used, and keeps the text', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    http.changeGenreList.mockRejectedValueOnce(new ApiError(422, 'invalid'))
    renderRoute(open('new'), http)
    const field = await screen.findByRole('textbox', { name: 'Genre name' })
    await user.type(field, '...{Enter}')
    expect(await screen.findByRole('alert')).toHaveTextContent('... was not changed.')
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
    expect(field).toHaveValue('...')
  })

  it('says a search failed, and Try again searches for the same text', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    renderRoute(entry, http)
    const field = await screen.findByRole('searchbox', { name: 'Search genres and names' })
    http.searchGenres.mockRejectedValueOnce(new TypeError('Failed to fetch'))
    await user.type(field, 'hor')
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Genres could not be loaded.Try again')
    await user.click(within(alert).getByRole('button', { name: 'Try again' }))
    expect(await list('Names')).toBeVisible()
    expect(http.searchGenres).toHaveBeenLastCalledWith(
      { library: 'books', q: 'hor' },
      expect.anything(),
      expect.anything(),
    )
    expect(field).toHaveValue('hor')
    await waitFor(() => expect(field).toHaveFocus())
  })

  it('keeps a name opened from a search open once the search no longer lists it', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    const far = unknownRow('Zeppelin Tales', 1, 0)
    http.getGenreUnknown.mockImplementation(async (at) => ({
      schema_version: 'review-genre-unknown-v1',
      library: 'books',
      revision: 4,
      names: 'name' in at && at.name === far.token ? [far] : [],
      total: 1,
      cursor: null,
    }))

    const empty = await http.searchGenres(
      { library: 'books', q: 'zep' },
      new AbortController().signal,
    )
    http.searchGenres.mockImplementation(async (at) =>
      at.q === 'zep'
        ? {
            ...empty,
            names: [
              {
                token: far.token,
                name: far.name,
                meaning: { kind: 'unknown' as const },
                mine: false,
                works: 1,
              },
            ],
            names_total: 1,
          }
        : empty,
    )
    renderRoute(entry, http)
    const field = await screen.findByRole('searchbox', { name: 'Search genres and names' })
    await user.type(field, 'zep')
    await user.click(await screen.findByRole('button', { name: /^Zeppelin Tales/u }))
    expect(await detail('Zeppelin Tales')).toBeVisible()
    // Its heading arrives with its own read, and takes focus then (#2966).
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: 'Zeppelin Tales' })).toHaveFocus(),
    )
    await user.clear(field)
    expect(await list('Unknown names')).toBeVisible()
    expect(await detail('Zeppelin Tales')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Leave out' })).toBeVisible()
  })

  it('opens nothing from the last library while another one’s list is read', async () => {
    const user = userEvent.setup()
    const libraries = [
      { library: 'books', label: 'Books' },
      { library: 'audiobooks', label: 'Audiobooks' },
    ]
    const http = genresHttp({ ...startingList(), libraries })
    const { router } = renderRoute(`${entry}&library=books`, http)
    const row = await screen.findByRole('button', { name: /^Dark Academia/u })
    let answer: (view: GenreListView) => void = () => undefined
    http.getGenreList.mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = resolve
        }),
    )
    await pick(user, 'Library', 'Audiobooks')
    const chosen = { lens: 'all', view: 'genres', library: 'audiobooks' }
    await waitFor(() => expect(router.state.location.search).toEqual(chosen))
    await user.click(row)
    expect(router.state.location.search).toEqual(chosen)
    expect(screen.queryByRole('region', { name: 'Dark Academia' })).toBeNull()
    act(() => answer({ ...startingList(), library: 'audiobooks', libraries }))
    const settled = await screen.findByRole('region', { name: 'Genres' })
    await waitFor(() => expect(settled).not.toHaveAttribute('aria-busy'))
    await user.click(screen.getByRole('button', { name: /^Dark Academia/u }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        ...chosen,
        open: `name:${token('Dark Academia')}`,
      }),
    )
  })

  it('shows the server’s refusal of a typed name beside the field and keeps the text', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    http.changeGenreList
      .mockRejectedValueOnce(new ApiError(422, 'name_unsafe'))
      .mockRejectedValueOnce(new ApiError(422, 'name_too_long'))
      .mockRejectedValueOnce(new ApiError(409, 'owner_rows_full'))
      .mockRejectedValueOnce(new ApiError(409, 'changes_full'))
    renderRoute(open('new'), http)
    const field = await screen.findByRole('textbox', { name: 'Genre name' })
    await user.type(field, 'https://example.invalid{Enter}')
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Use a name without a web address, a file path or hidden characters.',
    )
    expect(field).toHaveValue('https://example.invalid')
    await user.keyboard('{Enter}')
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Use a name of 512 characters or fewer.',
    )
    await user.keyboard('{Enter}')
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'This library holds 2,000 names and genres of your own, the most it can. Remove one to add another.',
    )
    await user.keyboard('{Enter}')
    expect(await screen.findByRole('alert')).toHaveTextContent(
      "This library's genre list has had 20,000 changes, the most it can keep.",
    )
    expect(field).toHaveFocus()
  })

  it('shows unknown names five at first, then up to 100 more, reading the next page when it must', async () => {
    const user = userEvent.setup()
    const many = Array.from({ length: 100 }, (_, i) => unknownRow(`Imprint ${String(i)}`, 1, 0))
    const http = genresHttp({
      ...startingList(),
      unknown: { total: 130, names: many, cursor: 'page-2' },
    })
    http.getGenreUnknown.mockResolvedValueOnce({
      schema_version: 'review-genre-unknown-v1',
      library: 'books',
      revision: 4,
      total: 130,
      names: Array.from({ length: 30 }, (_, i) => unknownRow(`Imprint ${String(100 + i)}`, 1, 0)),
      cursor: null,
    })
    renderRoute(entry, http)
    const unknown = await list('Unknown names')
    expect(within(unknown).getAllByRole('button')).toHaveLength(5)
    // A hundred more than the five shown is more than the first page holds,
    // so the next page is read first.
    await user.click(screen.getByRole('button', { name: 'Show 100 more' }))
    expect(http.getGenreUnknown).toHaveBeenCalledWith({ library: 'books', cursor: 'page-2' })
    await waitFor(() => expect(within(unknown).getAllByRole('button')).toHaveLength(105))
    // Focus goes to the first row shown now, so Tab goes on through the new rows.
    await waitFor(() => expect(within(unknown).getAllByRole('button')[5]).toHaveFocus())
    await user.click(screen.getByRole('button', { name: 'Show 25 more' }))
    expect(within(unknown).getAllByRole('button')).toHaveLength(130)
    await waitFor(() => expect(within(unknown).getAllByRole('button')[105]).toHaveFocus())
    expect(http.getGenreUnknown).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('button', { name: /^Show/u })).toBeNull()
  })

  it('says it is loading, says a failed read with Try again, and points to Settings with no library', async () => {
    const user = userEvent.setup()
    const http = genresHttp()
    let answer: (view: GenreListView) => void = () => undefined
    http.getGenreList.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve
        }),
    )
    renderRoute(entry, http)
    expect(await screen.findByText('Loading genres…')).toHaveAttribute('role', 'status')
    act(() => answer(startingList()))
    expect(await list('Unknown names')).toBeVisible()
    cleanup()
    const failing = genresHttp()
    failing.getGenreList
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
    renderRoute(entry, failing)
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Genres could not be loaded.Try again')
    // A second failure keeps focus on Try again; a read puts it on the list's heading.
    await user.click(within(alert).getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(failing.getGenreList).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Try again' })).toHaveFocus())
    await user.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await list('Unknown names')).toBeVisible()
    await waitFor(() =>
      expect(screen.getByRole('heading', { level: 2, name: 'Genres' })).toHaveFocus(),
    )
    cleanup()
    renderRoute(entry, createHttp())
    const none = await screen.findByText(/No works yet\. Add a library in/u)
    expect(none).toHaveTextContent('No works yet. Add a library in Settings.')
    expect(within(none).getByRole('link', { name: 'Settings' })).toBeVisible()
  })

  it('reads the list again when the library topic invalidates it', async () => {
    const http = genresHttp()
    const { queryClient } = renderRoute(entry, http)
    await list('Unknown names')
    const before = http.getGenreList.mock.calls.length
    const keys = invalidationKeys({ sequence: 1, subject: null, topic: 'library' })
    await act(() =>
      Promise.all(keys.map((queryKey) => queryClient.invalidateQueries({ queryKey }))),
    )
    await waitFor(() => expect(http.getGenreList.mock.calls.length).toBe(before + 1))
  })

  it('on a phone shows the list or one row, and All genres returns focus to the row', async () => {
    phone(true)
    const user = userEvent.setup()
    const http = genresHttp()
    const { router } = renderRoute(entry, http)
    expect(screen.queryByText('Choose a name or a genre.')).toBeNull()
    const row = within(await list('Genres')).getByRole('button', { name: /^Horror/u })
    await user.click(row)
    expect(await screen.findByRole('heading', { level: 2, name: 'Horror' })).toBeVisible()
    await user.click(within(await detail('Horror')).getByRole('button', { name: 'All genres' }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', view: 'genres' }),
    )
    await waitFor(() =>
      expect(
        within(screen.getByRole('list', { name: 'Genres' })).getByRole('button', {
          name: /^Horror/u,
        }),
      ).toHaveFocus(),
    )
  })
})

describe('resuming an unknown name by token (#2966)', () => {
  it.each(['found', 'gone', 'failed'] as const)(
    'resolves a later page name: %s',
    async (outcome) => {
      const http = genresHttp()
      const later = unknownRow('Later shelf', 3, 1)
      http.getGenreUnknown = vi.fn(async () => {
        if (outcome === 'failed') throw new ApiError(503, 'unavailable')
        return {
          schema_version: 'review-genre-unknown-v1' as const,
          library: 'books',
          revision: 4,
          names: outcome === 'found' ? [later] : [],
          total: outcome === 'found' ? 1 : 0,
          cursor: null,
        }
      })
      const { router } = renderRoute(
        `/library?lens=all&view=genres&library=books&open=name:${later.token}`,
        http,
      )
      if (outcome === 'found') await screen.findByRole('heading', { name: 'Later shelf' })
      else if (outcome === 'gone') {
        await screen.findByText('This name is no longer in this library’s unknown names.')
        expect(screen.queryByRole('button', { name: 'Leave out' })).toBeNull()
      } else {
        await screen.findByRole('alert')
        http.getGenreUnknown.mockResolvedValue({
          schema_version: 'review-genre-unknown-v1',
          library: 'books',
          revision: 4,
          names: [later],
          total: 1,
          cursor: null,
        })
        const user = userEvent.setup()
        await user.click(screen.getByRole('button', { name: 'Try again' }))
        await screen.findByRole('heading', { name: 'Later shelf' })
      }
      expect(http.getGenreUnknown).toHaveBeenCalledTimes(outcome === 'failed' ? 2 : 1)
      expect(http.getGenreUnknown).toHaveBeenCalledWith(
        { library: 'books', name: later.token },
        expect.anything(),
        'foreground',
      )
      expect(router.state.location.search).toMatchObject({
        library: 'books',
        open: `name:${later.token}`,
      })
    },
  )
})

it('does not turn a stale search result into an actionable unknown', async () => {
  const http = genresHttp()
  const far = unknownRow('Stale shelf', 1, 0)
  const empty = await http.searchGenres({ library: 'books', q: 'stale' })
  http.searchGenres.mockResolvedValue({
    ...empty,
    names: [
      { token: far.token, name: far.name, meaning: { kind: 'unknown' }, mine: false, works: 1 },
    ],
    names_total: 1,
  })
  renderRoute(entry, http)
  const user = userEvent.setup()
  await user.type(
    await screen.findByRole('searchbox', { name: 'Search genres and names' }),
    'stale',
  )
  await user.click(await screen.findByRole('button', { name: /^Stale shelf/u }))
  await screen.findByText('This name is no longer in this library’s unknown names.')
  expect(screen.queryByRole('button', { name: 'Leave out' })).toBeNull()
  expect(http.changeGenreList).not.toHaveBeenCalled()
})

it.each(['read', 'failed'] as const)(
  'waits for the list before saying a name is gone when the two disagree: list %s',
  async (outcome) => {
    const http = genresHttp()
    const later = unknownRow('Later shelf', 3, 1)
    http.getGenreUnknown.mockResolvedValue({
      schema_version: 'review-genre-unknown-v1',
      library: 'books',
      revision: 5,
      names: [later],
      total: 1,
      cursor: null,
    })
    let answer: (() => void) | undefined
    http.getGenreList.mockResolvedValueOnce(startingList()).mockImplementation(async () => {
      await new Promise<void>((resolve) => {
        answer = resolve
      })
      if (outcome === 'failed') throw new ApiError(503, 'unavailable')
      return { ...startingList(), revision: 5 }
    })
    renderRoute(`/library?lens=all&view=genres&library=books&open=name:${later.token}`, http)
    await waitFor(() => expect(answer).toBeDefined())
    expect(screen.getByText('Loading genres…')).toBeVisible()
    expect(screen.queryByText(/This name is no longer/u)).toBeNull()
    await act(async () => answer?.())
    if (outcome === 'read') await screen.findByRole('heading', { name: 'Later shelf' })
    else {
      expect(await screen.findByRole('button', { name: 'Try again' })).toBeVisible()
      expect(screen.queryByText(/This name is no longer/u)).toBeNull()
      await userEvent
        .setup()
        .type(screen.getByRole('searchbox', { name: 'Search genres and names' }), 'x')
    }
    // One read for the disagreement, however often the page renders after it.
    expect(http.getGenreList).toHaveBeenCalledTimes(2)
  },
)

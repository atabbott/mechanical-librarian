import { act, cleanup, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import {
  ApiError,
  NetworkUnavailableError,
  ResponseDecodeError,
  ReviewApiClient,
  UncertainMutationError,
} from '../src/api/http'
import type {
  GenreApplyRequest,
  GenreApplyResult,
  GenreApplyStatus,
  GenreListView,
  ReviewHttp,
} from '../src/api/http'
import { invalidationKeys } from '../src/liveInvalidation'
import { createHttp, idlePreparation, loadRouteModules, renderRoute } from './fixtures'

beforeAll(loadRouteModules)
afterEach(cleanup)

// #1347 PR C: applying a name's answer to the works that hold it, in Library →
// Genres. Synthetic genres, names and works only.
const hex = (text: string) => {
  let out = ''
  for (const char of text) out += char.codePointAt(0)?.toString(16) ?? ''
  return out.padEnd(64, '0').slice(0, 64)
}
const genreId = (name: string) => hex(`g-${name}`)
const token = (name: string) => hex(`n-${name}`)
const digest = 'd'.repeat(64)
const applicationId = 'a1'.repeat(32)

const list = (): GenreListView => ({
  schema_version: 'review-genre-list-v1',
  library: 'books',
  libraries: [{ library: 'books', label: 'Books' }],
  revision: 4,
  owner_rows: 2,
  genres: ['Western', 'Fantasy', 'Horror'].map((name) => ({
    id: genreId(name),
    name,
    starter_name: name,
    state: 'starter' as const,
    works: 12,
  })),
  names: [
    {
      token: token('Weird West'),
      name: 'Weird West',
      meaning: { kind: 'genres', genres: [genreId('Western'), genreId('Fantasy')] },
      starter: null,
      mine: true,
      works: 9,
    },
    {
      token: token('Spooky'),
      name: 'Spooky',
      meaning: { kind: 'genres', genres: [genreId('Horror')] },
      starter: null,
      mine: true,
      works: 1,
    },
    {
      token: token('Must Read'),
      name: 'Must Read',
      meaning: { kind: 'left_out', reason: 'yours' },
      starter: null,
      mine: true,
      works: 14,
    },
  ],
  unknown: { total: 0, names: [], cursor: null },
})

const status = (
  counts: Partial<Omit<GenreApplyStatus, 'skipped'>> & {
    skipped?: Partial<GenreApplyStatus['skipped']>
  } = {},
): GenreApplyStatus => ({
  application_id: applicationId,
  activity: { q: 'Chose Western and Fantasy for Weird West on 7 works', range_days: 30 },
  listed: 9,
  finished: true,
  stopped: null,
  chosen: 7,
  changed: 0,
  writing: 7,
  stopped_connection: 0,
  not_changed: 0,
  ...counts,
  skipped: {
    pinned: 0,
    yours: 0,
    no_permission: 0,
    full: 0,
    no_other_genre: 0,
    changed: 0,
    preparing: 0,
    no_case: 0,
    ...counts.skipped,
  },
})
const answer = (value: GenreApplyStatus, replayed = false): GenreApplyResult => ({
  ...value,
  schema_version: 'genre-answer-application-v1',
  replayed,
})
const worksOf = (n: number) =>
  Array.from({ length: n }, (_, i) => ({
    connection: 'primary',
    item_id: `item-${String(i)}`,
    review_case_id: `review_case_${i.toString(16).padStart(64, '0')}`,
  }))

/** A works read the test changes between reads, as the server's would move. */
function applyHttp(
  server: {
    total?: number
    listing?: number
    latest?: GenreApplyStatus | null
    apply?: ReviewHttp['applyGenreAnswer']
  } = {},
) {
  const http = createHttp()
  const state = { total: 9, listing: 9, latest: null as GenreApplyStatus | null, ...server }
  return {
    ...http,
    state,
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
    getGenreList: vi.fn<ReviewHttp['getGenreList']>(async () => list()),
    getGenreWorks: vi.fn<ReviewHttp['getGenreWorks']>(async () => ({
      schema_version: 'review-genre-works-v2' as const,
      library: 'books',
      total: state.total,
      works: [
        {
          connection: 'primary',
          item_id: 'item-0',
          title: 'The Lantern Keeper',
          authors: ['Ada Marsh'],
          review_case_id: `review_case_${'0'.repeat(64)}`,
          work_id: `library_work_${'b'.repeat(64)}`,
        },
      ],
      apply: {
        revision: 4,
        group_digest: digest,
        listing_total: state.listing,
        works: worksOf(Math.min(state.listing, 200)),
        latest: state.latest,
      },
    })),
    applyGenreAnswer: vi.fn<ReviewHttp['applyGenreAnswer']>(
      server.apply ??
        (async () => {
          state.latest = status({ skipped: { pinned: 1, yours: 1 } })
          state.listing = 0
          return answer(state.latest)
        }),
    ),
    retryGenreApplication: vi.fn<ReviewHttp['retryGenreApplication']>(async () => {
      state.latest = status({ changed: 5, writing: 2 })
      return answer(state.latest)
    }),
  }
}

const entry = (name: string) => `/library?lens=all&view=genres&open=name:${token(name)}`
const region = () => screen.findByRole('region', { name: /Weird West|Must Read|Spooky/u })
const confirmGroup = (n = 9) =>
  screen.findByRole('group', { name: `Apply to ${String(n)} ${n === 1 ? 'work' : 'works'}` })
const ask = async (user: ReturnType<typeof userEvent.setup>, n = 9) => {
  await user.click(await screen.findByRole('button', { name: `Apply to ${String(n)} works` }))
  const group = await confirmGroup(n)
  await waitFor(() => expect(group).toHaveFocus())
  return group
}
const activityLink = (within_: HTMLElement) => {
  const href = within(within_).getByRole('link', { name: 'Activity' }).getAttribute('href') ?? ''
  const url = new URL(href, 'http://local')
  return {
    path: url.pathname,
    q: url.searchParams.get('q'),
    rangeDays: url.searchParams.get('rangeDays'),
  }
}
/** Focus is never left on the page body. */
const focusKept = () => expect(document.activeElement).not.toBe(document.body)
const resultLine = async (text: string | RegExp) => {
  const line = await screen.findByText(text, { selector: 'p.genres-result' })
  return line
}

describe('applying a genre answer: transport (#1347)', () => {
  const client = (answers: Record<string, unknown>, status = 200) => {
    const fetch = vi.fn<typeof globalThis.fetch>(async (path) =>
      Response.json(answers[(path as string).split('?')[0] ?? ''], { status }),
    )
    return {
      fetch,
      client: new ReviewApiClient({
        csrf: { current: () => 'token', renew: async () => 'token' },
        buildIdentity: 'a'.repeat(64),
        fetch,
      }),
    }
  }
  const works = {
    schema_version: 'review-genre-works-v2',
    library: 'books',
    total: 1,
    works: [
      {
        connection: 'primary',
        item_id: 'item-0',
        title: 'The Lantern Keeper',
        authors: ['Ada Marsh'],
        review_case_id: null,
        work_id: `library_work_${'b'.repeat(64)}`,
      },
    ],
    apply: {
      revision: 4,
      group_digest: digest,
      listing_total: 1,
      works: [{ connection: 'primary', item_id: 'item-0', review_case_id: null }],
      latest: status(),
    },
  }

  it('reads the works with what Apply reaches, decoded by the generated decoder', async () => {
    const { client: v2 } = client({ '/api/v1/library/genres/works': works })
    const read = await v2.getGenreWorks({ library: 'books', name: token('Weird West') })
    expect(read.apply).toEqual(works.apply)
    expect(read.works[0]?.title).toBe('The Lantern Keeper')
    const v1: Record<string, unknown> = { ...works, schema_version: 'review-genre-works-v1' }
    delete v1.apply
    for (const wrong of [
      { ...works, apply: { ...works.apply, group_digest: 'nope' } },
      { ...works, apply: { ...works.apply, works: worksOf(201) } },
      { ...works, apply: { ...works.apply, latest: { ...status(), listed: 0 } } },
      { ...works, apply: { ...works.apply, extra: 1 } },
      { ...works, schema_version: 'review-genre-works-v3' },
      { ...works, works: [{ title: 'missing fields' }] },
      v1,
    ]) {
      const { client: bad } = client({ '/api/v1/library/genres/works': wrong })
      await expect(bad.getGenreWorks({ library: 'books', name: token('x') })).rejects.toThrow(
        ResponseDecodeError,
      )
    }
  })

  it('posts one application with its key and CSRF token, and retries stopped writes', async () => {
    const result = answer(status())
    const { client: api, fetch } = client({
      '/api/v1/library/genres/apply': result,
      [`/api/v1/library/genres/applications/${applicationId}/retry`]: result,
    })
    const request: GenreApplyRequest = {
      library: 'books',
      revision: 4,
      name_token: token('Weird West'),
      group_digest: digest,
      works: worksOf(2),
    }
    expect(await api.applyGenreAnswer(request, 'key-0001-0001-0001')).toEqual(result)
    expect(await api.retryGenreApplication(applicationId)).toEqual(result)
    const [[path, init], [retryPath, retryInit]] = fetch.mock.calls as [
      [string, RequestInit],
      [string, RequestInit],
    ]
    expect(path).toBe('/api/v1/library/genres/apply')
    expect(init.method).toBe('POST')
    expect(JSON.parse(init.body as string)).toEqual(request)
    const headers = new Headers(init.headers)
    expect(headers.get('idempotency-key')).toBe('key-0001-0001-0001')
    expect(headers.get('x-csrf-token')).toBe('token')
    expect(headers.get('x-ml-build-identity')).toBe('a'.repeat(64))
    expect(retryPath).toBe(`/api/v1/library/genres/applications/${applicationId}/retry`)
    expect(retryInit.method).toBe('POST')
    expect(retryInit.body).toBeUndefined()
    expect(new Headers(retryInit.headers).get('x-csrf-token')).toBe('token')
  })

  it('says an answer it cannot read may have been applied, and passes a refusal on', async () => {
    const { client: odd } = client({
      '/api/v1/library/genres/apply': { ...answer(status()), chosen: 201 },
    })
    const request: GenreApplyRequest = {
      library: 'books',
      revision: 4,
      name_token: token('Weird West'),
      group_digest: digest,
      works: worksOf(1),
    }
    await expect(odd.applyGenreAnswer(request, 'key-0001-0001-0001')).rejects.toThrow(
      UncertainMutationError,
    )
    const { client: refused } = client(
      { '/api/v1/library/genres/apply': { error: { code: 'genre_group_changed' } } },
      409,
    )
    await expect(refused.applyGenreAnswer(request, 'key-0001-0001-0001')).rejects.toMatchObject({
      status: 409,
      code: 'genre_group_changed',
    })
  })
})

describe('applying a genre answer: the screen (#1347)', () => {
  it('shows the held note with its button, and the over-200 note', async () => {
    renderRoute(entry('Weird West'), applyHttp())
    const note = await screen.findByText('No work has changed. 9 still hold Weird West.')
    const box = note.closest('div') as HTMLElement
    expect(box).toHaveClass('genres-apply')
    expect(within(box).getByRole('button', { name: 'Apply to 9 works' })).toBeVisible()
    // The Next/Undo/Change row and the works stay below.
    expect(screen.getByRole('button', { name: 'Undo' })).toBeVisible()
    expect(screen.getByText('Works that hold Weird West')).toBeVisible()
    cleanup()
    renderRoute(entry('Weird West'), applyHttp({ total: 340, listing: 340 }))
    expect(
      await screen.findByText(
        'No work has changed. 340 still hold Weird West, and one answer reaches 200.',
      ),
    ).toBeVisible()
    expect(screen.getByRole('button', { name: 'Apply to 200 works' })).toBeVisible()
    cleanup()
    renderRoute(entry('Spooky'), applyHttp({ total: 1, listing: 1 }))
    expect(await screen.findByText('No work has changed. 1 still holds Spooky.')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Apply to 1 work' })).toBeVisible()
  })

  it('asks first, in the box, with Escape and Cancel returning focus to Apply', async () => {
    const user = userEvent.setup()
    const http = applyHttp()
    renderRoute(entry('Weird West'), http)
    const group = await ask(user)
    expect(group).toHaveTextContent(
      'Write Western and Fantasy in place of Weird West on 9 works? Pinned works and works you changed are skipped.',
    )
    expect(screen.queryByText('No work has changed. 9 still hold Weird West.')).toBeNull()
    await user.keyboard('{Escape}')
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Apply to 9 works' })).toHaveFocus(),
    )
    expect(screen.queryByRole('group', { name: 'Apply to 9 works' })).toBeNull()
    await ask(user)
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Apply to 9 works' })).toHaveFocus(),
    )
    expect(http.applyGenreAnswer).not.toHaveBeenCalled()
    cleanup()
    renderRoute(entry('Must Read'), applyHttp({ total: 14, listing: 14 }))
    expect(await ask(user, 14)).toHaveTextContent(
      'Remove Must Read from 14 works? Pinned works and works you changed are skipped. A work with no other genre keeps it.',
    )
  })

  it('sends once while applying, then moves focus to the result and follows the writes', async () => {
    const user = userEvent.setup()
    let release: () => void = () => undefined
    const held = new Promise<void>((resolve) => {
      release = resolve
    })
    const http = applyHttp({
      apply: async () => {
        await held
        http.state.latest = status({ skipped: { pinned: 1, yours: 1 } })
        http.state.listing = 0
        return answer(http.state.latest)
      },
    })
    const { queryClient } = renderRoute(entry('Weird West'), http)
    const group = await ask(user)
    const press = within(group).getByRole('button', { name: 'Apply to 9 works' })
    await user.click(press)
    expect(press).toHaveAttribute('aria-disabled', 'true')
    expect(within(group).getByRole('status')).toHaveTextContent('Applying to 9 works…')
    await user.click(press)
    expect(http.applyGenreAnswer).toHaveBeenCalledTimes(1)
    const [request, key] = http.applyGenreAnswer.mock.calls[0] ?? []
    expect(request).toEqual({
      library: 'books',
      revision: 4,
      name_token: token('Weird West'),
      group_digest: digest,
      works: worksOf(9),
    })
    expect(key).toMatch(/^[A-Za-z0-9._:-]{16,128}$/u)
    await act(async () => release())
    const line = await resultLine('Writing genres to 7 works… Skipped 1 pinned and 1 you changed.')
    expect(line).toHaveAttribute('role', 'status')
    await waitFor(() => expect(line).toHaveFocus())
    expect(screen.queryByRole('group', { name: 'Apply to 9 works' })).toBeNull()
    // The writes land: Activity's frame reads the works again, in place.
    http.state.latest = status({ changed: 7, writing: 0, skipped: { pinned: 1, yours: 1 } })
    http.state.total = 2
    const keys = invalidationKeys({ sequence: 1, subject: null, topic: 'activity' })
    await act(() =>
      Promise.all(keys.map((queryKey) => queryClient.invalidateQueries({ queryKey }))),
    )
    expect(await resultLine('Changed 7 works. Skipped 1 pinned and 1 you changed.')).toBe(line)
    expect(screen.queryByRole('button', { name: /^Apply to/u })).toBeNull()
  })

  it('shows what the works read says once it has caught up, even when another window pressed since', async () => {
    const user = userEvent.setup()
    const http = applyHttp({
      apply: async () => {
        // Another window's press lands before this page reads the works again.
        http.state.latest = {
          ...status({ changed: 3, chosen: 3, writing: 0 }),
          application_id: 'b2'.repeat(32),
        }
        http.state.listing = 0
        return answer(status())
      },
    })
    renderRoute(entry('Weird West'), http)
    const group = await ask(user)
    await user.click(within(group).getByRole('button', { name: 'Apply to 9 works' }))
    expect(await resultLine('Changed 3 works.')).toBeVisible()
  })

  it('S-10 keeps Cancel, Escape, Undo and Change from leaving a press while it is sent', async () => {
    const user = userEvent.setup()
    let release: () => void = () => undefined
    const held = new Promise<void>((resolve) => {
      release = resolve
    })
    const http = applyHttp({
      apply: async () => {
        await held
        http.state.latest = status()
        http.state.listing = 0
        return answer(http.state.latest)
      },
    })
    renderRoute(entry('Weird West'), http)
    const group = await ask(user)
    const press = within(group).getByRole('button', { name: 'Apply to 9 works' })
    await user.click(press)
    const cancel = within(group).getByRole('button', { name: 'Cancel' })
    expect(cancel).toHaveAttribute('aria-disabled', 'true')
    await user.click(cancel)
    expect(group).toBeInTheDocument()
    await user.keyboard('{Escape}')
    expect(group).toBeInTheDocument()
    expect(within(group).getByRole('status')).toHaveTextContent('Applying to 9 works…')
    for (const label of ['Undo', 'Change']) {
      const button = screen.getByRole('button', { name: label })
      expect(button).toHaveAttribute('aria-disabled', 'true')
      await user.click(button)
    }
    expect(http.changeGenreList).not.toHaveBeenCalled()
    // Library's view picker remains; Change must not open any editor control.
    expect(screen.queryAllByRole('combobox')).toEqual([
      screen.getByRole('combobox', { name: 'Library view' }),
    ])
    focusKept()
    await act(async () => release())
    // The owner moved to Change, so the result line does not take focus from it.
    await resultLine('Writing genres to 7 works…')
    expect(screen.getByRole('button', { name: 'Change' })).toHaveFocus()
    expect(screen.getByRole('button', { name: 'Undo' })).not.toHaveAttribute('aria-disabled')
  })

  it('S-12 keeps the result line in one place from part-way to done, and focus off the body', async () => {
    const user = userEvent.setup()
    let release: () => void = () => undefined
    const http = applyHttp({
      latest: status({ changed: 1, writing: 0, stopped_connection: 6 }),
      listing: 0,
    })
    http.retryGenreApplication.mockImplementation(async () => {
      await new Promise<void>((resolve) => {
        release = resolve
      })
      http.state.latest = status({ changed: 5, writing: 2 })
      return answer(http.state.latest)
    })
    const { queryClient } = renderRoute(entry('Weird West'), http)
    const line = await resultLine('Changed 1 of 7 works, then Audiobookshelf did not answer.')
    const press = screen.getByRole('button', { name: 'Apply to 6 works' })
    press.focus()
    await user.keyboard('{Enter}')
    expect(press).toHaveFocus()
    expect(press).toHaveAttribute('aria-disabled', 'true')
    await act(async () => release())
    // The button leaves with the part-way state; focus lands on the line,
    // never on the body, and the line is the same element throughout.
    await waitFor(() => expect(line).toHaveTextContent('Changed 5 of 7 works so far.'))
    expect(line).toHaveFocus()
    http.state.latest = status({ changed: 7, writing: 0 })
    await act(() => queryClient.invalidateQueries({ queryKey: ['genres', 'works'] }))
    expect(await resultLine('Changed 7 works.')).toBe(line)
    expect(line).toHaveFocus()
  })

  it('S-12 keeps focus off the body when a refusal leaves before the works are read again', async () => {
    const user = userEvent.setup()
    let fail = true
    let release: () => void = () => undefined
    const http = applyHttp({
      apply: async () => {
        if (fail) throw new ApiError(409, 'genre_group_changed')
        http.state.latest = status()
        http.state.listing = 0
        return answer(http.state.latest)
      },
    })
    const read = http.getGenreWorks.getMockImplementation()
    renderRoute(entry('Weird West'), http)
    const group = await ask(user)
    await user.click(within(group).getByRole('button', { name: 'Apply to 9 works' }))
    const alert = await screen.findByRole('alert')
    const reload = within(alert).getByRole('button', { name: 'Reload genres' })
    // The works read after Reload genres is held, so only the keeper can act.
    http.getGenreWorks.mockImplementation(async (...args) => {
      await new Promise<void>((resolve) => {
        release = resolve
      })
      return read ? read(...args) : Promise.reject(new Error('no read'))
    })
    reload.focus()
    fail = false
    await user.keyboard('{Enter}')
    expect(screen.queryByRole('alert')).toBeNull()
    focusKept()
    expect(screen.getByRole('button', { name: 'Apply to 9 works' })).toHaveFocus()
    await act(async () => release())
  })

  it('offers the works not reached yet once an apply is done', async () => {
    const user = userEvent.setup()
    const http = applyHttp({
      total: 260,
      listing: 260,
      apply: async () => {
        http.state.latest = status({ listed: 200, chosen: 200, changed: 200, writing: 0 })
        http.state.listing = 60
        return answer(http.state.latest)
      },
    })
    renderRoute(entry('Weird West'), http)
    await ask(user, 200)
    await user.click(
      within(await confirmGroup(200)).getByRole('button', { name: 'Apply to 200 works' }),
    )
    await waitFor(async () => expect(await resultLine('Changed 200 works.')).toHaveFocus())
    expect(await screen.findByText('60 more still hold Weird West.')).toBeVisible()
    await ask(user, 60)
    await user.click(
      within(await confirmGroup(60)).getByRole('button', { name: 'Apply to 60 works' }),
    )
    expect(http.applyGenreAnswer).toHaveBeenCalledTimes(2)
    // Each press is its own application under its own key.
    expect(http.applyGenreAnswer.mock.calls[0]?.[1]).not.toBe(
      http.applyGenreAnswer.mock.calls[1]?.[1],
    )
  })

  it('says the approved skips, and one sentence pointing to Activity for every other reason', async () => {
    renderRoute(
      entry('Weird West'),
      applyHttp({
        latest: status({
          listed: 60,
          chosen: 40,
          changed: 38,
          writing: 0,
          not_changed: 2,
          skipped: {
            pinned: 2,
            no_permission: 4,
            full: 1,
            preparing: 3,
            no_case: 5,
            changed: 2,
            no_other_genre: 3,
          },
        }),
        listing: 0,
      }),
    )
    const line = await resultLine(/^Changed 38 works\./u)
    expect(line.textContent).toBe(
      'Changed 38 works. Skipped 2 pinned. Skipped 4 in a library without write permission. Skipped 1 that already holds 32 genres. 15 did not change. Activity says why.',
    )
    // S-8: the link opens Activity on the press's own row.
    expect(activityLink(line)).toEqual({
      path: '/activity',
      q: 'Chose Western and Fantasy for Weird West on 7 works',
      rangeDays: '30',
    })
    // Restored on return: the line shows, and focus is not moved to it.
    expect(line).not.toHaveFocus()
    cleanup()
    renderRoute(
      entry('Weird West'),
      applyHttp({
        latest: status({ chosen: 0, writing: 0, skipped: { yours: 3, full: 2 } }),
        listing: 0,
      }),
    )
    expect((await resultLine(/^No work has changed\./u)).textContent).toBe(
      'No work has changed. Skipped 3 you changed. Skipped 2 that already hold 32 genres.',
    )
  })

  it('S-13 says none of the works changed when Activity holds every reason', async () => {
    renderRoute(
      entry('Weird West'),
      applyHttp({
        latest: status({ chosen: 1, writing: 0, not_changed: 1, skipped: { no_case: 2 } }),
        listing: 0,
      }),
    )
    const line = await resultLine(/did not change|changed/u)
    expect(line.textContent).toBe('None of the 3 works changed. Activity says why.')
    expect(activityLink(line).q).toBe('Chose Western and Fantasy for Weird West on 7 works')
    cleanup()
    renderRoute(
      entry('Weird West'),
      applyHttp({
        latest: {
          ...status({ chosen: 1, writing: 0, not_changed: 1 }),
          activity: { q: 'Chose Western and Fantasy for Weird West on 1 work', range_days: 90 },
        },
        listing: 0,
      }),
    )
    const one = await resultLine(/did not change/u)
    expect(one.textContent).toBe('The work did not change. Activity says why.')
    expect(activityLink(one)).toEqual({
      path: '/activity',
      q: 'Chose Western and Fantasy for Weird West on 1 work',
      rangeDays: '90',
    })
  })

  it('S-14 says Audiobookshelf did not answer, so no work has changed', async () => {
    renderRoute(
      entry('Weird West'),
      applyHttp({ latest: status({ writing: 0, stopped_connection: 7 }), listing: 0 }),
    )
    const line = await resultLine(/Audiobookshelf/u)
    expect(line.textContent).toBe('Audiobookshelf did not answer, so no work has changed.')
    expect(screen.getByRole('button', { name: 'Apply to 7 works' })).toBeVisible()
  })

  it('says writes stopped part way, and its button retries them', async () => {
    const user = userEvent.setup()
    const http = applyHttp({
      latest: status({ changed: 5, writing: 0, stopped_connection: 2 }),
      listing: 0,
    })
    renderRoute(entry('Weird West'), http)
    await resultLine('Changed 5 of 7 works, then Audiobookshelf did not answer.')
    await user.click(screen.getByRole('button', { name: 'Apply to 2 works' }))
    expect(http.retryGenreApplication).toHaveBeenCalledWith(applicationId)
    const line = await resultLine('Changed 5 of 7 works so far.')
    await waitFor(() => expect(line).toHaveFocus())
    expect(screen.queryByRole('button', { name: 'Apply to 2 works' })).toBeNull()
  })

  it('counts only the works still being written while others have stopped', async () => {
    renderRoute(
      entry('Weird West'),
      applyHttp({
        latest: status({ changed: 0, writing: 2, stopped_connection: 5 }),
        listing: 0,
      }),
    )
    expect(await resultLine('Writing genres to 2 works…')).toBeVisible()
  })

  it('says a failed first read of the works, and Try again reads them', async () => {
    const user = userEvent.setup()
    const http = applyHttp()
    http.getGenreWorks.mockRejectedValueOnce(new ApiError(503, 'unavailable'))
    renderRoute(entry('Weird West'), http)
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Genres could not be loaded.')
    expect(screen.queryByRole('button', { name: /^Apply to/u })).toBeNull()
    await user.click(within(alert).getByRole('button', { name: 'Try again' }))
    expect(await screen.findByRole('button', { name: 'Apply to 9 works' })).toBeVisible()
    expect(screen.queryByRole('alert')).toBeNull()
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Weird West' })).toHaveFocus())
  })

  it('S-15 says a retry got no answer without saying nothing was tried, and the box keeps its button', async () => {
    const user = userEvent.setup()
    const http = applyHttp({
      latest: status({ changed: 5, writing: 0, stopped_connection: 2 }),
      listing: 0,
    })
    http.retryGenreApplication.mockRejectedValueOnce(new NetworkUnavailableError())
    renderRoute(entry('Weird West'), http)
    const press = await screen.findByRole('button', { name: 'Apply to 2 works' })
    await user.click(press)
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(
      'Mechanical Librarian did not answer. Try again to finish applying the answer for Weird West.',
    )
    // No second button: the box's own button tries again.
    expect(within(alert).queryByRole('button')).toBeNull()
    expect(press).toHaveFocus()
    expect(press).toBeVisible()
    await user.click(press)
    await waitFor(async () =>
      expect(await resultLine('Changed 5 of 7 works so far.')).toHaveFocus(),
    )
    expect(http.retryGenreApplication).toHaveBeenCalledTimes(2)
    expect(http.retryGenreApplication).toHaveBeenLastCalledWith(applicationId)
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('S-15 shows how a retry whose answer was lost went once the works are read again', async () => {
    const user = userEvent.setup()
    const http = applyHttp({
      latest: status({ changed: 5, writing: 0, stopped_connection: 2 }),
      listing: 0,
    })
    http.retryGenreApplication.mockImplementationOnce(async () => {
      // The server took the retry; its answer never arrived whole.
      http.state.latest = status({ changed: 6, writing: 1 })
      throw new UncertainMutationError({
        operation: 'retry',
        responseStatus: 200,
        at: 'x',
        reason: 'y',
      })
    })
    renderRoute(entry('Weird West'), http)
    await user.click(await screen.findByRole('button', { name: 'Apply to 2 works' }))
    const line = await resultLine('Changed 6 of 7 works so far.')
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
    expect(line).toHaveFocus()
    expect(document.body.textContent).not.toMatch(/nothing was tried/iu)
    expect(http.retryGenreApplication).toHaveBeenCalledTimes(1)
  })

  it.each([
    ['genre_list_changed', 'The genre list changed in another window. Nothing was saved.'],
    ['genre_group_changed', 'The works that hold Weird West changed. Nothing was saved.'],
  ])(
    'refuses %s beside the box, keeps focus, and Reload genres reads the works again',
    async (code, sentence) => {
      const user = userEvent.setup()
      const http = applyHttp({
        apply: async () => {
          throw new ApiError(409, code)
        },
      })
      renderRoute(entry('Weird West'), http)
      const group = await ask(user)
      const press = within(group).getByRole('button', { name: 'Apply to 9 works' })
      await user.click(press)
      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent(sentence)
      expect(press).toHaveFocus()
      const reads = http.getGenreWorks.mock.calls.length
      await user.click(within(alert).getByRole('button', { name: 'Reload genres' }))
      await waitFor(() => expect(http.getGenreWorks.mock.calls.length).toBeGreaterThan(reads))
      await waitFor(() =>
        expect(screen.getByRole('button', { name: 'Apply to 9 works' })).toHaveFocus(),
      )
      expect(screen.queryByRole('alert')).toBeNull()
    },
  )

  it('says writes are paused or genres ignored, with the way to change it', async () => {
    const user = userEvent.setup()
    let code = 'writes_paused'
    const http = applyHttp({
      apply: async () => {
        throw new ApiError(409, code)
      },
    })
    renderRoute(entry('Weird West'), http)
    const group = await ask(user)
    const press = within(group).getByRole('button', { name: 'Apply to 9 works' })
    await user.click(press)
    const paused = await screen.findByRole('alert')
    expect(paused).toHaveTextContent(
      'Writes are paused, so nothing was saved. Resume writes in Activity.',
    )
    expect(within(paused).getByRole('link', { name: 'Activity' })).toHaveAttribute(
      'href',
      '/activity?eventType=all&rangeDays=30&page=1&pageSize=25',
    )
    expect(press).toHaveFocus()
    code = 'genres_ignored'
    await user.click(press)
    const ignored = await screen.findByText(/Genres are set to Ignore/u)
    expect(ignored).toHaveTextContent('Genres are set to Ignore in Policy, so nothing was saved.')
    expect(within(ignored).getByRole('link', { name: 'Policy' }).getAttribute('href')).toMatch(
      /^\/policy\?section=/u,
    )
  })

  it.each([
    ['a lost request', () => new NetworkUnavailableError()],
    [
      'an uncertain answer',
      () =>
        new UncertainMutationError({
          operation: 'apply',
          responseStatus: 200,
          at: 'x',
          reason: 'y',
        }),
    ],
    ['a server failure', () => new ApiError(503, 'unavailable')],
  ])(
    'S-11 says Mechanical Librarian did not answer after %s, and every way on sends the same request and key',
    async (_, failure) => {
      const user = userEvent.setup()
      let fails = 3
      const http = applyHttp({
        apply: async () => {
          if (fails > 0) {
            fails -= 1
            throw failure()
          }
          http.state.latest = status()
          http.state.listing = 0
          return answer(http.state.latest, true)
        },
      })
      const { router } = renderRoute(entry('Weird West'), http)
      const group = await ask(user)
      await user.click(within(group).getByRole('button', { name: 'Apply to 9 works' }))
      const said =
        'Mechanical Librarian did not answer. Try again to finish applying the answer for Weird West.'
      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent(said)
      expect(alert).not.toHaveTextContent('was not applied')
      // Try again: the same request.
      await user.click(within(alert).getByRole('button', { name: 'Try again' }))
      await waitFor(() => expect(http.applyGenreAnswer).toHaveBeenCalledTimes(2))
      expect(await screen.findByRole('alert')).toHaveTextContent(said)
      // Cancel keeps the unanswered press; Apply from the box sends it again.
      await user.click(screen.getByRole('button', { name: 'Cancel' }))
      expect(screen.getByRole('alert')).toHaveTextContent(said)
      await user.click(await screen.findByRole('button', { name: 'Apply to 9 works' }))
      await user.click(
        within(await confirmGroup()).getByRole('button', { name: 'Apply to 9 works' }),
      )
      await waitFor(() => expect(http.applyGenreAnswer).toHaveBeenCalledTimes(3))
      // Another name and back: the press is still the same one.
      act(() => {
        router.history.push(entry('Spooky'))
      })
      await screen.findByRole('heading', { name: 'Spooky' })
      act(() => {
        router.history.push(entry('Weird West'))
      })
      expect(await screen.findByRole('alert')).toHaveTextContent(said)
      await user.click(within(screen.getByRole('alert')).getByRole('button', { name: 'Try again' }))
      await resultLine('Writing genres to 7 works…')
      const calls = http.applyGenreAnswer.mock.calls
      expect(calls).toHaveLength(4)
      for (const call of calls) expect(call).toEqual(calls[0])
      expect(screen.queryByRole('alert')).toBeNull()
    },
  )

  it('S-11 asks about the works of the press with no answer, even once the works read moves', async () => {
    const user = userEvent.setup()
    let fail = true
    const http = applyHttp({
      apply: async () => {
        if (fail) throw new NetworkUnavailableError()
        http.state.latest = status()
        http.state.listing = 0
        return answer(http.state.latest, true)
      },
    })
    const { queryClient } = renderRoute(entry('Weird West'), http)
    const group = await ask(user)
    await user.click(within(group).getByRole('button', { name: 'Apply to 9 works' }))
    await screen.findByRole('alert')
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    // Another window answered some works meanwhile: the read now offers 6.
    http.state.listing = 6
    await act(() => queryClient.invalidateQueries({ queryKey: ['genres', 'works'] }))
    await waitFor(() => expect(http.getGenreWorks.mock.calls.length).toBeGreaterThan(1))
    const again = await ask(user, 9)
    expect(again).toHaveTextContent('on 9 works?')
    fail = false
    await user.click(within(again).getByRole('button', { name: 'Apply to 9 works' }))
    await resultLine('Writing genres to 7 works…')
    const [first, second] = http.applyGenreAnswer.mock.calls
    expect(second).toEqual(first)
  })

  it('S-11 says the answer was not applied only when the server refused it', async () => {
    const user = userEvent.setup()
    const http = applyHttp({
      apply: async () => {
        throw new ApiError(422, 'invalid_request')
      },
    })
    renderRoute(entry('Weird West'), http)
    const group = await ask(user)
    await user.click(within(group).getByRole('button', { name: 'Apply to 9 works' }))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('The answer for Weird West was not applied.')
    expect(alert).not.toHaveTextContent('did not answer')
  })

  it('S-16 says the list changed in another window, and the line goes on Reload genres', async () => {
    const user = userEvent.setup()
    const http = applyHttp({
      apply: async () => {
        http.state.latest = status({
          finished: false,
          stopped: 'genre_list_changed',
          chosen: 3,
          writing: 3,
          skipped: { pinned: 1 },
        })
        return answer(http.state.latest)
      },
    })
    renderRoute(entry('Weird West'), http)
    const group = await ask(user)
    await user.click(within(group).getByRole('button', { name: 'Apply to 9 works' }))
    await resultLine('Writing genres to 3 works… Skipped 1 pinned.')
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(
      'The genre list changed in another window, so 5 works were left unchanged.',
    )
    await user.click(within(alert).getByRole('button', { name: 'Reload genres' }))
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull())
    focusKept()
  })

  it('S-16 does not say "in another window" for a list change this window made while the press ran', async () => {
    const user = userEvent.setup()
    let release: () => void = () => undefined
    const held = new Promise<void>((resolve) => {
      release = resolve
    })
    const http = applyHttp({
      apply: async () => {
        await held
        http.state.latest = status({
          finished: false,
          stopped: 'genre_list_changed',
          chosen: 3,
          writing: 3,
          skipped: { pinned: 1 },
        })
        return answer(http.state.latest)
      },
    })
    const { router } = renderRoute(entry('Weird West'), http)
    const group = await ask(user)
    await user.click(within(group).getByRole('button', { name: 'Apply to 9 works' }))
    // While it is sent: another name is changed here, then the owner comes back.
    act(() => {
      router.history.push(entry('Spooky'))
    })
    await screen.findByRole('heading', { name: 'Spooky' })
    await user.click(screen.getByRole('button', { name: 'Undo' }))
    await waitFor(() => expect(http.changeGenreList).toHaveBeenCalledTimes(1))
    act(() => {
      router.history.push(entry('Weird West'))
    })
    await screen.findByRole('heading', { name: 'Weird West' })
    await act(async () => release())
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('The genre list changed, so 5 works were left unchanged.')
    expect(alert).not.toHaveTextContent('another window')
    expect(within(alert).queryByRole('button')).toBeNull()
  })

  it('offers nothing to apply while the answer is being changed, and none for a works read without it', async () => {
    const user = userEvent.setup()
    renderRoute(entry('Weird West'), applyHttp())
    await screen.findByRole('button', { name: 'Apply to 9 works' })
    await user.click(screen.getByRole('button', { name: 'Change' }))
    expect(screen.queryByRole('button', { name: /^Apply to/u })).toBeNull()
    cleanup()
    const http = applyHttp()
    http.getGenreWorks.mockImplementation(async () => ({
      schema_version: 'review-genre-works-v2' as const,
      library: 'books',
      total: 9,
      works: [],
      apply: null,
    }))
    renderRoute(entry('Weird West'), http)
    const note = await screen.findByText('No work has changed. 9 still hold Weird West.')
    expect(note).toHaveClass('genres-held-note')
    expect(within(await region()).queryByRole('button', { name: /^Apply to/u })).toBeNull()
  })
})

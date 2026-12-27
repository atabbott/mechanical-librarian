import { act, cleanup, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import { ReviewApiClient } from '../src/api/http'
import type {
  NameGroup,
  NameGroupsView,
  NameVariantsView,
  NameWorksView,
  ReviewHttp,
} from '../src/api/http'
import { invalidationKeys } from '../src/liveInvalidation'
import { boundedSearchName } from '../src/libraryWork'
import { normalizeLibrarySearch } from '../src/router'
import { createHttp, idlePreparation, loadRouteModules, renderRoute } from './fixtures'
import groupsCapture from './wire/get-library-names-groups.200.json'
import summaryCapture from './wire/get-library-names.200.json'
import worksCapture from './wire/get-library-names-works.200.json'

beforeAll(loadRouteModules)
afterEach(cleanup)
afterEach(() => vi.unstubAllGlobals())

// Synthetic names only; each token stands for the form the server issued it for.
const token = (n: number) => n.toString(16).padStart(64, '0')
const form = (n: number, text: string, works = 1, compositionOnly = false) => ({
  form: text,
  token: token(n),
  works,
  composition_only: compositionOnly,
})
const ada: NameGroup = {
  token: token(1),
  works: 3,
  folds: ['punctuation', 'name_order'],
  forms: [form(1, "Ada O'Hara"), form(2, 'Ada O’Hara'), form(3, "O'Hara, Ada")],
  more_forms: 0,
}
const crowded: NameGroup = {
  token: token(20),
  works: 40,
  folds: ['case', 'spacing'],
  forms: Array.from({ length: 16 }, (_, i) => form(20 + i, `Ben  Rowe ${'x'.repeat(i)}`)),
  more_forms: 3,
}
const reader: NameGroup = {
  token: token(50),
  works: 2,
  folds: ['composition'],
  forms: [form(50, 'Zoë Reader', 1, true), form(51, 'Zoe\u0308 Reader', 1, true)],
  more_forms: 0,
}
const counts = (authors: number, narrators: number) => ({
  authors: { groups: authors, works: authors * 3 },
  narrators: { groups: narrators, works: narrators * 2 },
})
const summary = (
  libraries: NameVariantsView['libraries'] = [
    { connection: 'primary', library: 'books', label: 'Books', ...counts(2, 1) },
  ],
): NameVariantsView => ({ schema_version: 'review-name-variants-v1', libraries })
const page = (
  at: { connection: string; library: string; role: 'authors' | 'narrators' },
  groups: NameGroup[],
  cursors: { next?: string; previous?: string } = {},
): NameGroupsView => ({
  schema_version: 'review-name-variants-v1',
  ...at,
  groups,
  total_groups: groups.length,
  total_works: groups.reduce((n, g) => n + g.works, 0),
  next_cursor: cursors.next ?? null,
  previous_cursor: cursors.previous ?? null,
})
const works = (
  at: { connection: string; library: string; role: 'authors' | 'narrators' },
  text: string | null,
): NameWorksView => ({
  schema_version: 'review-name-variants-v1',
  ...at,
  form: text === null ? null : { form: text, works: 2 },
  works:
    text === null
      ? []
      : [
          {
            title: 'The Lantern Keeper',
            authors: [text, 'Second Author'],
            review_case_id: `review_case_${'a'.repeat(64)}`,
            work_id: `library_work_${'b'.repeat(64)}`,
          },
          {
            title: 'Harbour Lights',
            authors: [text],
            review_case_id: null,
            work_id: `library_work_${'c'.repeat(64)}`,
          },
        ],
  total: text === null ? 0 : 2,
  next_cursor: null,
  previous_cursor: null,
})
const namesHttp = (
  read: NameVariantsView = summary(),
  groupsOf: (role: 'authors' | 'narrators') => NameGroup[] = (role) =>
    role === 'authors' ? [ada, crowded] : [reader],
) => {
  const http = createHttp()
  return {
    ...http,
    getPreparation: vi.fn<ReviewHttp['getPreparation']>(async () => ({
      ...idlePreparation,
      libraries: [],
    })),
    getNameVariants: vi.fn<ReviewHttp['getNameVariants']>(async () => read),
    getNameGroups: vi.fn<ReviewHttp['getNameGroups']>(async (at) => page(at, groupsOf(at.role))),
    getNameWorks: vi.fn<ReviewHttp['getNameWorks']>(async (at) => {
      const held = [ada, crowded, reader].flatMap((g) => g.forms).find((f) => f.token === at.form)
      return works(at, held?.form ?? null)
    }),
  }
}
// The preparation read names a connected library, so the view reads Names.
const connected = (http: ReturnType<typeof namesHttp>) => ({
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
})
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
const entry = '/library?lens=all&view=names'
const firstOf = (elements: HTMLElement[]) => {
  const [element] = elements
  if (!element) throw new Error('no element')
  return element
}
const groupsList = (name = 'Authors under more than one form') =>
  screen.findByRole('list', { name })

describe('Library → Names route (#1522)', () => {
  it('keeps the role, library, tokens and groups page, and never a name or another view’s state', () => {
    const g = token(1)
    const f = token(2)
    expect(
      normalizeLibrarySearch({
        lens: 'all',
        view: 'names',
        role: 'narrators',
        library: 'books',
        group: g,
        form: f,
        cursor: 'abc',
        page: '3',
        q: "Ada O'Hara",
        match: 'title_and_creator_exact',
        preview: 'case-1',
        tab: 'kept',
      }),
    ).toEqual({
      lens: 'all',
      view: 'names',
      role: 'narrators',
      library: 'books',
      group: g,
      form: f,
      cursor: 'abc',
      page: 3,
    })
    // Authors is the default and not written; a token must be 64 hex digits; a
    // form needs its group; a page needs its cursor.
    expect(
      normalizeLibrarySearch({
        lens: 'all',
        view: 'names',
        role: 'authors',
        group: "Ada O'Hara",
        form: f,
        page: 2,
      }),
    ).toEqual({ lens: 'all', view: 'names' })
    expect(
      normalizeLibrarySearch({
        lens: 'all',
        view: 'names',
        group: 'A'.repeat(64),
        cursor: 'c',
      }),
    ).toEqual({ lens: 'all', view: 'names', cursor: 'c' })
    expect(
      normalizeLibrarySearch({ lens: 'all', view: 'names', library: 'x'.repeat(129) }),
    ).toEqual({ lens: 'all', view: 'names' })
  })

  it('reads the summary, a page of groups and a form’s works with closed parameters only', async () => {
    const fetch = vi.fn<typeof globalThis.fetch>(async (path) =>
      Response.json(
        typeof path === 'string' && path.startsWith('/api/v1/library/names/groups')
          ? groupsCapture.body
          : typeof path === 'string' && path.startsWith('/api/v1/library/names/works')
            ? worksCapture.body
            : summaryCapture.body,
      ),
    )
    const client = new ReviewApiClient({
      csrf: { current: () => 'token', renew: async () => 'token' },
      fetch,
    })
    const signal = new AbortController().signal
    expect(await client.getNameVariants(signal, 'background')).toEqual(summaryCapture.body)
    expect(
      await client.getNameGroups(
        { connection: 'primary', library: 'ebooks', role: 'authors', cursor: 'next' },
        signal,
      ),
    ).toEqual(groupsCapture.body)
    const held = groupsCapture.body.groups[0]?.forms[0]?.token ?? ''
    expect(
      await client.getNameWorks(
        { connection: 'primary', library: 'ebooks', role: 'authors', form: held },
        signal,
      ),
    ).toEqual(worksCapture.body)
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([
      '/api/v1/library/names',
      '/api/v1/library/names/groups?connection=primary&library=ebooks&role=authors&cursor=next',
      `/api/v1/library/names/works?connection=primary&library=ebooks&role=authors&form=${held}`,
    ])
    expect(new Headers(fetch.mock.calls[0]?.[1]?.headers).get('X-ML-Work-Class')).toBe('background')
  })

  it('opens from the switch with focus on the heading and lists each form as its own element', async () => {
    const user = userEvent.setup()
    const http = connected(namesHttp())
    const { router } = renderRoute('/library?lens=all&view=duplicates', http)
    const switcher = await screen.findByRole('group', { name: 'Library views' })
    await user.click(within(switcher).getByRole('button', { name: 'Names' }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', view: 'names' }),
    )
    const heading = await screen.findByRole('heading', { level: 1, name: 'Library' })
    await waitFor(() => expect(heading).toHaveFocus())
    const list = await groupsList()
    expect(screen.getByRole('heading', { level: 2, name: 'Names' })).toBeVisible()
    expect(
      screen.getByText(
        'Each group holds forms of a name that differ only in capital letters, spacing, quotation marks, dashes or "Family, Given" order. Initials, accents and other spellings stay apart.',
      ),
    ).toBeVisible()
    expect(
      screen.getByText('2 author groups in 6 works · 1 narrator group in 2 works'),
    ).toBeVisible()
    // One library: no chooser.
    expect(screen.queryByRole('combobox', { name: 'Library' })).toBeNull()
    const rows = within(list).getAllByRole('button')
    expect(rows).toHaveLength(2)
    const [first, second] = rows
    if (!first || !second) throw new Error('two groups')
    expect(
      Array.from(first.querySelectorAll('.names-row-form')).map((node) => node.textContent),
    ).toEqual(["Ada O'Hara", 'Ada O’Hara'])
    expect(within(first).getByText('1 more')).toBeVisible()
    expect(within(first).getByText('3 works')).toBeVisible()
    // A group over 16 forms counts the ones it does not list.
    expect(within(second).getByText('17 more')).toBeVisible()
    expect(screen.getByText('Choose a group to see its forms.')).toBeVisible()
    expect(http.getNameGroups).toHaveBeenCalledWith(
      { connection: 'primary', library: 'books', role: 'authors', cursor: undefined },
      expect.any(AbortSignal),
      'foreground',
    )
  })

  it('shows a group’s differences and forms, then a form’s works opening in Library', async () => {
    const user = userEvent.setup()
    const http = connected(namesHttp())
    const { router } = renderRoute(entry, http)
    const list = await groupsList()
    await user.click(firstOf(within(list).getAllByRole('button')))
    const detail = await screen.findByRole('region', { name: 'Forms in this group' })
    await waitFor(() => expect(detail).toHaveFocus())
    expect(router.state.location.search).toEqual({ lens: 'all', view: 'names', group: token(1) })
    expect(
      within(detail).getByText('Differ in quotation marks or dashes · name order'),
    ).toBeVisible()
    expect(
      Array.from(detail.querySelectorAll('.names-form-text')).map((node) => node.textContent),
    ).toEqual(["Ada O'Hara", 'Ada O’Hara', "O'Hara, Ada"])
    expect(within(detail).queryByText('Looks the same as another form')).toBeNull()
    expect(within(detail).getByText('Choose a form to see its works.')).toBeVisible()
    await user.click(within(detail).getByRole('button', { name: /^O'Hara, Ada/u }))
    await waitFor(() => expect(router.state.location.search.form).toBe(token(3)))
    const worksRegion = await screen.findByRole('region', { name: "Works under O'Hara, Ada" })
    // The request names the form by its token, never by its text.
    expect(http.getNameWorks).toHaveBeenCalledWith(
      {
        connection: 'primary',
        library: 'books',
        role: 'authors',
        form: token(3),
        cursor: undefined,
      },
      expect.any(AbortSignal),
      'foreground',
    )
    const withCase = within(worksRegion).getByRole('link', { name: 'The Lantern Keeper' })
    expect(withCase.getAttribute('href')).toBe(
      `/library?lens=all&preview=review_case_${'a'.repeat(64)}`,
    )
    const withoutCase = within(worksRegion).getByRole('link', { name: 'Harbour Lights' })
    expect(withoutCase.getAttribute('href')).toBe(
      `/library?lens=all&q=Harbour+Lights&work=library_work_${'c'.repeat(64)}`,
    )
    // Under an author form a work names only its other authors, and a work
    // with none has no line.
    expect(
      Array.from(worksRegion.querySelectorAll('.names-work-list > li')).map((item) =>
        Array.from(item.querySelectorAll('.names-work-authors li')).map((n) => n.textContent),
      ),
    ).toEqual([['Second Author'], []])
    expect(within(detail).getByRole('button', { name: /^O'Hara, Ada/u })).toHaveAttribute(
      'aria-current',
      'true',
    )
  })

  it('keeps a right-to-left name and title in place', async () => {
    const user = userEvent.setup()
    const hebrew: NameGroup = {
      token: token(60),
      works: 2,
      folds: ['spacing'],
      forms: [form(60, 'עדה כהן'), form(61, 'עדה  כהן')],
      more_forms: 0,
    }
    const http = connected(namesHttp(summary(), () => [hebrew]))
    http.getNameWorks.mockImplementation(async (at) => works(at, 'עדה כהן'))
    renderRoute(entry, http)
    await user.click(within(await groupsList()).getByRole('button'))
    const detail = await screen.findByRole('region', { name: 'Forms in this group' })
    await user.click(firstOf(within(detail).getAllByRole('button', { name: /^עדה/u })))
    const heading = await within(detail).findByRole('heading', { name: 'Works under עדה כהן' })
    expect(heading.textContent).toBe('Works under עדה כהן')
    expect(heading.querySelector('bdi')?.textContent).toBe('עדה כהן')
    // Each form, work title and other author stands in its own direction, so a
    // question mark or bracket stays at the end of the words it belongs to.
    for (const place of [
      '.names-row-form',
      '.names-form-text',
      '.names-work-list a',
      '.names-work-authors li',
    ]) {
      const shown = Array.from(document.querySelectorAll(place))
      expect(shown.length, place).toBeGreaterThan(0)
      for (const node of shown)
        expect(node.querySelector(':scope > bdi')?.textContent, place).toBe(node.textContent)
    }
  })

  it('links to a long title without cutting a mark from its letter', () => {
    // The slice falls inside "e" and its mark in the decomposed form (#2556).
    const title = `${'a'.repeat(127)}e\u0301 tail`
    expect(boundedSearchName(title)).toBe(`${'a'.repeat(127)}\u00e9`)
  })

  it('marks composition-only forms among narrators and says when a form is no longer held', async () => {
    const user = userEvent.setup()
    const http = connected(namesHttp())
    renderRoute(`${entry}&role=narrators`, http)
    const list = await groupsList('Narrators under more than one form')
    expect(
      within(screen.getByRole('group', { name: 'Authors or narrators' })).getByRole('button', {
        name: 'Narrators',
      }),
    ).toHaveAttribute('aria-pressed', 'true')
    await user.click(within(list).getByRole('button'))
    const detail = await screen.findByRole('region', { name: 'Forms in this group' })
    expect(within(detail).getByText('Differ in how accents are stored')).toBeVisible()
    expect(within(detail).getAllByText('Looks the same as another form')).toHaveLength(2)
    // Under a narrator form a work names all its authors.
    await user.click(within(detail).getByRole('button', { name: /^Zoe\u0308 Reader/u }))
    const held = await screen.findByRole('region', { name: /^Works under Zo/u })
    await within(held).findByRole('link', { name: 'Harbour Lights' })
    expect(
      Array.from(held.querySelectorAll('.names-work-list > li')).map((item) =>
        Array.from(item.querySelectorAll('.names-work-authors li')).map((n) => n.textContent),
      ),
    ).toEqual([['Zoe\u0308 Reader', 'Second Author'], ['Zoe\u0308 Reader']])
    http.getNameWorks.mockImplementationOnce(async (at) => works(at, null))
    await user.click(firstOf(within(detail).getAllByRole('button', { name: /Reader/u })))
    expect(await screen.findByText('No work holds this form any more.')).toBeVisible()
  })

  it('says a library has no names under several forms, and a role with none', async () => {
    renderRoute(
      entry,
      connected(
        namesHttp(
          summary([{ connection: 'primary', library: 'books', label: 'Books', ...counts(0, 0) }]),
        ),
      ),
    )
    expect(
      await screen.findByText('No author or narrator appears under more than one form.'),
    ).toBeVisible()
    expect(screen.queryByRole('group', { name: 'Authors or narrators' })).toBeNull()
    expect(screen.queryByText(/groups? in/u)).toBeNull()
    cleanup()
    renderRoute(
      entry,
      connected(
        namesHttp(
          summary([{ connection: 'primary', library: 'books', label: 'Books', ...counts(0, 1) }]),
          (role) => (role === 'authors' ? [] : [reader]),
        ),
      ),
    )
    expect(await screen.findByText('No author appears under more than one form.')).toBeVisible()
    expect(screen.getByText('No author groups · 1 narrator group in 2 works')).toBeVisible()
  })

  it('offers a library choice only with more than one library and reads the chosen one', async () => {
    const user = userEvent.setup()
    const http = connected(
      namesHttp(
        summary([
          { connection: 'primary', library: 'audio', label: 'Audiobooks', ...counts(0, 1) },
          { connection: 'primary', library: 'books', label: 'Books', ...counts(2, 0) },
        ]),
      ),
    )
    const { router } = renderRoute(entry, http)
    const chooser = await screen.findByRole('combobox', { name: 'Library' })
    expect(chooser).toHaveTextContent('Audiobooks')
    await user.click(chooser)
    await user.click(await screen.findByRole('option', { name: 'Books' }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'all',
        view: 'names',
        library: 'books',
      }),
    )
    await waitFor(() =>
      expect(http.getNameGroups).toHaveBeenLastCalledWith(
        { connection: 'primary', library: 'books', role: 'authors', cursor: undefined },
        expect.any(AbortSignal),
        'foreground',
      ),
    )
  })

  it('pages the groups by the server’s cursors', async () => {
    const user = userEvent.setup()
    const http = connected(namesHttp())
    http.getNameGroups.mockImplementation(async (at) =>
      at.cursor === 'second'
        ? page(at, [crowded], { previous: 'first' })
        : page(at, [ada], { next: 'second' }),
    )
    const { router } = renderRoute(entry, http)
    await groupsList()
    await user.click(screen.getByRole('button', { name: /Next/u }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'all',
        view: 'names',
        cursor: 'second',
        page: 2,
      }),
    )
    expect(await screen.findByText('Page 2')).toBeVisible()
    // Focus is on the new page's first group once that page is on screen.
    await waitFor(() => expect(screen.getByRole('button', { name: /^Ben\s+Rowe/u })).toHaveFocus())
    await user.click(screen.getByRole('button', { name: /Previous/u }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', view: 'names' }),
    )
    await waitFor(() => expect(screen.getByRole('button', { name: /^Ada O'Hara/u })).toHaveFocus())
  })

  it('keeps the last page’s rows on screen and inert while another page reads (#2808)', async () => {
    const user = userEvent.setup()
    const http = connected(namesHttp())
    let settle: () => void = () => undefined
    http.getNameGroups.mockImplementation(async (at) => {
      if (at.cursor !== 'second') return page(at, [ada], { next: 'second' })
      await new Promise<void>((resolve) => (settle = resolve))
      return page(at, [crowded], { previous: 'first' })
    })
    const { router } = renderRoute(entry, http)
    const list = await groupsList()
    await user.click(screen.getByRole('button', { name: /Next/u }))
    const second = { lens: 'all', view: 'names', cursor: 'second', page: 2 }
    await waitFor(() => expect(router.state.location.search).toEqual(second))
    const row = within(list).getByRole('button', { name: /^Ada O'Hara/u })
    expect(list).toHaveAttribute('aria-busy', 'true')
    expect(row).toHaveAttribute('aria-disabled', 'true')
    await user.click(row)
    await user.keyboard('{Enter}')
    expect(row).toHaveFocus()
    expect(router.state.location.search).toEqual(second)
    act(() => settle())
    const ben = await screen.findByRole('button', { name: /^Ben\s+Rowe/u })
    await waitFor(() => expect(ben).toHaveFocus())
    expect(ben).not.toHaveAttribute('aria-disabled')
    await user.click(ben)
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ ...second, group: crowded.token }),
    )
  })

  it('keeps an open group’s spellings on screen and inert while another page reads (#2808)', async () => {
    const user = userEvent.setup()
    const http = connected(namesHttp())
    http.getNameGroups.mockImplementation(async (at) =>
      at.cursor === 'second'
        ? new Promise<never>(() => undefined)
        : page(at, [ada], { next: 'second' }),
    )
    const { router } = renderRoute(entry, http)
    await user.click(firstOf(within(await groupsList()).getAllByRole('button')))
    await screen.findByRole('region', { name: 'Forms in this group' })
    const next = { lens: 'all', view: 'names', cursor: 'second', page: 2, group: ada.token }
    await act(() => router.navigate({ to: '/library', search: next as never }))
    const detail = await screen.findByRole('region', { name: 'Forms in this group' })
    const spelling = within(detail).getByRole('button', { name: /^O'Hara, Ada/u })
    await waitFor(() => expect(spelling).toHaveAttribute('aria-disabled', 'true'))
    await user.click(spelling)
    expect(http.getNameWorks).not.toHaveBeenCalled()
    expect(within(detail).getByText('Choose a form to see its works.')).toBeVisible()
  })

  it('reads its summary, groups and works again when the library topic invalidates them', async () => {
    const user = userEvent.setup()
    const http = connected(namesHttp())
    const { queryClient } = renderRoute(entry, http)
    const list = await groupsList()
    await user.click(firstOf(within(list).getAllByRole('button')))
    const detail = await screen.findByRole('region', { name: 'Forms in this group' })
    await user.click(within(detail).getByRole('button', { name: /^O'Hara, Ada/u }))
    await screen.findByRole('region', { name: "Works under O'Hara, Ada" })
    const before = [http.getNameVariants, http.getNameGroups, http.getNameWorks].map(
      (read) => read.mock.calls.length,
    )
    const keys = invalidationKeys({ sequence: 1, subject: null, topic: 'library' })
    await Promise.all(keys.map((queryKey) => queryClient.invalidateQueries({ queryKey })))
    await waitFor(() =>
      expect(
        [http.getNameVariants, http.getNameGroups, http.getNameWorks].map(
          (read) => read.mock.calls.length,
        ),
      ).toEqual(before.map((n) => n + 1)),
    )
  })

  it('on a phone shows the list or one group, with a way back to the list', async () => {
    phone(true)
    const user = userEvent.setup()
    const http = connected(namesHttp())
    const { router } = renderRoute(entry, http)
    const list = await groupsList()
    expect(screen.queryByText('Choose a group to see its forms.')).toBeNull()
    const row = firstOf(within(list).getAllByRole('button'))
    await user.click(row)
    const back = await screen.findByRole('button', { name: 'All names' })
    await user.click(back)
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', view: 'names' }),
    )
    await waitFor(() =>
      expect(
        within(screen.getByRole('list', { name: 'Authors under more than one form' })).getAllByRole(
          'button',
        )[0],
      ).toHaveFocus(),
    )
  })

  it('says it is loading while the summary and a page of groups read', async () => {
    const http = connected(namesHttp())
    let answer: (read: NameVariantsView) => void = () => undefined
    http.getNameVariants.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve
        }),
    )
    http.getNameGroups.mockImplementationOnce(() => new Promise(() => undefined))
    renderRoute(entry, http)
    expect(await screen.findByText('Loading names…')).toHaveAttribute('role', 'status')
    answer(summary())
    expect(
      await within(await screen.findByRole('region', { name: 'Names' })).findByRole('status'),
    ).toHaveTextContent('Loading names…')
    expect(screen.queryByRole('list', { name: 'Authors under more than one form' })).toBeNull()
  })

  it('says a failed read with a way to read again, and points to Settings with no library', async () => {
    const user = userEvent.setup()
    const http = connected(namesHttp())
    http.getNameVariants.mockRejectedValueOnce(new TypeError('Failed to fetch'))
    renderRoute(entry, http)
    const alert = await screen.findByRole('alert')
    await user.click(within(alert).getByRole('button', { name: 'Reload' }))
    expect(await groupsList()).toBeVisible()
    cleanup()
    renderRoute(entry, namesHttp())
    const none = await screen.findByText(/No works yet\. Add a library in/u)
    expect(none).toHaveTextContent('No works yet. Add a library in Settings.')
    expect(within(none).getByRole('link', { name: 'Settings' })).toBeVisible()
    expect(screen.queryByRole('list', { name: 'Authors under more than one form' })).toBeNull()
  })
})

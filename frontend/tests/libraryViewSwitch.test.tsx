import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, expect, it, vi } from 'vitest'

import { ApiError } from '../src/api/http'
import { createHttp, loadRouteModules, renderRoute } from './fixtures'

beforeAll(loadRouteModules)
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it('offers all Library views in the labelled picker and shares route and focus behavior', async () => {
  const user = userEvent.setup()
  const { router } = renderRoute('/library?lens=all&q=orchard', createHttp())
  const options = ['Works', 'Covers', 'Duplicates', 'Names', 'Genres', 'File health']
  expect(
    within(await screen.findByRole('combobox', { name: 'Library view' }))
      .getAllByRole('option')
      .map((option) => option.textContent),
  ).toEqual(options)
  for (const [value, search] of [
    ['covers', { lens: 'all', view: 'covers', tab: 'decide' }],
    ['duplicates', { lens: 'all', view: 'duplicates' }],
    ['names', { lens: 'all', view: 'names' }],
    ['genres', { lens: 'all', view: 'genres' }],
    ['file_health', { lens: 'all', view: 'file_health' }],
    ['works', { lens: 'all' }],
  ] as const) {
    await user.selectOptions(screen.getByRole('combobox', { name: 'Library view' }), value)
    await waitFor(() => expect(router.state.location.search).toEqual(search))
    await waitFor(() => expect(document.querySelector('main [data-route-focus]')).toHaveFocus())
    expect(screen.getByRole('combobox', { name: 'Library view' })).toHaveValue(value)
    const segments = screen.getByRole('group', { name: 'Library views' })
    expect(
      within(segments)
        .getAllByRole('button')
        .map((button) => button.textContent),
    ).toEqual(options)
    expect(within(segments).getByRole('button', { pressed: true })).toHaveTextContent(
      within(screen.getByRole('combobox', { name: 'Library view' })).getByRole('option', {
        selected: true,
      }).textContent,
    )
  }
  router.history.back()
  await waitFor(() => expect(router.state.location.search.view).toBe('file_health'))
  expect(screen.getByRole('combobox', { name: 'Library view' })).toHaveValue('file_health')
})

it('keeps the search when filtering and retains the filter while typing', async () => {
  const user = userEvent.setup()
  const { router } = renderRoute('/library?lens=all&q=Book', createHttp())
  const filters = await screen.findByRole('combobox', { name: 'Filter works' })
  await user.selectOptions(filters, 'needs_attention')
  await waitFor(() =>
    expect(router.state.location.search).toEqual({ lens: 'needs_attention', q: 'Book' }),
  )
  const search = screen.getByRole('searchbox')
  await user.clear(search)
  await user.type(search, 'Orchard')
  await waitFor(() =>
    expect(router.state.location.search).toEqual({ lens: 'needs_attention', q: 'Orchard' }),
  )
  expect(search).toHaveFocus()
  expect(filters).toHaveValue('needs_attention')
})

it('returns a compact list to its originating row and position even when a tap did not focus it', async () => {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query === '(max-width: 1024px)',
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
  const scrollTo = vi.fn()
  vi.stubGlobal('scrollTo', scrollTo)
  vi.stubGlobal('scrollY', 567)
  const user = userEvent.setup()
  const { router } = renderRoute('/library?lens=needs_attention&q=Book', createHttp())
  const row = await screen.findByRole('button', { name: /^A Book\./u })
  // jsdom does not lay out elements; the visible original row has a client rect.
  vi.spyOn(row, 'getClientRects').mockReturnValue({ length: 1 } as DOMRectList)
  row.blur()
  fireEvent.click(row)
  await waitFor(() => expect(router.state.location.search.preview).toBeDefined())
  await user.click(await screen.findByRole('button', { name: 'Back to works' }))
  await waitFor(() => expect(row).toHaveFocus())
  expect(scrollTo).toHaveBeenLastCalledWith({ top: 567 })
  expect(router.state.location.search).toEqual({ lens: 'needs_attention', q: 'Book' })
})

it.each([
  ['with the work still open', true],
  ['from the queue with no work open', false],
] as const)('keeps the list position through Attention %s only', async (_case, open) => {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query === '(max-width: 1024px)',
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
  const scrollTo = vi.fn()
  vi.stubGlobal('scrollTo', scrollTo)
  vi.stubGlobal('scrollY', 567)
  // jsdom does not lay out elements; every connected row has a client rect.
  const rects = vi
    .spyOn(Element.prototype, 'getClientRects')
    .mockReturnValue({ length: 1 } as DOMRectList)
  try {
    const user = userEvent.setup()
    const { router } = renderRoute('/library?lens=needs_attention&q=Book', createHttp())
    fireEvent.click(await screen.findByRole('button', { name: /^A Book\./u }))
    await screen.findByRole('button', { name: 'Back to works' })
    await user.click(screen.getByRole('button', { name: /^Attention/u }))
    await screen.findByLabelText('Attention queue')
    if (!open)
      await act(async () => {
        await router.navigate({
          to: '/library',
          search: { lens: 'needs_attention', q: 'Book', attention: 'open' },
        })
      })
    await user.click(screen.getByRole('button', { name: 'All works' }))
    if (open) await user.click(await screen.findByRole('button', { name: 'Back to works' }))
    const row = await screen.findByRole('button', { name: /^A Book\./u })
    if (open) {
      await waitFor(() => expect(row).toHaveFocus())
      expect(scrollTo).toHaveBeenLastCalledWith({ top: 567 })
    } else {
      await waitFor(() => expect(screen.getByRole('button', { name: /^Attention/u })).toHaveFocus())
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 100))
      })
      expect(row).not.toHaveFocus()
    }
    expect(router.state.location.search).toEqual({ lens: 'needs_attention', q: 'Book' })
  } finally {
    rects.mockRestore()
  }
})

it('shows the queue on a compact screen when its address opens a work that is not there', async () => {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query === '(max-width: 1024px)',
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
  const http = createHttp()
  const { router } = renderRoute(
    '/library?attention=open&attentionDetail=open&work=library_work_gone',
    http,
  )
  expect(await screen.findByLabelText('Attention queue')).toBeInTheDocument()
  await waitFor(() => expect(router.state.location.search.work).toBeUndefined())
  expect(router.state.location.search.attentionDetail).toBeUndefined()
  expect(document.querySelector('.attention-detail')).toBeNull()
  expect(screen.getByLabelText('Attention queue')).toBeInTheDocument()
})

it('writes a large count of new works with a separator', async () => {
  const http = createHttp()
  const library = await http.getLibrary({ lens: 'all' })
  http.getLibrary = vi.fn(async () => ({
    ...library,
    counts: { ...library.counts, new: 1234 },
  }))
  renderRoute('/library', http)
  expect(await screen.findByRole('option', { name: 'New (1,234)' })).toBeInTheDocument()
})

it('keeps the work open on a compact screen while the list that holds it loads', async () => {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query === '(max-width: 1024px)',
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
  const http = createHttp()
  const library = await http.getLibrary({ lens: 'all' })
  let release!: () => void
  const held = new Promise<void>((resolve) => {
    release = resolve
  })
  http.getLibrary = vi.fn(async () => {
    await held
    return library
  })
  const work = library.works[0]?.workId ?? ''
  const { router } = renderRoute(`/library?attention=open&attentionDetail=open&work=${work}`, http)
  await waitFor(() => expect(http.getLibrary).toHaveBeenCalled())
  await waitFor(() => expect(document.querySelector('.library-workspace')).not.toBeNull())
  expect(document.querySelector('.library-workspace')).toHaveClass('attention-detail')
  await act(async () => release())
  await screen.findByRole('button', { name: 'Back to Attention' })
  expect(router.state.location.search.work).toBe(work)
})

it('shows the queue on a compact screen when the list that holds the open work fails', async () => {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query === '(max-width: 1024px)',
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
  const http = createHttp()
  http.getLibrary = vi.fn(async () => {
    throw new ApiError(503, 'unavailable')
  })
  renderRoute('/library?attention=open&attentionDetail=open&work=library_work_1', http)
  await waitFor(() => expect(document.querySelector('.library-workspace')).not.toBeNull())
  await waitFor(() =>
    expect(document.querySelector('.library-workspace')).not.toHaveClass('attention-detail'),
  )
  expect(screen.getByLabelText('Attention queue')).toBeInTheDocument()
})

import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, expect, it, vi } from 'vitest'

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

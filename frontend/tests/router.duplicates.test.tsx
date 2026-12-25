import { cleanup, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

import { normalizeLibrarySearch } from '../src/router'
import { createHttp, library, loadRouteModules, renderRoute } from './fixtures'

beforeAll(loadRouteModules)
afterEach(cleanup)

describe('Library → Duplicates route (#1342)', () => {
  it('keeps the open group, a level other than the default, the search and page, and nothing of Works', () => {
    expect(
      normalizeLibrarySearch({
        lens: 'all',
        view: 'duplicates',
        group: 'g1',
        match: 'title_and_creator_exact',
        q: 'title',
        preview: 'case-1',
        tab: 'kept',
      }),
    ).toEqual({
      lens: 'all',
      view: 'duplicates',
      group: 'g1',
      match: 'title_and_creator_exact',
      q: 'title',
    })
    // A page after the first is kept, from the address's text or a number;
    // the first, a fraction, a negative or a word is not written.
    expect(normalizeLibrarySearch({ lens: 'all', view: 'duplicates', page: '3' })).toEqual({
      lens: 'all',
      view: 'duplicates',
      page: 3,
    })
    for (const page of [1, '1', 2.5, -2, 'next', 2_000_000]) {
      expect(normalizeLibrarySearch({ lens: 'all', view: 'duplicates', page })).toEqual({
        lens: 'all',
        view: 'duplicates',
      })
    }
    // The default level is not written; any other value is dropped.
    expect(
      normalizeLibrarySearch({ lens: 'all', view: 'duplicates', match: 'title_and_creator' }),
    ).toEqual({ lens: 'all', view: 'duplicates' })
    expect(
      normalizeLibrarySearch({ lens: 'all', view: 'duplicates', match: 'identifier' }),
    ).toEqual({ lens: 'all', view: 'duplicates' })
    expect(
      normalizeLibrarySearch({ lens: 'hostile', view: 'duplicates', group: 'x'.repeat(129) }),
    ).toEqual({ lens: 'all', view: 'duplicates' })
    expect(normalizeLibrarySearch({ lens: 'all', view: 'other', group: 'g1' })).toEqual({
      lens: 'all',
    })
  })

  it('offers Works, Covers, Duplicates and Names, and focuses the heading of the view it opens', async () => {
    const user = userEvent.setup()
    const http = { ...createHttp(), getLibrary: vi.fn(async () => library) }
    const { router } = renderRoute('/library?lens=all', http)
    const switcher = await screen.findByRole('group', { name: 'Library views' })
    expect(
      within(switcher)
        .getAllByRole('button')
        .map((button) => button.textContent),
    ).toEqual(['Works', 'Covers', 'Duplicates', 'Names'])
    await user.click(within(switcher).getByRole('button', { name: 'Duplicates' }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', view: 'duplicates' }),
    )
    const heading = await screen.findByRole('heading', { level: 1, name: 'Library' })
    await waitFor(() => expect(heading).toHaveFocus())
    const moved = screen.getByRole('group', { name: 'Library views' })
    expect(within(moved).getByRole('button', { name: 'Duplicates' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    expect(http.getDuplicates).toHaveBeenCalledWith(
      'title_and_creator',
      expect.any(AbortSignal),
      'foreground',
    )
    await user.click(within(moved).getByRole('button', { name: 'Works' }))
    await waitFor(() => expect(router.state.location.search).toEqual({ lens: 'all' }))
  })
})

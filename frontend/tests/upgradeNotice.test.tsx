import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError, CsrfRenewedError } from '../src/api/http'
import type { ReviewHttp, UpgradeNotice as Notice, UpgradeNoticeView } from '../src/api/http'
import { SHOW_ALL_KEPT_NOTICE, UpgradeNotice } from '../src/components/UpgradeNotice'
import { formatDate } from '../src/dates'
import { activity, consentOf, createHttp, loadRouteModules, renderRoute } from './fixtures'

beforeAll(loadRouteModules)

const tidies =
  'Add missing values for genres is now Tidy and add. It now also renames genres as your genre list names them and removes names the list leaves out. To keep the genres you have, choose Fill only in Policy.'
// A notice for a library that sends genres to Automatic under Tidy and add.
const tidying = (current: Notice): Notice => ({
  ...current,
  changed_options: ['genres_add_tidies'],
})
const view = (notice: Notice | null): UpgradeNoticeView => ({
  schema_version: 'upgrade-notice-v6',
  notice,
})
const notice = (
  kept: number,
  asked: number,
  preparing = false,
  unchecked = 0,
  added: Notice['added_destinations'] = [],
): Notice => ({
  regeneration_id: 'regeneration_1',
  preparing,
  kept,
  asked_again: asked,
  not_yet_checked: unchecked,
  set_aside: [],
  set_aside_total: 0,
  policy_check_settled: false,
  reviewer_requests: 0,
  writes_kept_for_readback: 0,
  added_destinations: added,
  restore_point_kept: true,
  reset: [],
  changed_options: [],
})
const httpWith = (current: Notice | null) => {
  const http = createHttp()
  http.getUpgradeNotice = vi.fn(async () => view(current))
  return http
}
const renderNotice = (http: ReviewHttp, showAllKept?: boolean, brief?: boolean) => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return {
    queryClient,
    ...render(
      <QueryClientProvider client={queryClient}>
        <UpgradeNotice
          http={http}
          {...(showAllKept === undefined ? {} : { showAllKept })}
          {...(brief === undefined ? {} : { brief })}
        />
      </QueryClientProvider>,
    ),
  }
}
// The notice's sentences, its paragraphs joined, or null once the read
// settled with nothing to say.
const noticeText = async (current: Notice | null, showAllKept?: boolean, brief?: boolean) => {
  const { container, queryClient } = renderNotice(httpWith(current), showAllKept, brief)
  await waitFor(() => expect(queryClient.getQueryState(['upgrade-notice'])?.status).toBe('success'))
  // React Query notifies its observers on the next task, so let that run.
  await act(async () => new Promise((resolve) => setTimeout(resolve, 0)))
  const paragraphs = [
    ...container.querySelectorAll('.cm-upgrade-notice > div:first-child > p'),
  ].map((paragraph) => paragraph.textContent)
  return paragraphs.length ? paragraphs.join(' ') : null
}

describe('upgrade notice copy', () => {
  it.each([
    [
      notice(12, 3),
      '3 of your answers are asked again after the upgrade. Each one says why. The other 12 were kept.',
    ],
    [notice(12, 1), '1 of your answers is asked again after the upgrade. The other 12 were kept.'],
    [
      notice(1, 3),
      '3 of your answers are asked again after the upgrade. Each one says why. The other one was kept.',
    ],
    [notice(1, 1), '1 of your answers is asked again after the upgrade. The other one was kept.'],
    [notice(0, 1), 'Your 1 answer is asked again after the upgrade.'],
    [notice(0, 3), 'All 3 of your answers are asked again after the upgrade. Each one says why.'],
    [notice(1, 0), 'After the upgrade, your 1 answer was kept.'],
    [notice(12, 0), 'After the upgrade, all 12 of your answers were kept.'],
    [notice(1_234, 0), 'After the upgrade, all 1,234 of your answers were kept.'],
    [notice(0, 0), null],
    [notice(0, 0, true), 'Preparing your library after the upgrade.'],
    [
      notice(1, 1, true),
      'Preparing your library after the upgrade. So far 1 of your answers was kept and 1 was asked again.',
    ],
    [
      notice(12, 3, true),
      'Preparing your library after the upgrade. So far 12 of your answers were kept and 3 were asked again.',
    ],
    [
      notice(0, 2, true),
      'Preparing your library after the upgrade. So far 2 of your answers were asked again.',
    ],
    [
      notice(1, 0, true),
      'Preparing your library after the upgrade. So far 1 of your answers was kept.',
    ],
    [
      notice(0, 1, true),
      'Preparing your library after the upgrade. So far 1 of your answers was asked again.',
    ],
    // Answers not yet checked and nothing preparing: no total is said.
    [notice(1, 1, false, 4), '1 of your answers is asked again after the upgrade and 1 was kept.'],
    [
      notice(12, 3, false, 4),
      '3 of your answers are asked again after the upgrade and 12 were kept.',
    ],
    [
      notice(12, 1, false, 1),
      '1 of your answers is asked again after the upgrade and 12 were kept.',
    ],
    [notice(1, 3, false, 2), '3 of your answers are asked again after the upgrade and 1 was kept.'],
    [notice(0, 1, false, 4), '1 of your answers is asked again after the upgrade.'],
    [notice(0, 3, false, 4), '3 of your answers are asked again after the upgrade.'],
    [notice(1, 0, false, 4), '1 of your answers was kept after the upgrade.'],
    [notice(12, 0, false, 4), '12 of your answers were kept after the upgrade.'],
    [notice(1_234, 0, false, 1), '1,234 of your answers were kept after the upgrade.'],
    [notice(0, 0, false, 6), null],
    // Preparing says so far whatever is unchecked.
    [
      notice(12, 3, true, 4),
      'Preparing your library after the upgrade. So far 12 of your answers were kept and 3 were asked again.',
    ],
    // The fields the new version also writes come last (#2184).
    [
      notice(0, 0, false, 0, ['narrators']),
      'Mechanical Librarian now also writes the narrators in each library with write permission.',
    ],
    [
      notice(0, 0, false, 0, ['isbn', 'language', 'tags']),
      'Mechanical Librarian now also writes the ISBN, language, and tags in each library with write permission.',
    ],
    [
      notice(0, 0, false, 6, ['explicit']),
      'Mechanical Librarian now also writes the explicit content in each library with write permission.',
    ],
    [
      notice(12, 3, false, 0, ['narrators']),
      '3 of your answers are asked again after the upgrade. Each one says why. The other 12 were kept. Mechanical Librarian now also writes the narrators in each library with write permission.',
    ],
    [
      notice(1, 1, true, 4, ['narrators']),
      'Preparing your library after the upgrade. So far 1 of your answers was kept and 1 was asked again. Mechanical Librarian now also writes the narrators in each library with write permission.',
    ],
    [
      notice(1, 0, false, 4, ['narrators']),
      '1 of your answers was kept after the upgrade. Mechanical Librarian now also writes the narrators in each library with write permission.',
    ],
    // Tidy and add's paragraph links to Policy, so it is read on Activity
    // with the router: see 'lists each group with its works on Activity'.
    [null, null],
  ])('says %o as %s', async (current, expected) => {
    expect(await noticeText(current)).toBe(expected)
  })

  it('says an all-kept regeneration only while the switch is on', async () => {
    expect(SHOW_ALL_KEPT_NOTICE).toBe(true)
    expect(await noticeText(notice(12, 0), false)).toBeNull()
    expect(await noticeText(notice(12, 3), false)).toBe(
      '3 of your answers are asked again after the upgrade. Each one says why. The other 12 were kept.',
    )
    expect(await noticeText(notice(2, 0, true), false)).toBe(
      'Preparing your library after the upgrade. So far 2 of your answers were kept.',
    )
  })
})

describe('upgrade notice in brief, for the Attention rail', () => {
  it.each([
    [notice(12, 3), '3 of your answers are asked again after the upgrade.'],
    [notice(12, 1), '1 of your answers is asked again after the upgrade.'],
    [notice(0, 1), 'Your 1 answer is asked again after the upgrade.'],
    [notice(0, 3), 'All 3 of your answers are asked again after the upgrade.'],
    [notice(12, 0), 'After the upgrade, all 12 of your answers were kept.'],
    [notice(12, 3, true), 'Preparing your library after the upgrade.'],
    [notice(0, 0, true), 'Preparing your library after the upgrade.'],
    [
      notice(12, 3, false, 4),
      '3 of your answers are asked again after the upgrade and 12 were kept.',
    ],
    [notice(1, 0, false, 4), '1 of your answers was kept after the upgrade.'],
    [notice(0, 0, false, 4), null],
    [notice(0, 0), null],
    // The added fields are what the rail says whenever there are any (#2184).
    [
      notice(0, 0, false, 0, ['narrators']),
      'Mechanical Librarian now also writes the narrators in each library with write permission.',
    ],
    [
      notice(12, 3, false, 0, ['narrators']),
      'Mechanical Librarian now also writes the narrators in each library with write permission.',
    ],
    [
      notice(12, 3, false, 4, ['explicit', 'tags']),
      'Mechanical Librarian now also writes the explicit content and tags in each library with write permission.',
    ],
    [
      notice(0, 0, true, 0, ['narrators']),
      'Mechanical Librarian now also writes the narrators in each library with write permission.',
    ],
    // The counts come first; the Tidy line is said when nothing else is.
    [tidying(notice(12, 3)), '3 of your answers are asked again after the upgrade.'],
    [
      tidying(notice(0, 0)),
      'Add missing values for genres is now Tidy and add, which also renames and removes genres.',
    ],
  ])('says one sentence of %o: %s', async (current, expected) => {
    expect(await noticeText(current, undefined, true)).toBe(expected)
  })

  it('is said only while the all-kept switch allows it', async () => {
    expect(await noticeText(notice(12, 0), false, true)).toBeNull()
    expect(await noticeText(notice(12, 0, false, 4), false, true)).toBeNull()
    expect(await noticeText(notice(12, 0, false, 0, ['narrators']), false, true)).toBe(
      'Mechanical Librarian now also writes the narrators in each library with write permission.',
    )
  })
})

describe('upgrade notice dismissal', () => {
  it('sends the regeneration and hides the notice', async () => {
    const user = userEvent.setup()
    const http = httpWith(notice(12, 3))
    renderNotice(http)
    await user.click(await screen.findByRole('button', { name: 'Dismiss' }))
    expect(http.dismissUpgradeNotice).toHaveBeenCalledWith('regeneration_1')
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Dismiss' })).toBeNull())
  })

  it('is no live region, so the counts are not announced again on each read', async () => {
    const http = httpWith(notice(12, 3, true))
    const { container } = renderNotice(http)
    await screen.findByRole('button', { name: 'Dismiss' })
    const section = container.querySelector('.cm-upgrade-notice')
    expect(section).not.toHaveAttribute('aria-live')
    expect(section?.closest('[aria-live]')).toBeNull()
    expect(within(section as HTMLElement).queryByRole('status')).toBeNull()
    expect(within(section as HTMLElement).queryByRole('alert')).toBeNull()
  })

  it('reads a stale notice again and says nothing more', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getUpgradeNotice = vi
      .fn<ReviewHttp['getUpgradeNotice']>()
      .mockResolvedValueOnce(view(notice(12, 3)))
      .mockResolvedValue(view({ ...notice(5, 1), regeneration_id: 'regeneration_2' }))
    http.dismissUpgradeNotice = vi.fn(async () => {
      throw new ApiError(409, 'stale')
    })
    renderNotice(http)
    await user.click(await screen.findByRole('button', { name: 'Dismiss' }))
    expect(
      await screen.findByText(
        '1 of your answers is asked again after the upgrade. The other 5 were kept.',
      ),
    ).toBeVisible()
    expect(http.getUpgradeNotice).toHaveBeenCalledTimes(2)
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it.each([
    [new ApiError(422, 'request'), 'Nothing was changed. Try again.'],
    [new CsrfRenewedError(), 'Your session was refreshed. Press again.'],
    [
      new ApiError(503, 'persistence'),
      'No answer came back. Check whether the change took effect before pressing again.',
    ],
  ])('keeps the notice and says why after %o', async (error, copy) => {
    const user = userEvent.setup()
    const http = httpWith(notice(12, 3))
    http.dismissUpgradeNotice = vi.fn(async () => {
      throw error
    })
    renderNotice(http)
    await user.click(await screen.findByRole('button', { name: 'Dismiss' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(copy)
    expect(screen.getByRole('button', { name: 'Dismiss' })).toBeVisible()
  })
})

describe('upgrade notice placement', () => {
  const sentence =
    '3 of your answers are asked again after the upgrade. Each one says why. The other 12 were kept.'
  const brief = '3 of your answers are asked again after the upgrade.'

  it('reads directly under the Activity heading', async () => {
    renderRoute('/activity#activity-library-progress', httpWith(notice(12, 3)))
    const text = await screen.findByText(sentence)
    const section = text.closest('section')
    expect(section).toHaveClass('cm-upgrade-notice')
    const heading = document.querySelector('header.cm-page-heading')
    expect(heading?.matches('header.cm-page-heading')).toBe(true)
    expect(within(heading as HTMLElement).getByRole('heading', { level: 1 })).toHaveTextContent(
      'Activity',
    )
  })

  it('reads in the Attention rail under its header, and nowhere else on Library', async () => {
    const http = httpWith(notice(12, 3))
    const { router } = renderRoute('/library?lens=all', http)
    expect(await screen.findByRole('heading', { level: 1 })).toBeVisible()
    expect(screen.queryByText(sentence)).toBeNull()
    expect(screen.queryByText(brief)).toBeNull()
    await act(async () =>
      router.navigate({ to: '/library', search: { lens: 'all', attention: 'open' } }),
    )
    const rail = await screen.findByLabelText('Attention queue')
    const text = await within(rail).findByText(brief)
    // Only the first sentence, beside Dismiss, so the field rows move least.
    expect(text.closest('section')).toHaveClass('cm-upgrade-notice-brief')
    expect(text.closest('section')?.previousElementSibling?.tagName).toBe('HEADER')
    expect(screen.getAllByText(brief)).toHaveLength(1)
    expect(screen.queryByText(sentence)).toBeNull()
  })

  it('a dismissal on Activity hides it in the Attention rail', async () => {
    const user = userEvent.setup()
    let current: Notice | null = notice(12, 3)
    const http = createHttp()
    http.getUpgradeNotice = vi.fn(async () => view(current))
    // The server says nothing more once dismissed; the cache is cleared first.
    http.dismissUpgradeNotice = vi.fn(async () => {
      current = null
    })
    const { router, queryClient } = renderRoute('/activity#activity-library-progress', http)
    await screen.findByText(sentence)
    await user.click(screen.getByRole('button', { name: 'Dismiss' }))
    await waitFor(() => expect(screen.queryByText(sentence)).toBeNull())
    expect(queryClient.getQueryData(['upgrade-notice'])).toEqual(view(null))
    await act(async () =>
      router.navigate({ to: '/library', search: { lens: 'all', attention: 'open' } }),
    )
    const rail = await screen.findByLabelText('Attention queue')
    await act(async () => Promise.resolve())
    expect(within(rail).queryByText(brief)).toBeNull()
    expect(within(rail).queryByRole('button', { name: 'Dismiss' })).toBeNull()
    expect(http.dismissUpgradeNotice).toHaveBeenCalledTimes(1)
  })

  it('a dismissal on Activity moves focus to the Activity heading', async () => {
    const user = userEvent.setup()
    renderRoute('/activity#activity-library-progress', httpWith(notice(12, 3)))
    await screen.findByText(sentence)
    await user.click(screen.getByRole('button', { name: 'Dismiss' }))
    await waitFor(() => expect(screen.queryByText(sentence)).toBeNull())
    const heading = screen.getByRole('heading', { level: 1, name: 'Activity' })
    expect(document.activeElement).toBe(heading.closest('header'))
    expect(document.activeElement).toHaveAttribute('data-route-focus')
  })

  it('keeps dismissal focus when route animation frames run after the interaction', async () => {
    const frames = new Map<number, FrameRequestCallback>()
    let nextFrame = 1
    const requestFrame = vi
      .spyOn(window, 'requestAnimationFrame')
      .mockImplementation((callback) => {
        const frame = nextFrame++
        frames.set(frame, callback)
        return frame
      })
    const cancelFrame = vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((frame) => {
      frames.delete(frame)
    })
    try {
      const user = userEvent.setup()
      renderRoute('/activity#activity-library-progress', httpWith(notice(12, 3)))
      await screen.findByText(sentence)
      expect(frames.size).toBeGreaterThan(0)
      await user.click(screen.getByRole('button', { name: 'Dismiss' }))
      await waitFor(() => expect(screen.queryByText(sentence)).toBeNull())
      const heading = screen.getByRole('heading', { level: 1, name: 'Activity' }).closest('header')
      expect(heading).toHaveFocus()
      await act(async () => {
        const pending = [...frames.values()]
        frames.clear()
        for (const callback of pending) callback(0)
      })
      expect(heading).toHaveFocus()
    } finally {
      requestFrame.mockRestore()
      cancelFrame.mockRestore()
    }
  })

  it('a dismissal in the Attention rail moves focus to the Attention heading', async () => {
    const user = userEvent.setup()
    renderRoute('/library?lens=all&attention=open', httpWith(notice(12, 3)))
    const rail = await screen.findByLabelText('Attention queue')
    await within(rail).findByText(brief)
    await user.click(within(rail).getByRole('button', { name: 'Dismiss' }))
    await waitFor(() => expect(within(rail).queryByText(brief)).toBeNull())
    expect(document.activeElement).toBe(within(rail).getByRole('heading', { name: 'Attention' }))
  })

  it('a dismissal leaves focus the owner moved elsewhere while it ran', async () => {
    const user = userEvent.setup()
    const http = httpWith(notice(12, 3))
    let answer: (() => void) | undefined
    http.dismissUpgradeNotice = vi.fn(
      () => new Promise<void>((resolve) => (answer = () => resolve())),
    )
    renderRoute('/activity#activity-library-progress', http)
    await screen.findByText(sentence)
    await user.click(screen.getByRole('button', { name: 'Dismiss' }))
    const [elsewhere] = screen.getAllByRole('link')
    elsewhere?.focus()
    await act(async () => answer?.())
    await waitFor(() => expect(screen.queryByText(sentence)).toBeNull())
    expect(document.activeElement).toBe(elsewhere)
  })

  it('a dismissal in the Attention rail hides it on Activity', async () => {
    const user = userEvent.setup()
    // The read keeps answering the notice, so only the shared query can hide it.
    const http = httpWith(notice(12, 3))
    const { router, queryClient } = renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByLabelText('Attention queue')
    await within(rail).findByText(brief)
    await user.click(within(rail).getByRole('button', { name: 'Dismiss' }))
    await waitFor(() => expect(within(rail).queryByText(brief)).toBeNull())
    queryClient.setDefaultOptions({ queries: { retry: false, staleTime: Infinity } })
    await act(async () =>
      router.navigate({
        to: '/activity',
        hash: 'activity-library-progress',
        search: { eventType: 'all', rangeDays: 30, page: 1, pageSize: 25 },
      }),
    )
    expect(await screen.findByRole('heading', { level: 1, name: 'Activity' })).toBeVisible()
    expect(screen.queryByText(sentence)).toBeNull()
    expect(http.dismissUpgradeNotice).toHaveBeenCalledWith('regeneration_1')
  })
})

type Item = Notice['set_aside'][number]
const item = (kind: Item['kind'], index: number, rest: Partial<Item> = {}): Item => ({
  kind,
  connection: 'primary',
  library: 'fiction',
  item_id: `item-${String(index)}`,
  destination:
    kind === 'description_asked' ? 'description' : kind === 'cover_asked' ? 'cover' : 'authors',
  title: `Work ${String(index)}`,
  review_case_id: null,
  ...rest,
})
const setAside = (items: readonly Item[], rest: Partial<Notice> = {}): Notice => ({
  ...notice(12, 3),
  set_aside: [...items],
  set_aside_total: items.length,
  ...rest,
})
const REVISION = 'a'.repeat(64)
const sectionOf = (node: HTMLElement) => {
  const section = node.closest('section')
  if (!section) throw new Error('the notice has no section')
  return section
}
const summary = 'The upgrade set aside 4 things you had started. Each is listed below.'
const counts =
  '3 of your answers are asked again after the upgrade. Each one says why. The other 12 were kept.'

describe('what the upgrade set aside (#2155)', () => {
  const everything = setAside(
    [
      item('resume_closed', 1, { review_case_id: 'case-1' }),
      item('description_asked', 2, { title: null }),
      item('cover_asked', 3),
    ],
    {
      policy_check_settled: true,
      reviewer_requests: 2,
      writes_kept_for_readback: 2,
      added_destinations: ['explicit'],
      changed_options: ['genres_add_tidies'],
    },
  )
  const fullHttp = () => {
    const http = httpWith(everything)
    http.getRestorePoint = vi.fn(async () => ({ revision: REVISION, deletes_at: null }))
    http.getActivityConsent = vi.fn(async () =>
      consentOf(
        activity({
          lapsed_consents: [
            { connection: 'primary', library: 'fiction', reason: 'policy_changed' },
          ],
        }),
      ),
    )
    return http
  }

  it('lists each group with its works on Activity, then the other lines', async () => {
    renderRoute('/activity#activity-library-progress', fullHttp())
    const lead = await screen.findByText(`${summary} ${counts}`)
    const section = sectionOf(lead)
    // The restore point is read beside the notice. A lapsed permission is
    // Activity's to say, not the notice's: no upgrade lapses one (#2184).
    await waitFor(() => expect(section).toHaveTextContent('A copy of the database'))
    expect(section).not.toHaveTextContent('Write permission for fiction')
    expect(
      [...section.querySelectorAll(':scope > div:first-child p')].map((p) => p.textContent),
    ).toEqual([
      `${summary} ${counts}`,
      'Resume automatic handling was closed for these fields, and each is asked again:',
      'Descriptions you chose before 0.40.0 that were not yet in Audiobookshelf are asked again:',
      'Originals you put back and larger copies of the current cover that were not yet written are asked again:',
      tidies,
      'Audiobookshelf may have received 2 changes just before the upgrade. Each is checked there, and Activity shows what was found. ' +
        'A policy change that was still checking works was stopped. It reads as finished with failures. ' +
        'Since the upgrade, the reviewer has been asked 2 questions it had not answered before. ' +
        'Mechanical Librarian now also writes the explicit content in each library with write permission. ' +
        'A copy of the database from before the latest upgrade is kept. Delete it in Settings once you are satisfied.',
    ])
    expect([...section.querySelectorAll('li')].map((li) => li.textContent)).toEqual([
      'Work 1, Authors',
      'Description of a work in fiction',
      'Work 3, Cover',
    ])
    // A work with a case links to the field asked again in Library, as
    // Attention does, the whole line its name; one preparation has not
    // reached does not.
    const first = within(section).getByRole('link', { name: 'Work 1, Authors' })
    expect(first).toHaveAttribute('href', '/library?lens=all&preview=case-1&field=authors')
    expect(first.closest('li')?.textContent).toBe(first.textContent)
    expect(within(section).queryByRole('link', { name: /^Work 3/ })).toBeNull()
    expect(within(section).getByRole('link', { name: 'Delete it in Settings' })).toHaveAttribute(
      'href',
      '/settings?group=access',
    )
    // Tidy and add's paragraph links to where Fill only is chosen (#1347).
    expect(within(section).getByRole('link', { name: 'Policy' })).toHaveAttribute(
      'href',
      '/policy?section=curation',
    )
  })

  it.each([
    [
      [] as Notice['added_destinations'],
      'The upgrade set aside 4 things you had started. Activity lists them.',
    ],
    [
      ['explicit'] as Notice['added_destinations'],
      'Mechanical Librarian now also writes the explicit content in each library with write permission.',
    ],
  ])('says one sentence in the Attention rail, the added fields %o first', async (added, said) => {
    const http = fullHttp()
    http.getUpgradeNotice = vi.fn(async () => view({ ...everything, added_destinations: added }))
    renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByLabelText('Attention queue')
    const text = await within(rail).findByText(said)
    const section = sectionOf(text)
    expect(section.querySelectorAll('p')).toHaveLength(1)
    expect(section.querySelectorAll('li')).toHaveLength(0)
  })

  it('shows five works of a group until the owner asks for all of them', async () => {
    const user = userEvent.setup()
    const items = Array.from({ length: 7 }, (_, index) => item('cover_asked', index + 1))
    renderRoute('/activity#activity-library-progress', httpWith(setAside(items)))
    const button = await screen.findByRole('button', { name: 'Show all 7' })
    const section = sectionOf(button)
    expect(section.querySelectorAll('li')).toHaveLength(5)
    await user.click(button)
    expect(section.querySelectorAll('li')).toHaveLength(7)
    expect(within(section).queryByRole('button', { name: 'Show all 7' })).toBeNull()
    // The button goes, so focus moves to the first work it revealed.
    await waitFor(() => expect(section.querySelectorAll('li')[5]).toHaveFocus())
  })

  it('moves focus to the first revealed link, so the revealed works follow it', async () => {
    const user = userEvent.setup()
    const items = Array.from({ length: 7 }, (_, index) =>
      item('resume_closed', index + 1, { review_case_id: `case-${String(index + 1)}` }),
    )
    renderRoute('/activity#activity-library-progress', httpWith(setAside(items)))
    await user.click(await screen.findByRole('button', { name: 'Show all 7' }))
    const sixth = screen.getByRole('link', { name: /^Work 6, / })
    await waitFor(() => expect(sixth).toHaveFocus())
    await user.tab()
    expect(screen.getByRole('link', { name: /^Work 7, / })).toHaveFocus()
  })

  it('links an untitled work with a case to its field, with the untitled words', async () => {
    renderRoute(
      '/activity#activity-library-progress',
      httpWith(
        setAside([
          item('description_asked', 2, { title: null, review_case_id: 'case-2' }),
          item('cover_asked', 3, { title: null }),
        ]),
      ),
    )
    const link = await screen.findByRole('link', { name: 'Description of a work in fiction' })
    expect(link).toHaveAttribute('href', '/library?lens=all&preview=case-2&field=description')
    // With no case it stays plain text.
    expect(screen.getByText('Cover of a work in fiction').closest('a')).toBeNull()
  })

  it('shows all of a 5,000-work list when asked, the last work included', async () => {
    const user = userEvent.setup()
    const items = Array.from({ length: 5_000 }, (_, index) =>
      item('cover_asked', index + 1, { review_case_id: `case-${String(index + 1)}` }),
    )
    renderRoute('/activity#activity-library-progress', httpWith(setAside(items)))
    const button = await screen.findByRole('button', { name: 'Show all 5,000' })
    const section = sectionOf(button)
    await user.click(button)
    expect(section.querySelectorAll('li')).toHaveLength(5_000)
    expect(within(section).getByRole('link', { name: /^Work 5000, / })).toBeVisible()
  }, 30_000)

  it('counts in Show all the works it will show, never the run total', async () => {
    const items = Array.from({ length: 7 }, (_, index) => item('cover_asked', index + 1))
    renderRoute(
      '/activity#activity-library-progress',
      httpWith(setAside(items, { set_aside_total: 1_200 })),
    )
    expect(await screen.findByRole('button', { name: 'Show all 7' })).toBeVisible()
  })

  it.each([
    [0, null],
    [1, 'Since the upgrade, the reviewer has been asked 1 question it had not answered before.'],
    [
      1_234,
      'Since the upgrade, the reviewer has been asked 1,234 questions it had not answered before.',
    ],
  ])('says the reviewer line for %i questions only when there are some', async (asked, line) => {
    const text = await noticeText({ ...notice(0, 0), reviewer_requests: asked })
    expect(text).toBe(line)
  })

  it.each([
    [0, null],
    [
      1,
      'Audiobookshelf may have received 1 change just before the upgrade. It is checked there, and Activity shows what was found.',
    ],
    [
      1_234,
      'Audiobookshelf may have received 1,234 changes just before the upgrade. Each is checked there, and Activity shows what was found.',
    ],
  ])('says the writes read back for %i only when there are some (#2200)', async (writes, line) => {
    const text = await noticeText({ ...notice(0, 0), writes_kept_for_readback: writes })
    expect(text).toBe(line)
  })

  it('says the writes read back first in the tail, and never in the Attention rail', async () => {
    const readBack =
      'Audiobookshelf may have received 1 change just before the upgrade. It is checked there, and Activity shows what was found.'
    const reviewer =
      'Since the upgrade, the reviewer has been asked 1 question it had not answered before.'
    const both = { ...notice(0, 0), writes_kept_for_readback: 1, reviewer_requests: 1 }
    expect(await noticeText(both)).toBe(`${readBack} ${reviewer}`)
    expect(await noticeText(both, undefined, true)).toBe(reviewer)
    // The writes alone are a notice in Activity, and none in the rail.
    expect(
      await noticeText({ ...notice(0, 0), writes_kept_for_readback: 1 }, undefined, true),
    ).toBe(null)
  })

  it('says the restore point while one is kept, and reads it only while a notice shows', async () => {
    const kept = httpWith(notice(0, 0))
    kept.getRestorePoint = vi.fn(async () => ({ revision: REVISION, deletes_at: null }))
    renderRoute('/activity#activity-library-progress', kept)
    expect(
      await screen.findByText('A copy of the database from before the latest upgrade is kept.', {
        exact: false,
      }),
    ).toBeVisible()
    const none = httpWith(null)
    none.getRestorePoint = vi.fn(async () => ({ revision: REVISION, deletes_at: null }))
    none.getActivityConsent = vi.fn(none.getActivityConsent)
    const { queryClient } = renderNotice(none)
    await waitFor(() =>
      expect(queryClient.getQueryState(['upgrade-notice'])?.status).toBe('success'),
    )
    await act(async () => new Promise((resolve) => setTimeout(resolve, 0)))
    expect(none.getRestorePoint).not.toHaveBeenCalled()
    expect(none.getActivityConsent).not.toHaveBeenCalled()
  })

  it.each([
    [
      notice(12, 3),
      '3 of your answers are asked again after the upgrade. Each one says why. The other 12 were kept.',
    ],
    [notice(0, 0), null],
  ])(
    "says no restore point when it no longer holds this upgrade's copy (#2195)",
    async (current, text) => {
      const http = httpWith({ ...current, restore_point_kept: false })
      http.getRestorePoint = vi.fn(async () => ({ revision: REVISION, deletes_at: null }))
      const { container, queryClient } = renderNotice(http)
      await waitFor(() =>
        expect(queryClient.getQueryState(['upgrade-notice'])?.status).toBe('success'),
      )
      await act(async () => new Promise((resolve) => setTimeout(resolve, 0)))
      const paragraphs = [
        ...container.querySelectorAll('.cm-upgrade-notice > div:first-child > p'),
      ].map((paragraph) => paragraph.textContent)
      expect(paragraphs.length ? paragraphs.join(' ') : null).toBe(text)
      expect(container.textContent).not.toContain('A copy of the database')
      expect(http.getRestorePoint).not.toHaveBeenCalled()
    },
  )

  describe('the day the restore point is deleted (#2187)', () => {
    // 1 March 2026 at noon UTC; only Date is faked, so reads still settle.
    const now = new Date(Date.UTC(2026, 2, 1, 12))
    const at = (year: number, month: number, day: number) =>
      Date.UTC(year, month - 1, day, 12) / 1000
    const keeping = (deletesAt: number | null) => {
      const http = httpWith(notice(0, 0))
      http.getRestorePoint = vi.fn(async () => ({ revision: REVISION, deletes_at: deletesAt }))
      return http
    }
    // Settings' day, from the same formatter. Its spaces are no-break; Testing
    // Library's text match reads them as spaces, so only `noBreak` keeps them.
    const kept = (deletesAt: number, noBreak = true) => {
      const day = formatDate(deletesAt, new Date())
      return `A copy of the database from before the latest upgrade is kept until ${noBreak ? day.replaceAll(' ', '\u00a0') : day}.`
    }
    beforeEach(() => {
      vi.useFakeTimers({ toFake: ['Date'], now })
    })
    afterEach(() => {
      vi.useRealTimers()
    })

    it.each([
      ['this year', at(2026, 6, 15), false],
      ['next year', at(2027, 1, 12), true],
    ])('says the day on Activity, %s, on one line', async (_, deletesAt, withYear) => {
      expect(formatDate(deletesAt, new Date()).includes(String(withYear ? 2027 : 2026))).toBe(
        withYear,
      )
      renderRoute('/activity#activity-library-progress', keeping(deletesAt))
      const line = await screen.findByText(kept(deletesAt, false), { exact: false })
      expect(line.textContent).toBe(
        `${kept(deletesAt)} Delete it in Settings once you are satisfied.`,
      )
      expect(within(line).getByRole('link', { name: 'Delete it in Settings' })).toHaveAttribute(
        'href',
        '/settings?group=access',
      )
    })

    it('says the day as the first sentence in the Attention rail', async () => {
      const http = keeping(at(2026, 6, 15))
      const { container } = renderNotice(http, false, true)
      await waitFor(() =>
        expect(container.querySelector('.cm-upgrade-notice p')?.textContent).toBe(
          kept(at(2026, 6, 15)),
        ),
      )
    })

    it.each([
      ['no day is known', null],
      ['the day has passed', at(2026, 2, 1)],
      ['the day has come', now.getTime() / 1000],
    ])('says it is kept, with no day, when %s', async (_, deletesAt) => {
      renderRoute('/activity#activity-library-progress', keeping(deletesAt))
      const line = await screen.findByText(
        'A copy of the database from before the latest upgrade is kept.',
        { exact: false },
      )
      expect(line.textContent).toBe(
        'A copy of the database from before the latest upgrade is kept. Delete it in Settings once you are satisfied.',
      )
    })

    it('drops the day once it passes while the notice stays open', async () => {
      const http = keeping(now.getTime() / 1000 + 1)
      const { container } = renderNotice(http, false, true)
      const first = () => container.querySelector('.cm-upgrade-notice p')?.textContent
      await waitFor(() => expect(first()).toMatch(/kept until/u))
      vi.setSystemTime(now.getTime() + 2000)
      await waitFor(
        () =>
          expect(first()).toBe('A copy of the database from before the latest upgrade is kept.'),
        { timeout: 5000 },
      )
      expect(http.getRestorePoint).toHaveBeenCalledTimes(1)
    })
  })

  it('counts one thing set aside in the singular', async () => {
    expect(
      await noticeText(setAside([], { ...notice(0, 0), policy_check_settled: true }), true, true),
    ).toBe('The upgrade set aside 1 thing you had started. Activity lists it.')
  })
})

describe('what the upgrade reset (#2156)', () => {
  const shelf = 'the test shelf and its labels'
  const notes = 'notes you made on test items'
  const resetting = (reset: string[], rest: Partial<Notice> = {}): Notice => ({
    ...notice(0, 0),
    restore_point_kept: false,
    reset,
    ...rest,
  })
  const settled = async (current: Notice, brief = false) => {
    const rendered = renderNotice(httpWith(current), undefined, brief)
    await waitFor(() =>
      expect(rendered.queryClient.getQueryState(['upgrade-notice'])?.status).toBe('success'),
    )
    await act(async () => new Promise((resolve) => setTimeout(resolve, 0)))
    return rendered.container
  }

  it('lists the words on Activity under its lead, first, as a list', async () => {
    const container = await settled(
      resetting([shelf, notes], {
        ...setAside([item('cover_asked', 1)]),
        restore_point_kept: false,
        reset: [shelf, notes],
      }),
    )
    const first = container.querySelector('.cm-upgrade-notice > div:first-child')
    if (!first) throw new Error('no notice')
    const reset = first.firstElementChild
    expect(reset).toHaveClass('cm-upgrade-notice-group')
    expect(reset?.querySelector('p')?.textContent).toBe('The upgrade reset:')
    expect([...(reset?.querySelectorAll('li') ?? [])].map((li) => li.textContent)).toEqual([
      shelf,
      notes,
    ])
    // The words are a list, never a sentence that joins them.
    expect(first.textContent).not.toContain(`${shelf} and ${notes}`)
    expect(reset?.nextElementSibling?.textContent).toBe(
      'The upgrade set aside 1 thing you had started. It is listed below. ' + counts,
    )
  })

  it('is said when it is all the notice has to say', async () => {
    expect(await noticeText(resetting([]))).toBeNull()
    const container = await settled(resetting([shelf]))
    expect(container.querySelectorAll('li')).toHaveLength(1)
    expect(container).toHaveTextContent(`The upgrade reset:${shelf}`)
    expect(screen.getByRole('button', { name: 'Dismiss' })).toBeInTheDocument()
  })

  it.each([
    [resetting([shelf]), 'The upgrade reset 1 thing. Activity lists it.'],
    [resetting([shelf, notes]), 'The upgrade reset 2 things. Activity lists them.'],
    [
      setAside([item('cover_asked', 1)], { reset: [shelf, notes] }),
      'The upgrade reset 2 things. Activity lists them.',
    ],
    [
      resetting([shelf], { added_destinations: ['narrators'] }),
      'Mechanical Librarian now also writes the narrators in each library with write permission.',
    ],
  ])('says one sentence of %o in the Attention rail: %s', async (current, said) => {
    expect(await noticeText(current, undefined, true)).toBe(said)
    const container = await settled(current, true)
    expect(container.querySelectorAll('li')).toHaveLength(0)
  })
})

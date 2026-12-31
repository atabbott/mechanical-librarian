import { hasBackgroundDebt } from '../src/queryWork'
import { QueryClient, QueryClientProvider, QueryObserver } from '@tanstack/react-query'
import { RouterProvider, createMemoryHistory } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeAll, describe, expect, it, onTestFinished, vi } from 'vitest'

import {
  ApiError,
  BuildMismatchError,
  CsrfRenewedError,
  SessionExpiredError,
  UncertainMutationError,
} from '../src/api/http'
import type { LibraryView, PreparationView, ReviewHttp, ScanState } from '../src/api/http'
import type { LiveStreamState, LiveUpdate, LiveUpdateStream } from '../src/liveUpdates'
import { coalesceMilliseconds } from '../src/liveInvalidation'
import { RoutePending } from '../src/components/RouteStates'
import { formatWhen } from '../src/dates'
import { createApplicationRouter, preparationQuery } from '../src/router'
import {
  createHttp,
  createLiveStream,
  idlePreparation,
  library,
  renderRoute,
  wholeText,
  loadRouteModules,
} from './fixtures'

beforeAll(loadRouteModules)

const reducedMotion = () => ({
  matches: true,
  media: '(prefers-reduced-motion: reduce)',
  onchange: null,
  addEventListener: vi.fn(),
  removeEventListener: vi.fn(),
  addListener: vi.fn(),
  removeListener: vi.fn(),
  dispatchEvent: vi.fn(() => true),
})

afterEach(() => vi.unstubAllGlobals())

it('keeps initial collection requests during shell resync and confirms with one follow-up', async () => {
  const reads: { resolve: (value: LibraryView) => void; signal: AbortSignal | undefined }[] = []
  const http = createHttp()
  http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(
    (_search, signal) =>
      new Promise((resolve) => {
        reads.push({ resolve, signal })
      }),
  )
  const updates = createLiveStream()
  renderRoute('/library?lens=all', http, updates)
  expect(await screen.findByRole('heading', { name: 'Works' })).toBeVisible()
  expect(screen.getByText('Loading works…')).toBeVisible()
  await act(async () => {
    updates.announce({ sequence: 0, subject: null, topic: 'resync' })
    await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
  })
  expect(reads).toHaveLength(1)
  expect(reads[0]?.signal?.aborted).toBe(false)
  await act(async () => reads[0]?.resolve(library))
  await waitFor(() => expect(reads).toHaveLength(2))
  expect(screen.queryByText('Loading works…')).toBeNull()
  await act(async () => reads[1]?.resolve(library))
  expect(http.getLibrary).toHaveBeenCalledTimes(2)
})

describe('Application shell', () => {
  it('mounts navigation and selected detail independently of a pending collection and cancels it on departure', async () => {
    let librarySignal: AbortSignal | undefined
    const http: ReviewHttp = {
      ...createHttp(),
      getAttention: vi.fn(async () => ({
        total: 1,
        items: [
          {
            id: 'case-1',
            destination: 'title' as const,
            title: 'A Book',
            authors: [],
            library: 'Books',
            mediaKind: 'epub' as const,
            classificationReason: 'Title needs a decision',
            notices: [],
            provenance: [],
            workAttentionCount: 1,
          },
        ],
      })),
      getLibrary: vi.fn<ReviewHttp['getLibrary']>((_search, signal) => {
        librarySignal = signal
        return new Promise((_resolve, reject) => {
          signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
        })
      }),
    }
    const { router } = renderRoute('/library?lens=all&preview=case-1&field=title', http)
    expect(await screen.findByRole('link', { name: 'Policy' })).toBeVisible()
    expect(await screen.findByText('Loading works…')).toBeVisible()
    expect(
      await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
    ).toBeVisible()
    expect(http.getPreparation).toHaveBeenCalled()
    expect(http.getAttention).toHaveBeenCalled()
    expect(http.getCaseDetail).toHaveBeenCalledWith('case-1', expect.any(AbortSignal), 'foreground')
    // A count whose source has not resolved is never shown as zero (#1284).
    expect(screen.queryByText(/^0 works?$/u)).toBeNull()
    expect(screen.queryByText(/^No works yet\./u)).toBeNull()
    await act(async () => {
      await router.navigate({ to: '/policy', search: { section: 'identity' } })
    })
    await waitFor(() => expect(librarySignal?.aborted).toBe(true))
    expect(http.getPolicyState).toHaveBeenCalled()
    expect(http.getPreviewPosture).toHaveBeenCalled()
    expect(http.getAutomaticSafety).toHaveBeenCalled()
  })

  it('marks Library current on review routes and with the attention rail open', async () => {
    for (const [entry, current] of [
      ['/library?lens=all', 'Library'],
      ['/review/case-1', 'Library'],
      ['/library?lens=all&attention=open', 'Library'],
      ['/policy?section=identity', 'Policy'],
    ] as const) {
      renderRoute(entry)
      const nav = await screen.findByRole('navigation', { name: 'Primary workspace' })
      await waitFor(() =>
        expect(within(nav).getByRole('link', { name: current })).toHaveAttribute(
          'aria-current',
          'page',
        ),
      )
      const others = within(nav)
        .getAllByRole('link')
        .filter((link) => link.textContent !== current)
      for (const link of others) expect(link).not.toHaveAttribute('aria-current')
      // The brand link also leads to Library, but only the nav link is the
      // current page, so the shell names one current link (#1488).
      const masthead = nav.closest('header')
      expect(masthead?.querySelectorAll('[aria-current="page"]')).toHaveLength(1)
      expect(screen.getByRole('link', { name: 'Mechanical Librarian' })).not.toHaveAttribute(
        'aria-current',
      )
      cleanup()
    }
  })

  it('routes only the shell destinations, with a review inside Library', async () => {
    const { router } = renderRoute('/library?lens=all')
    const nav = await screen.findByRole('navigation', { name: 'Primary workspace' })
    const destinations = within(nav)
      .getAllByRole('link')
      .map((link) => new URL(link.getAttribute('href') ?? '', 'http://shell.test').pathname)
    const routed = Object.keys(router.routesByPath).filter(
      (path) => path !== '/' && !path.startsWith('/review/'),
    )
    expect([...routed].sort()).toEqual([...destinations].sort())
    expect(routed).not.toContain('/attention')
  })

  it('hands the setup run into the selectable Library preparation summary', async () => {
    vi.stubGlobal('matchMedia', vi.fn(reducedMotion))
    HTMLElement.prototype.scrollIntoView = vi.fn()
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async (): Promise<PreparationView> => ({
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: true,
        actionable: false,
        paused: false,
        first_boot: true,
        first_boot_complete: false,
        first_boot_works: null,
        presentation: {
          run_id: `preparation_run_${'a'.repeat(64)}`,
          state: 'running',
          triggers: [
            {
              trigger: 'initial_setup',
              accepted_count: 1,
              first_accepted_at: 100,
              last_accepted_at: 100,
            },
          ],
          passage: {
            read: 7,
            searches_finished: 4,
            compared: 2,
            checked: 1,
            ready: 1,
            failed: 0,
          },
          active_books: [{ name: 'A Book', stage: 'Comparing sources' }],
          active_overflow: 0,
          recent_completions: [],
          throughput_per_minute: 1,
          started_at: 100,
          updated_at: 101,
          completed_at: null,
          total: 7,
          dismissible: false,
          now: {
            ready: 1,
            recorded: 0,
            not_matched: 0,
            failed: 0,
            in_progress: 6,
            scan_ids: ['scan-1'],
          },
        },
        libraries: [
          {
            stages: [],
            blocked: 0,
            recorded: 0,
            not_matched: 0,
            checked: 1,
            connection: 'primary',
            library: 'Books',
            library_id: 'books',
            ready: 1,
            rescan_requested: false,
            discovery_failure: null,
            next_scan_at: null,
            scan_id: 'scan-1',
            state: 'processing',
            total: 7,
          },
        ],
      })),
    }
    renderRoute('/library?lens=all', http)

    const summary = await screen.findByRole('button', {
      name: /^Preparing libraries\s*(This run|Reconnecting)/u,
    })
    expect(summary).toBeVisible()
    expect(screen.getByText(wholeText('This run: 1 ready to browse · 1 active'))).toBeVisible()
    fireEvent.click(summary)
    expect(await screen.findByRole('heading', { name: 'Now preparing' })).toBeVisible()
    expect(
      screen.getByText('Prepared works can be reviewed while the rest of the run finishes.'),
    ).toBeVisible()
  })

  it('shows terminal preparation outcomes in the same Library state model', async () => {
    vi.stubGlobal('matchMedia', vi.fn(reducedMotion))
    HTMLElement.prototype.scrollIntoView = vi.fn()
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async (): Promise<PreparationView> => ({
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: false,
        actionable: true,
        paused: false,
        first_boot: true,
        first_boot_complete: true,
        first_boot_works: 7,
        presentation: {
          run_id: `preparation_run_${'b'.repeat(64)}`,
          state: 'completed_with_failures',
          triggers: [
            {
              trigger: 'initial_setup',
              accepted_count: 1,
              first_accepted_at: 100,
              last_accepted_at: 100,
            },
          ],
          passage: {
            read: 7,
            searches_finished: 7,
            compared: 7,
            checked: 7,
            ready: 5,
            failed: 2,
          },
          active_books: [],
          active_overflow: 0,
          recent_completions: [{ name: 'Unfinished work', outcome: 'failed', completed_at: 101 }],
          throughput_per_minute: 7,
          started_at: 100,
          updated_at: 101,
          completed_at: 101,
          total: 7,
          dismissible: true,
          now: {
            ready: 5,
            recorded: 0,
            not_matched: 0,
            failed: 2,
            in_progress: 0,
            scan_ids: ['scan-1'],
          },
        },
        libraries: [
          {
            blocked: 2,
            recorded: 0,
            not_matched: 0,
            checked: 7,
            connection: 'primary',
            library: 'Books',
            library_id: 'books',
            ready: 5,
            rescan_requested: false,
            discovery_failure: null,
            next_scan_at: null,
            scan_id: 'scan-1',
            state: 'completed_with_failures',
            stages: [
              { stage: 'queued', count: 0 },
              { stage: 'extracting', count: 0 },
              { stage: 'ready', count: 5 },
              { stage: 'failed', count: 2 },
            ],
            total: 7,
          },
        ],
      })),
    }
    renderRoute('/library?lens=all', http)

    const summary = await screen.findByRole('button', {
      name: /Preparation completed with failures/u,
    })
    fireEvent.click(summary)
    expect(await screen.findByText('Preparation completed with failures')).toBeVisible()
    expect(screen.getByText('Unfinished work')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Dismiss preparation' })).toBeVisible()

    fireEvent.click(screen.getByRole('button', { name: 'Preparation needs you' }))
    expect(await screen.findByText('Complete · some works could not finish')).toBeVisible()
    // The popover counts works; the stage buckets stay in the Library panel (#1494).
    expect(screen.getByText('7 of 7 works checked')).toBeVisible()
    expect(document.querySelector('.preparation-stages')).toBeNull()
    expect(screen.queryByText('Not started')).toBeNull()
    expect(screen.queryByText('Reading your files')).toBeNull()
  })

  it('states the run line and each library in one vocabulary and marks a library outside the run', async () => {
    vi.stubGlobal('matchMedia', vi.fn(reducedMotion))
    HTMLElement.prototype.scrollIntoView = vi.fn()
    const library = (
      name: string,
      scanId: string | null,
      state: ScanState,
      [ready, recorded, blocked, notMatched = 0]: readonly [number, number, number, number?],
    ) => ({
      blocked,
      recorded,
      not_matched: notMatched,
      checked: ready + recorded + notMatched + blocked,
      connection: 'primary',
      library: name,
      library_id: name.toLowerCase(),
      ready,
      rescan_requested: false,
      discovery_failure: null,
      next_scan_at: null,
      scan_id: scanId,
      state,
      total: ready + recorded + notMatched + blocked,
      // The buckets partition the scan by the same predicates as its counts.
      stages: [
        { stage: 'ready' as const, count: ready },
        { stage: 'recorded' as const, count: recorded },
        { stage: 'not_matched' as const, count: notMatched },
        { stage: 'failed' as const, count: blocked },
      ],
    })
    const view = (
      presentation: NonNullable<PreparationView['presentation']> | null,
    ): PreparationView => ({
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: false,
      actionable: true,
      paused: false,
      presentation,
      libraries: [
        library('Books', 'scan-books', 'completed_with_failures', [1, 0, 2, 1]),
        library('Audiobooks', 'scan-audio', 'completed', [0, 1, 0]),
        // Never scanned: no figures to differ, so nothing to mark.
        library('Magazines', null, 'idle', [0, 0, 0]),
      ],
    })
    // Each work first finished as prepared or failed (2 and 1); one prepared
    // work failed since, so the run now holds 1 ready and 2 failures (#1366).
    const presentation = {
      run_id: `preparation_run_${'c'.repeat(64)}`,
      state: 'completed_with_failures' as const,
      triggers: [
        {
          trigger: 'manual_scan' as const,
          accepted_count: 1,
          first_accepted_at: 100,
          last_accepted_at: 100,
        },
      ],
      passage: { read: 3, searches_finished: 3, compared: 3, checked: 3, ready: 2, failed: 1 },
      active_books: [],
      active_overflow: 0,
      recent_completions: [{ name: 'First finish', outcome: 'ready' as const, completed_at: 101 }],
      throughput_per_minute: 0,
      started_at: 100,
      updated_at: 101,
      completed_at: 101,
      total: 3,
      dismissible: true,
      now: {
        ready: 1,
        recorded: 0,
        not_matched: 1,
        failed: 2,
        in_progress: 0,
        scan_ids: ['scan-books'],
      },
    }
    let current: PreparationView = view(presentation)
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => current),
    }
    const { queryClient } = renderRoute('/library?lens=all', http)

    const summary = await screen.findByRole('button', {
      name: /Preparation completed with failures/u,
    })
    // A work no provider matched is its own count, beside the recorded one
    // and omitted the same way at zero (#1407).
    const runLine = '1 ready to browse · 1 not matched · 2 could not finish'
    expect(within(summary).getByText(wholeText(`This run: ${runLine}`))).toBeVisible()
    // An empty count other than ready is left out rather than stated as zero
    // (#641), and each number and its first word are one inline unit with an
    // ordinary space, so they move to the next line together and break only
    // when wider than a line (#1013, #1366).
    const summaryText = within(summary).getByText(wholeText(`This run: ${runLine}`))
    expect(
      [...summaryText.querySelectorAll(':scope > .count-pair')].map((node) => node.textContent),
    ).toEqual(['1 ready', '1 not', '2 could'])
    expect(summaryText.textContent).toBe(`This run: ${runLine}`)
    fireEvent.click(summary)
    expect(
      await screen.findByText(wholeText(`Finished ${formatWhen(101, new Date())}`), {
        selector: '.preparation-run-state',
      }),
    ).toBeVisible()
    // The latched first finishes survive only as Prepared history.
    expect(screen.queryByRole('progressbar', { name: /^Prepared/u })).toBeNull()
    expect(
      screen.getByText('Prepared', { selector: '.preparation-completions small' }),
    ).toBeVisible()

    fireEvent.click(screen.getByRole('button', { name: 'Preparation needs you' }))
    const books = (await screen.findByText('Books', { selector: 'strong' })).closest('article')
    const audiobooks = screen.getByText('Audiobooks', { selector: 'strong' }).closest('article')
    const magazines = screen.getByText('Magazines', { selector: 'strong' }).closest('article')
    if (!books || !audiobooks || !magazines) throw new Error('each library has its own row')
    // Each row counts works checked; the split stays in the run line (#1494).
    expect(within(books).getByText('Complete · some works could not finish')).toBeVisible()
    expect(within(books).getByText('4 of 4 works checked')).toBeVisible()
    expect(books.querySelector('.preparation-stages')).toBeNull()
    expect(within(audiobooks).getByText('Complete · not in this run')).toBeVisible()
    expect(within(audiobooks).getByText('1 of 1 works checked')).toBeVisible()
    expect(audiobooks.querySelector('.preparation-stages')).toBeNull()
    expect(within(magazines).getByText('Not scanned yet')).toBeVisible()

    // Figures not yet known read as an ellipsis, and nothing is marked.
    current = view({ ...presentation, now: null })
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['review-preparation'] })
    })
    expect(
      await within(summary).findByText(
        wholeText(
          'This run: … ready to browse · … recorded, nothing to decide · … not matched · … could not finish',
        ),
      ),
    ).toBeVisible()
    expect(within(audiobooks).getByText('Complete')).toBeVisible()
    expect(screen.queryByText(/not in this run/u)).toBeNull()
  })

  it('refreshes active projections when passive preparation progress changes', async () => {
    vi.useFakeTimers()
    try {
      let checked = 0
      const http: ReviewHttp = {
        ...createHttp(),
        getPreparation: vi.fn(async (): Promise<PreparationView> => ({
          ...idlePreparation,
          schema_version: 'review-preparation-v3',
          recovery_required: false,
          active: true,
          actionable: false,
          paused: false,
          libraries: [
            {
              stages: [],
              blocked: 0,
              recorded: 0,
              not_matched: 0,
              checked: checked++,
              connection: 'primary',
              library: 'Books',
              library_id: 'books',
              ready: 0,
              rescan_requested: false,
              discovery_failure: null,
              next_scan_at: null,
              scan_id: 'scan-1',
              state: 'discovering',
              total: 2,
            },
          ],
        })),
      }
      const { queryClient } = renderRoute('/library?lens=all', http)
      const invalidations = vi.spyOn(queryClient, 'invalidateQueries')
      await vi.waitFor(() => expect(http.getPreparation).toHaveBeenCalledOnce())

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_600)
      })

      await vi.waitFor(() =>
        expect(invalidations).toHaveBeenCalledWith({ queryKey: ['library'], refetchType: 'none' }),
      )
      expect(invalidations).toHaveBeenCalledWith({ queryKey: ['attention'], refetchType: 'none' })
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps ready books usable while a runtime stop requires an ordinary service restart', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async (): Promise<PreparationView> => ({
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: true,
        active: true,
        actionable: true,
        paused: false,
        libraries: [
          {
            stages: [],
            blocked: 1,
            recorded: 0,
            not_matched: 0,
            checked: 2,
            connection: 'primary',
            library: 'Books',
            library_id: 'books',
            ready: 1,
            rescan_requested: false,
            discovery_failure: null,
            next_scan_at: null,
            scan_id: 'scan-1',
            state: 'completed_with_failures',
            total: 4,
          },
        ],
      })),
    }
    renderRoute('/library?lens=all', http)
    const trigger = await screen.findByRole('button', { name: 'Preparation stopped' })
    await user.click(trigger)
    expect(screen.getByRole('heading', { name: 'Preparation stopped' })).toBeVisible()
    expect(screen.getByText(/Restart Mechanical Librarian/)).toBeVisible()
    expect(screen.getByText('2 of 4 works checked')).toBeVisible()
    for (const name of ['Scan now', 'Retry', 'Pause']) {
      const control = screen.getByRole('button', { name })
      expect(control).toHaveAttribute('aria-disabled', 'true')
      await user.click(control)
    }
    expect(screen.queryByText('Preparing libraries')).toBeNull()
    screen.getByRole('button', { name: 'Close' }).focus()
    await user.keyboard('{Escape}')
    expect(trigger).toHaveFocus()
    expect(screen.getByRole('link', { name: 'Library' })).toBeVisible()
    expect(http.preparationAction).not.toHaveBeenCalled()
  })

  it('returns focus to the preparation trigger when its activity panel closes', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async (): Promise<PreparationView> => ({
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: true,
        actionable: false,
        paused: false,
        libraries: [
          {
            stages: [],
            blocked: 0,
            recorded: 0,
            not_matched: 0,
            checked: 1,
            connection: 'primary',
            library: 'Books',
            library_id: 'books',
            ready: 0,
            rescan_requested: false,
            discovery_failure: null,
            next_scan_at: null,
            scan_id: 'scan-1',
            state: 'discovering',
            total: 2,
          },
        ],
      })),
    }
    renderRoute('/library?lens=all', http)

    const trigger = await screen.findByRole('button', { name: 'Preparing libraries' })
    await user.click(trigger)
    // A state reads in the owner's words, never as the store's identifier; the
    // transport refuses a state the label table does not name (#1286).
    expect(screen.getByText('Finding works')).toBeVisible()
    expect(screen.getByText('1 of 2 works checked')).toBeVisible()
    expect(screen.queryByText(/ready to browse/u)).toBeNull()
    expect(
      screen.getByText(
        'Works that could not finish are tried again after an hour, then less often. Scan now tries them at once.',
      ),
    ).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(trigger).toHaveFocus())

    await user.click(trigger)
    const scan = await screen.findByRole('button', { name: 'Scan now' })
    scan.focus()
    await user.keyboard('{Escape}')
    await waitFor(() => expect(trigger).toHaveFocus())
    expect(screen.queryByRole('heading', { name: 'Background activity' })).toBeNull()

    // Escape from the trigger itself closes too, and returns nothing anywhere
    // else: focus was already where it belongs.
    await user.click(trigger)
    trigger.focus()
    await user.keyboard('{Escape}')
    await waitFor(() => expect(trigger).toHaveFocus())
    expect(screen.queryByRole('heading', { name: 'Background activity' })).toBeNull()
  })

  it.each(['/library?lens=all', '/settings?group=connection'])(
    'hands focus to the Settings route when the popover key link is followed from %s (#1494 R4)',
    async (start) => {
      const user = userEvent.setup()
      const { view: settingsView } = await import('./settingsFixtures')
      const http: ReviewHttp = {
        ...createHttp(),
        getSettings: vi.fn(async () => settingsView()),
        getPreparation: vi.fn(async (): Promise<PreparationView> => ({
          ...idlePreparation,
          libraries: [
            {
              stages: [],
              blocked: 0,
              recorded: 0,
              not_matched: 0,
              checked: 2,
              connection: 'primary',
              library: 'Books',
              library_id: 'books',
              ready: 2,
              rescan_requested: false,
              discovery_failure: null,
              next_scan_at: null,
              scan_id: null,
              state: 'completed',
              total: 2,
            },
          ],
          provider_throttling: {
            generation: 1,
            retry: 'available',
            entries: [
              {
                library: 'Books',
                adapter: 'google_books',
                state: 'waiting',
                reasons: ['quota_exhausted'],
                deferred: 5,
                next_retry_at: null,
                remedy: 'add_api_key',
                notice_at: null,
                untried: false,
              },
            ],
            answered: [],
          },
        })),
      }
      renderRoute(start, http)
      await user.click(
        await screen.findByRole('button', { name: 'Preparation idle. A source needs you.' }),
      )
      const popover = await screen.findByRole('region', { name: 'Background activity' })
      await user.click(within(popover).getByRole('link', { name: 'Add a Google Books API key' }))
      expect(screen.queryByRole('region', { name: 'Background activity' })).toBeNull()
      const main = document.getElementById('main-content')
      await waitFor(() => expect(main).toHaveAttribute('data-restored-path', '/settings'))
      await waitFor(() => {
        const active = document.activeElement
        expect(active).not.toBe(document.body)
        expect(main?.contains(active)).toBe(true)
      })
    },
  )

  it('closes the preparation panel when focus tabs off either end of it', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async (): Promise<PreparationView> => ({
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: true,
        actionable: false,
        paused: false,
        libraries: [
          {
            stages: [],
            blocked: 0,
            recorded: 0,
            not_matched: 0,
            checked: 1,
            connection: 'primary',
            library: 'Books',
            library_id: 'books',
            ready: 0,
            rescan_requested: false,
            discovery_failure: null,
            next_scan_at: null,
            scan_id: 'scan-1',
            state: 'processing',
            total: 2,
          },
        ],
      })),
    }
    renderRoute('/library?lens=all', http)

    const trigger = await screen.findByRole('button', { name: 'Preparing libraries' })
    await user.click(trigger)
    // Tabbing off the last control closes the panel where it stands and lets
    // the browser carry on: focus lands on the next masthead control, never
    // outside a panel that is still open.
    screen.getByRole('button', { name: 'Close' }).focus()
    await user.tab()
    await waitFor(() =>
      expect(screen.queryByRole('heading', { name: 'Background activity' })).toBeNull(),
    )
    // Focus is not pulled back to the trigger: the browser continues the tab
    // order from where it was. jsdom restarts that order once the panel
    // unmounts, so the landing control itself is proved in the browser.
    expect(trigger).not.toHaveFocus()

    await user.click(trigger)
    // Shift+Tab off the first control closes it the same way.
    screen.getByRole('button', { name: 'Scan now' }).focus()
    await user.tab({ shift: true })
    await waitFor(() =>
      expect(screen.queryByRole('heading', { name: 'Background activity' })).toBeNull(),
    )
    // The preceding trigger is the native reverse-Tab target; the closing
    // panel retains pixels but cannot retain keyboard focus (#1517).
    expect(trigger).toHaveFocus()
  })

  it.each([
    ['paused', 'Library connection failed', 'Check connection again', false],
    ['checking', 'Checking library connection', 'Checking connection…', true],
  ] as const)(
    'renders %s connection recovery through Library, full Detail, and Activity without replacing route state',
    async (state, title, action, disabled) => {
      const preparation: PreparationView = {
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: true,
        actionable: false,
        paused: false,
        libraries: [
          {
            stages: [],
            blocked: 1,
            recorded: 0,
            not_matched: 0,
            checked: 2,
            connection: 'primary',
            library: 'Books',
            library_id: 'books',
            ready: 1,
            rescan_requested: false,
            discovery_failure: null,
            next_scan_at: null,
            scan_id: 'scan-1',
            state: 'processing',
            total: 3,
          },
        ],
        connections: [
          {
            connection: 'primary',
            code: 'unavailable',
            state,
            affected: 2,
            updated_at: 1,
            next_check_at: null,
          },
        ],
      }
      // The notice counts works in Library from the summary, not the scan's ready cases.
      const http: ReviewHttp = {
        ...createHttp(),
        getPreparation: vi.fn(async () => preparation),
        getLibrary: vi.fn(async () => ({ ...library, counts: { ...library.counts, all: 7 } })),
      }
      const { router } = renderRoute('/library?lens=needs_attention&q=A%20Book', http)
      expect(
        (await screen.findAllByText(title)).some(
          (element) => getComputedStyle(element).display !== 'none',
        ),
      ).toBe(true)
      expect(await screen.findByText('In Library')).toBeVisible()
      await waitFor(() =>
        expect(screen.getByText('In Library').nextElementSibling).toHaveTextContent(/^7$/u),
      )
      expect(screen.queryByText('Ready')).toBeNull()
      expect(http.getLibrary).toHaveBeenCalledWith(
        { lens: 'all' },
        expect.any(AbortSignal),
        'foreground',
      )
      expect(
        vi
          .mocked(http.getLibrary)
          .mock.calls.every(([search]) => search.lens !== 'all' || search.q === undefined),
      ).toBe(true)
      expect(screen.getByRole('button', { name: action })).toHaveAttribute(
        'aria-disabled',
        String(disabled),
      )
      expect(screen.getByDisplayValue('A Book')).toBeVisible()
      await router.navigate({
        to: '/review/$reviewCaseId',
        params: { reviewCaseId: 'case-1' },
        search: { field: 'title', lens: 'all', subview: 'evidence' },
      })
      expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()
      expect(router.state.location.pathname).toBe('/review/case-1')
      await router.navigate({
        to: '/activity',
        search: { eventType: 'all', rangeDays: 30, page: 1, pageSize: 25 },
      })
      await screen.findByRole('heading', { name: 'Activity' })
      expect(
        (await screen.findAllByText(title)).some(
          (element) => getComputedStyle(element).display !== 'none',
        ),
      ).toBe(true)
      expect(screen.getByText('In Library').nextElementSibling).toHaveTextContent(/^7$/u)
      // The shell's notice says the connection state; the Activity status adds
      // no heading or paragraph of its own while it holds (#1765).
      expect(
        within(screen.getByRole('region', { name: 'Library connection' })).getByText(title),
      ).toBeVisible()
      expect(screen.queryByRole('heading', { name: title })).toBeNull()
      expect(document.querySelector('.cm-activity-status h2')).toBeNull()
      expect(document.querySelector('.cm-activity-status p')).toBeNull()
      await userEvent.click(screen.getByRole('button', { name: 'Progress' }))
      expect(screen.getByText('Holds').parentElement).toHaveTextContent('2')
      expect(screen.queryByRole('heading', { name: 'No action needed' })).toBeNull()
      expect(screen.queryByText('No action needed')).toBeNull()
    },
  )

  it('reads the library summary on Activity only while a connection notice is shown', async () => {
    const paused = (connections: NonNullable<PreparationView['connections']>): PreparationView => ({
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
      connections,
    })
    const quiet = { ...createHttp(), getPreparation: vi.fn(async () => paused([])) }
    renderRoute('/activity', quiet)
    await screen.findByRole('heading', { name: 'Activity' })
    await waitFor(() => expect(quiet.getPreparation).toHaveBeenCalled())
    expect(quiet.getLibrary).not.toHaveBeenCalled()
    cleanup()

    let release: ((value: LibraryView) => void) | undefined
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () =>
        paused([
          {
            connection: 'primary',
            code: 'unavailable',
            state: 'paused',
            affected: 1,
            updated_at: 1,
            next_check_at: null,
          },
        ]),
      ),
      getLibrary: vi.fn(
        () =>
          new Promise<LibraryView>((resolve) => {
            release = resolve
          }),
      ),
    }
    renderRoute('/activity', http)
    const label = await screen.findByText('In Library')
    // Pending is an ellipsis, never zero.
    expect(label.nextElementSibling).toHaveTextContent(/^…$/u)
    expect(http.getLibrary).toHaveBeenCalledOnce()
    expect(http.getLibrary).toHaveBeenCalledWith(
      { lens: 'all' },
      expect.any(AbortSignal),
      'foreground',
    )
    await act(async () => release?.({ ...library, counts: { ...library.counts, all: 2 } }))
    await waitFor(() =>
      expect(screen.getByText('In Library').nextElementSibling).toHaveTextContent(/^2$/u),
    )
    expect(http.getLibrary).toHaveBeenCalledOnce()
  })

  it('does not restore a completed connection incident from retained recovered state', async () => {
    const recovered: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
      connections: [
        {
          connection: 'primary',
          code: 'unavailable',
          state: 'recovered',
          affected: 0,
          updated_at: 2,
          next_check_at: null,
        },
      ],
    }
    const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => recovered) }
    const { router } = renderRoute('/library?lens=all', http)

    await screen.findByRole('heading', { name: 'Works' })
    expect(screen.queryByLabelText('Library connection')).toBeNull()
    await router.navigate({
      to: '/activity',
      search: { eventType: 'all', rangeDays: 30, page: 1, pageSize: 25 },
    })
    expect(await screen.findByRole('heading', { name: 'No action needed' })).toBeVisible()
    expect(document.querySelector('.cm-activity-calm')).toHaveTextContent(/^No action needed$/u)
    expect(screen.queryByText('Library connection recovered')).toBeNull()
  })

  it('sums simultaneous connection holds while keeping one focused recovery control', async () => {
    const preparation: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
      connections: [
        {
          connection: 'primary',
          code: 'unavailable',
          state: 'paused',
          affected: 2,
          updated_at: 1,
          next_check_at: null,
        },
        {
          connection: 'secondary',
          code: 'authorization',
          state: 'checking',
          affected: 3,
          updated_at: 2,
          next_check_at: null,
        },
      ],
    }
    const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => preparation) }
    renderRoute('/activity', http)

    const notice = await screen.findByRole('region', { name: 'Library connection' })
    expect(await within(notice).findByText('Library connection failed')).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Library connection failed' })).toBeNull()
    expect(document.querySelector('.cm-activity-status h2')).toBeNull()
    await userEvent.click(screen.getByRole('button', { name: 'Progress' }))
    expect(screen.getByText('Holds').parentElement).toHaveTextContent('5')
  })

  it.each([
    ['tls', 'Audiobookshelf’s secure connection failed.'],
    ['authentication', 'Audiobookshelf refused the access key.'],
    ['authorization', 'Audiobookshelf refused access to this library.'],
    ['unavailable', 'Audiobookshelf did not answer.'],
  ] as const)(
    'uses safe owner-readable %s connection copy without raw connection values',
    async (code, expected) => {
      const preparation: PreparationView = {
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: true,
        actionable: false,
        paused: false,
        libraries: [],
        connections: [
          {
            connection: 'https://private.example/token',
            code,
            state: 'paused',
            affected: 1,
            updated_at: 1,
            next_check_at: null,
          },
        ],
      }
      const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => preparation) }
      renderRoute('/library?lens=all', http)

      const notice = await screen.findByLabelText('Library connection')
      expect(notice).toHaveTextContent(expected)
      expect(notice).not.toHaveTextContent('private.example')
      expect(notice).not.toHaveTextContent('token')
      // A remedy in Settings → Audiobookshelf links to that section (#1765).
      if (code === 'tls' || code === 'authentication')
        expect(
          within(notice).getByRole('link', { name: 'Settings → Audiobookshelf' }),
        ).toHaveAttribute('href', '/settings?group=connection')
      else expect(within(notice).queryByRole('link')).toBeNull()
      // No automatic check is pending, so the notice says no time (#2186).
      expect(notice.querySelector('[aria-live="off"]')).toBeNull()
    },
  )

  describe('the next automatic connection check (#2186)', () => {
    const held = (next_check_at: number | null): PreparationView => ({
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
      connections: [
        {
          connection: 'primary',
          code: 'unavailable',
          state: 'paused',
          affected: 2,
          updated_at: 1,
          next_check_at,
        },
      ],
    })
    const copyOf = (notice: HTMLElement) => notice.querySelector('strong + span')?.textContent

    it('says when the next automatic check is due in a quiet part of the notice', async () => {
      const next = Math.floor(Date.now() / 1000) + 900
      const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => held(next)) }
      renderRoute('/library?lens=all', http)

      const notice = await screen.findByRole('region', { name: 'Library connection' })
      expect(copyOf(notice)).toMatch(
        /^Audiobookshelf did not answer\. 2 works are paused\. Next automatic check .+\.$/u,
      )
      const when = within(notice).getByText(`Next automatic check ${formatWhen(next, new Date())}.`)
      expect(when.closest('[aria-live]')).toHaveAttribute('aria-live', 'off')
      expect(notice).toHaveAttribute('aria-live', 'polite')
      expect(within(notice).getByRole('button', { name: 'Check connection again' })).toBeVisible()
    })

    it('says the check is due once its time passes while the page stays open', async () => {
      vi.useFakeTimers()
      try {
        const next = Math.floor(Date.now() / 1000) + 60
        const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => held(next)) }
        // A live stream: no polling re-reads the view, so only the notice's
        // own timer can change the line.
        renderRoute('/library?lens=all', http, createLiveStream())
        await vi.waitFor(() => expect(screen.getByText(/^Next automatic check /u)).toBeVisible(), {
          interval: 0,
        })
        await act(async () => {
          await vi.advanceTimersByTimeAsync(60_000)
        })
        const notice = screen.getByRole('region', { name: 'Library connection' })
        expect(copyOf(notice)).toBe(
          'Audiobookshelf did not answer. 2 works are paused. Automatic check due now.',
        )
        expect(http.getPreparation).toHaveBeenCalledOnce()
      } finally {
        vi.useRealTimers()
      }
    })

    it('keeps today’s copy when no automatic check will run', async () => {
      const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => held(null)) }
      renderRoute('/library?lens=all', http)

      const notice = await screen.findByRole('region', { name: 'Library connection' })
      expect(copyOf(notice)).toBe('Audiobookshelf did not answer. 2 works are paused.')
      expect(notice.querySelector('[aria-live="off"]')).toBeNull()
    })

    it('changes only the quiet time when a live update moves the next check', async () => {
      const updates = createLiveStream()
      const first = Math.floor(Date.now() / 1000) + 900
      const later = first + 3600
      let current = held(first)
      const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => current) }
      renderRoute('/library?lens=all', http, updates)

      const notice = await screen.findByRole('region', { name: 'Library connection' })
      await within(notice).findByText(`Next automatic check ${formatWhen(first, new Date())}.`)
      const title = notice.querySelector('strong')
      const counts = notice.querySelector('dl')?.textContent
      const quiet = notice.querySelector('[aria-live="off"]')
      current = held(later)
      act(() => updates.announce({ sequence: 1, subject: null, topic: 'preparation' }))

      await within(notice).findByText(`Next automatic check ${formatWhen(later, new Date())}.`)
      expect(notice.querySelector('[aria-live="off"]')).toBe(quiet)
      expect(notice.querySelector('strong')).toBe(title)
      expect(title).toHaveTextContent(/^Library connection failed$/u)
      expect(notice.querySelector('dl')?.textContent).toBe(counts)
      expect(
        copyOf(notice)?.startsWith('Audiobookshelf did not answer. 2 works are paused. '),
      ).toBe(true)
    })
  })

  it('announces checking immediately and settles the retained route authoritatively', async () => {
    const user = userEvent.setup()
    const connection = {
      connection: 'primary',
      code: 'unavailable' as const,
      state: 'paused' as const,
      affected: 2,
      updated_at: 1,
      next_check_at: null,
    }
    const paused: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
      connections: [connection],
    }
    const recovered: PreparationView = {
      ...paused,
      connections: [{ ...connection, state: 'recovered', affected: 0, updated_at: 2 }],
    }
    let current = paused
    let settle: ((value: PreparationView) => void) | undefined
    const pending = new Promise<PreparationView>((resolve) => {
      settle = resolve
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => current),
      preparationAction: vi.fn(() => pending),
    }
    const { router } = renderRoute('/library?lens=needs_attention&q=A%20Book', http)

    const check = await screen.findByRole('button', { name: 'Check connection again' })
    await user.click(check)
    expect(
      (await screen.findAllByText('Checking library connection')).some(
        (element) => getComputedStyle(element).display !== 'none',
      ),
    ).toBe(true)
    expect(check).toHaveFocus()
    expect(screen.getByRole('button', { name: 'Checking connection…' })).toHaveFocus()
    expect(screen.getByDisplayValue('A Book')).toBeVisible()

    await router.navigate({
      to: '/review/$reviewCaseId',
      params: { reviewCaseId: 'case-1' },
      search: { field: 'title', lens: 'all', subview: 'evidence' },
    })
    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()
    expect(router.state.location.pathname).toBe('/review/case-1')
    current = recovered
    settle?.(recovered)
    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()
  })

  it('acknowledges a successful check once, then clears it and exposes a new incident', async () => {
    vi.useFakeTimers()
    try {
      const connection = {
        connection: 'primary',
        code: 'unavailable' as const,
        state: 'paused' as const,
        affected: 2,
        updated_at: 1,
        next_check_at: null,
      }
      const paused: PreparationView = {
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: true,
        actionable: false,
        paused: false,
        libraries: [],
        connections: [connection],
      }
      const recovered: PreparationView = {
        ...paused,
        connections: [{ ...connection, state: 'recovered', affected: 0, updated_at: 2 }],
      }
      let current = paused
      const http: ReviewHttp = {
        ...createHttp(),
        getPreparation: vi.fn(async () => current),
        preparationAction: vi.fn(async () => {
          current = recovered
          return recovered
        }),
      }
      const { queryClient } = renderRoute('/library?lens=all', http)

      await vi.waitFor(
        () => expect(screen.getByRole('button', { name: 'Check connection again' })).toBeVisible(),
        { interval: 0 },
      )
      const initialCheck = screen.getByRole('button', { name: 'Check connection again' })
      initialCheck.focus()
      expect(initialCheck).toHaveFocus()
      fireEvent.click(initialCheck)
      await vi.waitFor(
        () => expect(screen.getByText('Library connection recovered')).toBeVisible(),
        { interval: 0 },
      )
      const dismiss = screen.getByRole('button', { name: 'Dismiss' })
      expect(dismiss).toHaveFocus()
      fireEvent.click(dismiss)
      expect(screen.queryByLabelText('Library connection')).toBeNull()
      await act(async () => {
        await vi.advanceTimersByTimeAsync(16)
      })
      expect(screen.getByLabelText('Library controls')).toHaveFocus()

      current = paused
      await act(async () => {
        await queryClient.invalidateQueries({ queryKey: ['review-preparation'] })
      })
      await vi.waitFor(() => expect(screen.getByText('Library connection failed')).toBeVisible(), {
        interval: 0,
      })
      const repeatCheck = screen.getByRole('button', { name: 'Check connection again' })
      repeatCheck.focus()
      expect(repeatCheck).toHaveFocus()
      fireEvent.click(repeatCheck)
      await vi.waitFor(
        () => expect(screen.getByText('Library connection recovered')).toBeVisible(),
        { interval: 0 },
      )

      await act(async () => {
        await vi.advanceTimersByTimeAsync(7_999)
      })
      expect(screen.getByLabelText('Library connection')).toBeVisible()
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1)
      })
      expect(screen.queryByLabelText('Library connection')).toBeNull()
      await act(async () => {
        await vi.advanceTimersByTimeAsync(16)
      })
      expect(screen.getByLabelText('Library controls')).toHaveFocus()
    } finally {
      vi.useRealTimers()
    }
  })

  it('uses the successful check response when its follow-up refetch fails', async () => {
    const user = userEvent.setup()
    const connection = {
      connection: 'primary',
      code: 'unavailable' as const,
      state: 'paused' as const,
      affected: 2,
      updated_at: 1,
      next_check_at: null,
    }
    const paused: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
      connections: [connection],
    }
    const recovered: PreparationView = {
      ...paused,
      connections: [{ ...connection, state: 'recovered', affected: 0, updated_at: 2 }],
    }
    let reads = 0
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => {
        if (reads++ > 0) throw new Error('refetch failed')
        return paused
      }),
      preparationAction: vi.fn(async () => recovered),
    }
    renderRoute('/library?lens=all', http)

    await user.click(await screen.findByRole('button', { name: 'Check connection again' }))
    expect(await screen.findByText('Library connection recovered')).toBeVisible()
    expect(screen.queryByText('Checking library connection')).toBeNull()
  })

  it('does not revive an acknowledgement after a newer incident has replaced it', async () => {
    const user = userEvent.setup()
    const base = {
      connection: 'primary',
      code: 'unavailable' as const,
      affected: 2,
      next_check_at: null,
    }
    const view = (state: 'paused' | 'recovered', updated_at: number): PreparationView => ({
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
      connections: [{ ...base, state, affected: state === 'recovered' ? 0 : 2, updated_at }],
    })
    let current = view('paused', 2)
    const firstRecovery = view('recovered', 2)
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => current),
      preparationAction: vi.fn(async () => {
        current = firstRecovery
        return firstRecovery
      }),
    }
    const { queryClient } = renderRoute('/library?lens=all', http)

    await user.click(await screen.findByRole('button', { name: 'Check connection again' }))
    expect(await screen.findByText('Library connection recovered')).toBeVisible()

    current = view('paused', 2)
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['review-preparation'] })
    })
    expect(await screen.findByText('Library connection failed')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Check connection again' })).toHaveFocus()

    current = view('recovered', 2)
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['review-preparation'] })
    })
    await waitFor(() => expect(screen.queryByLabelText('Library connection')).toBeNull())
    expect(screen.getByLabelText('Library controls')).toHaveFocus()
  })

  it.each(['pointer', 'keyboard'] as const)(
    'keeps the focused connection control stable for %s activation',
    async (activation) => {
      const user = userEvent.setup()
      const connection = {
        connection: 'primary',
        code: 'unavailable' as const,
        state: 'paused' as const,
        affected: 2,
        updated_at: 1,
        next_check_at: null,
      }
      const paused: PreparationView = {
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: true,
        actionable: false,
        paused: false,
        libraries: [],
        connections: [connection],
      }
      let settle: ((value: PreparationView) => void) | undefined
      const http: ReviewHttp = {
        ...createHttp(),
        getPreparation: vi.fn(async () => paused),
        preparationAction: vi.fn(
          () =>
            new Promise<PreparationView>((resolve) => {
              settle = resolve
            }),
        ),
      }
      renderRoute('/library?lens=all', http)

      const controls = await screen.findByLabelText('Library controls')
      await waitFor(() => expect(controls).toHaveFocus())
      const check = await screen.findByRole('button', { name: 'Check connection again' })
      check.focus()
      expect(check).toHaveFocus()
      if (activation === 'pointer') await user.click(check)
      else await user.keyboard('{Enter}')

      expect(http.preparationAction).toHaveBeenCalledOnce()
      expect(document.getElementById('main-content')).toHaveAttribute(
        'data-route-focus-identity',
        '/:all:::::::',
      )
      const checking = screen.getByRole('button', { name: 'Checking connection…' })
      expect(checking).toBe(check)
      expect(checking).toHaveFocus()
      expect(checking).toHaveAttribute('aria-disabled', 'true')
      expect(checking).toHaveAttribute('aria-busy', 'true')
      settle?.(paused)
    },
  )

  it.each([
    [new Error('mutation failed'), 'The connection check did not finish'],
    [new CsrfRenewedError(), 'Your session was refreshed. Press again.'],
    [
      new ApiError(503, 'persistence'),
      'No answer came back. Check whether the connection check started before checking again.',
    ],
    [
      // A 2xx the decoder refused (#1685).
      new UncertainMutationError({
        operation: 'POST /api/v1/review-preparation/{connection}/check-connection',
        responseStatus: 200,
        at: '/connections/0/state',
        reason: 'enum',
      }),
      'No answer came back. Check whether the connection check started before checking again.',
    ],
  ])(
    'restores the actionable paused connection notice when %s and refetch fail',
    async (failure, copy) => {
      const user = userEvent.setup()
      const connection = {
        connection: 'primary',
        code: 'unavailable' as const,
        state: 'paused' as const,
        affected: 2,
        updated_at: 1,
        next_check_at: null,
      }
      const paused: PreparationView = {
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: true,
        actionable: false,
        paused: false,
        libraries: [],
        connections: [connection],
      }
      let calls = 0
      const http: ReviewHttp = {
        ...createHttp(),
        getPreparation: vi.fn(async () => {
          calls += 1
          if (calls > 1) throw new Error('refetch failed')
          return paused
        }),
        preparationAction: vi.fn(async () => {
          throw failure
        }),
      }
      renderRoute('/library?lens=all', http)
      const check = await screen.findByRole('button', { name: 'Check connection again' })
      await user.click(check)

      await waitFor(() =>
        expect(screen.getByRole('button', { name: 'Check connection again' })).toHaveFocus(),
      )
      expect(screen.getByText('Paused').parentElement).toHaveTextContent('2')
      // The notice's polite live region is the one announcer; no nested alert.
      const notice = screen.getByRole('region', { name: 'Library connection' })
      expect(notice).toHaveAttribute('aria-live', 'polite')
      expect(within(notice).getByText(copy, { exact: false })).toBeVisible()
      expect(within(notice).queryByRole('alert')).toBeNull()
    },
  )

  it('moves focus to the route target when the connection notice goes while its Settings link has focus', async () => {
    const paused: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
      connections: [
        {
          connection: 'primary',
          code: 'tls' as const,
          state: 'paused' as const,
          affected: 2,
          updated_at: 1,
          next_check_at: null,
        },
      ],
    }
    const cleared: PreparationView = { ...paused, active: false, connections: [] }
    let current = paused
    const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => current) }
    const { queryClient } = renderRoute('/library?lens=all', http)
    const notice = await screen.findByRole('region', { name: 'Library connection' })
    const link = within(notice).getByRole('link', { name: 'Settings → Audiobookshelf' })
    link.focus()
    expect(link).toHaveFocus()
    current = cleared
    await queryClient.invalidateQueries({ queryKey: ['review-preparation'] })

    await waitFor(() =>
      expect(screen.queryByRole('region', { name: 'Library connection' })).toBeNull(),
    )
    // Without the notice's own focus tracking, focus fell to <body> here.
    expect(document.querySelector('[data-route-focus]')).toHaveFocus()
  })

  it('moves focus to the persistent main landmark when polling removes preparation activity', async () => {
    const user = userEvent.setup()
    // Idle libraries keep the trigger (#1282); only a deployment with no
    // library leaves nothing for it to control.
    const active: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [
        {
          stages: [],
          blocked: 0,
          recorded: 0,
          not_matched: 0,
          checked: 1,
          connection: 'primary',
          library: 'Books',
          library_id: 'books',
          ready: 1,
          rescan_requested: false,
          discovery_failure: null,
          next_scan_at: null,
          scan_id: 'scan-1',
          state: 'processing',
          total: 3,
        },
      ],
    }
    const inactive: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: false,
      actionable: false,
      paused: false,
      libraries: [],
    }
    let current = active
    const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => current) }
    const { queryClient } = renderRoute('/library?lens=all', http)
    const trigger = await screen.findByRole('button', { name: 'Preparing libraries' })
    await user.click(trigger)
    current = inactive
    await queryClient.invalidateQueries({ queryKey: ['review-preparation'] })

    // The trigger is renamed before it unmounts, so wait for no trigger at all.
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: /^Preparation|^Preparing/ })).toBeNull(),
    )
    expect(document.getElementById('main-content')).toHaveFocus()
  })

  describe('idle preparation masthead (#1282)', () => {
    const library = (state: ScanState) => ({
      stages: [],
      blocked: 0,
      recorded: 0,
      not_matched: 0,
      checked: 3,
      connection: 'primary',
      library: 'Books',
      library_id: 'books',
      ready: 3,
      rescan_requested: false,
      discovery_failure: null,
      next_scan_at: null,
      scan_id: 'scan-1',
      state,
      total: 3,
    })
    const view = (state: ScanState, overrides: Partial<PreparationView> = {}): PreparationView => ({
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: state !== 'completed',
      actionable: false,
      paused: false,
      libraries: [library(state)],
      ...overrides,
    })

    it('keeps Scan now and Pause reachable at idle and holds one trigger through each state', async () => {
      const user = userEvent.setup()
      let current = view('completed')
      const http: ReviewHttp = {
        ...createHttp(),
        getPreparation: vi.fn(async () => current),
        preparationAction: vi.fn(async (path: string) => {
          current =
            path === 'pause'
              ? view('completed', { paused: true })
              : path === 'resume'
                ? view('completed')
                : view('queued')
          return current
        }),
      }
      renderRoute('/library?lens=all', http)
      const trigger = await screen.findByRole('button', { name: 'Preparation idle' })
      await user.click(trigger)
      const popover = screen.getByRole('region', { name: 'Background activity' })
      expect(
        within(popover).getByText(
          'Pause stops new scans. Lookups already waiting still retry on schedule.',
        ),
      ).toBeVisible()

      await user.click(within(popover).getByRole('button', { name: 'Pause' }))
      expect(http.preparationAction).toHaveBeenLastCalledWith('pause')
      await waitFor(() => expect(trigger).toHaveTextContent('Preparation paused'))
      const resume = within(popover).getByRole('button', { name: 'Resume' })
      expect(resume).toHaveFocus()
      await user.click(resume)
      expect(http.preparationAction).toHaveBeenLastCalledWith('resume')
      await waitFor(() => expect(trigger).toHaveTextContent('Preparation idle'))

      const scan = within(popover).getByRole('button', { name: 'Scan now' })
      await user.click(scan)
      expect(http.preparationAction).toHaveBeenLastCalledWith('primary/Books/scan')
      await waitFor(() => expect(trigger).toHaveTextContent('Preparing libraries'))
      expect(screen.getByRole('button', { name: 'Preparing libraries' })).toBe(trigger)
      const queued = within(popover).getByRole('button', { name: 'Scan now' })
      expect(queued).toHaveAttribute('aria-disabled', 'true')
      expect(queued).toHaveFocus()
      await user.click(queued)
      expect(http.preparationAction).toHaveBeenCalledTimes(3)
    })

    it.each([
      ['a failed read', new ApiError(503, 'persistence')],
      [
        'an undecodable answer (#1685)',
        new UncertainMutationError({
          operation: 'POST /api/v1/review-preparation/pause',
          responseStatus: 200,
          at: '/libraries/0/stages',
          reason: 'required',
        }),
      ],
    ])(
      'reports a pause unconfirmed by %s from refreshed state without a retry',
      async (_name, failure) => {
        const user = userEvent.setup()
        let current = view('completed')
        const http: ReviewHttp = {
          ...createHttp(),
          getPreparation: vi.fn(async () => current),
          preparationAction: vi.fn(async () => {
            // The pause committed; only its answer was lost or unreadable.
            current = view('completed', { paused: true })
            throw failure
          }),
        }
        renderRoute('/library?lens=all', http)
        await user.click(await screen.findByRole('button', { name: 'Preparation idle' }))
        const popover = screen.getByRole('region', { name: 'Background activity' })
        await user.click(within(popover).getByRole('button', { name: 'Pause' }))

        const alert = await within(popover).findByRole('alert')
        expect(alert).toHaveTextContent(
          'No answer came back. Check whether the change took effect before pressing again.',
        )
        expect(alert).not.toHaveTextContent('Try again')
        const resume = await within(popover).findByRole('button', { name: 'Resume' })
        // The message sits with the control it describes, not below the fold.
        expect(resume.nextElementSibling).toBe(alert)
        expect(http.preparationAction).toHaveBeenCalledOnce()
        await user.click(resume)
        expect(http.preparationAction).toHaveBeenLastCalledWith('resume')
        expect(http.preparationAction).toHaveBeenCalledTimes(2)
      },
    )

    it('keeps the safe-failure copy for a refused preparation control', async () => {
      const user = userEvent.setup()
      const http: ReviewHttp = {
        ...createHttp(),
        getPreparation: vi.fn(async () => view('completed')),
        preparationAction: vi.fn(async () => {
          throw new ApiError(422, 'request')
        }),
      }
      renderRoute('/library?lens=all', http)
      await user.click(await screen.findByRole('button', { name: 'Preparation idle' }))
      const popover = screen.getByRole('region', { name: 'Background activity' })
      await user.click(within(popover).getByRole('button', { name: 'Pause' }))

      expect(await within(popover).findByRole('alert')).toHaveTextContent(
        'Preparation did not change. Try again.',
      )
    })

    it('keeps the open popover and focus when activity settles to idle', async () => {
      const user = userEvent.setup()
      let current = view('processing')
      const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => current) }
      const { queryClient } = renderRoute('/library?lens=all', http)
      const trigger = await screen.findByRole('button', { name: 'Preparing libraries' })
      await user.click(trigger)
      current = view('completed')
      await act(() => queryClient.invalidateQueries({ queryKey: ['review-preparation'] }))
      await waitFor(() => expect(trigger).toHaveTextContent('Preparation idle'))
      await act(() => new Promise((resolve) => requestAnimationFrame(resolve)))
      expect(trigger).toHaveFocus()
      expect(trigger).toHaveAttribute('aria-expanded', 'true')
      expect(screen.getByRole('region', { name: 'Background activity' })).toBeVisible()
    })
  })

  it('offers a reload, not another try, when a route read meets a different build', async () => {
    const http = createHttp()
    http.getActivity = vi.fn<ReviewHttp['getActivity']>(async () => {
      throw new BuildMismatchError()
    })
    renderRoute('/activity', http)

    expect(await screen.findByRole('heading', { name: 'Activity was not loaded' })).toBeVisible()
    // The shell notice states the build mismatch; the route does not repeat it.
    expect(screen.queryByText(/Mechanical Librarian was updated/u)).toBeNull()
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
    const reload = vi.fn()
    const { href, origin, pathname, search } = window.location
    vi.stubGlobal('location', { assign: vi.fn(), href, origin, pathname, search, reload })
    await userEvent.setup().click(screen.getByRole('button', { name: 'Reload' }))
    await waitFor(() => expect(reload).toHaveBeenCalled())
  })

  it('says a sign-out that may have taken effect could not be confirmed', async () => {
    const user = userEvent.setup()
    const assign = vi.fn()
    const { href, origin, pathname, search } = window.location
    vi.stubGlobal('location', { assign, href, origin, pathname, search, reload: vi.fn() })
    const http: ReviewHttp = {
      ...createHttp(),
      logout: vi.fn(async () => {
        throw new ApiError(503, 'persistence')
      }),
    }
    renderRoute('/library?lens=all', http)
    await user.click(await screen.findByRole('button', { name: 'Sign out' }))

    const notice = await screen.findByRole('alert')
    expect(notice).toHaveTextContent(
      'No answer came back. Reload the page, and sign out again if you are still signed in.',
    )
    expect(notice).toHaveClass('is-uncertain')
    expect(screen.queryByText('Sign out failed. Try again.')).toBeNull()
    expect(assign).not.toHaveBeenCalled()
  })

  it('keeps the refreshed-session copy for a sign-out refused by a renewed token', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      logout: vi.fn(async () => {
        throw new CsrfRenewedError()
      }),
    }
    renderRoute('/library?lens=all', http)
    await user.click(await screen.findByRole('button', { name: 'Sign out' }))

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Your session was refreshed. Press again.',
    )
  })

  it('keeps an unknown direct entry inside a safe shell fallback', async () => {
    renderRoute('/not-a-review-route')

    expect(await screen.findByRole('heading', { name: 'This page does not exist' })).toBeVisible()
    expect(screen.getByRole('link', { name: 'Open Library' })).toHaveAttribute(
      'href',
      '/library?lens=all',
    )
  })

  it.each([
    ['succeeds', undefined, true],
    ['finds the session already gone', new SessionExpiredError(), true],
    ['is refused', new ApiError(503, 'unavailable'), false],
  ])('signs out to the plain sign-in page when logout %s', async (_, failure, signedOut) => {
    const assign = vi.fn()
    const real = window.location
    const location = new Proxy({} as Location, {
      get: (_, key) => (key === 'assign' ? assign : (Reflect.get(real, key) as unknown)),
    })
    onTestFinished(() => void vi.restoreAllMocks())
    vi.spyOn(window, 'location', 'get').mockReturnValue(location)
    const http = createHttp()
    http.logout = vi.fn(async () => {
      if (failure) throw failure
    })
    renderRoute('/library?lens=all', http)

    await userEvent.click(await screen.findByRole('button', { name: 'Sign out' }))

    if (signedOut) await waitFor(() => expect(assign).toHaveBeenCalledWith('/login'))
    else expect(await screen.findByRole('alert')).toBeVisible()
    expect(assign).toHaveBeenCalledTimes(signedOut ? 1 : 0)
  })

  it('looks again where an event points, without rebuilding the page or reloading it', async () => {
    const listeners = new Set<(update: LiveUpdate) => void>()
    const stateListeners = new Set<(state: LiveStreamState) => void>()
    const updates: LiveUpdateStream = {
      state: 'live',
      subscribe(listener) {
        listeners.add(listener)
        return () => listeners.delete(listener)
      },
      observeState(listener) {
        stateListeners.add(listener)
        return () => stateListeners.delete(listener)
      },
      close: () => undefined,
    }
    const announce = (update: LiveUpdate) => {
      for (const listener of [...listeners]) listener(update)
    }
    const http = createHttp()
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const router = createApplicationRouter(
      http,
      queryClient,
      createMemoryHistory({ initialEntries: ['/library?lens=all'] }),
      updates,
    )
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    )
    await screen.findByRole('heading', { level: 2, name: 'Works' })
    const before = vi.mocked(http.getLibrary).mock.calls.length
    const href = router.state.location.href

    // A case changing is not a reason to rebuild the Library page: the event
    // names one identity, and only the query holding that identity is asked
    // again. Nothing here is a whole-Library projection.
    await act(async () => {
      announce({ sequence: 1, subject: `review_case_${'a'.repeat(64)}`, topic: 'case' })
      await new Promise((resolve) => setTimeout(resolve, 200))
    })
    expect(http.getLibrary).toHaveBeenCalledTimes(before)

    // The bounded page the owner is looking at is refetched exactly once for a
    // burst of Library announcements, at the same cursor and lens.
    await act(async () => {
      for (let index = 0; index < 20; index += 1)
        announce({ sequence: index + 2, subject: null, topic: 'library' })
      await new Promise((resolve) => setTimeout(resolve, 200))
    })
    expect(http.getLibrary).toHaveBeenCalledTimes(before + 1)
    expect(vi.mocked(http.getLibrary).mock.calls.at(-1)?.[0]).toEqual({ lens: 'all' })
    // And no navigation happened: a live update is a refetch, never a reload.
    expect(router.state.location.href).toBe(href)
  })

  it('bounds the captured active-preparation cadence and resyncs after foreground recovery', async () => {
    await import('../src/routes/LibraryPage')
    vi.useFakeTimers()
    try {
      let visibility: DocumentVisibilityState = 'visible'
      Object.defineProperty(document, 'visibilityState', {
        configurable: true,
        get: () => visibility,
      })
      const listeners = new Set<(update: LiveUpdate) => void>()
      const stateListeners = new Set<(state: LiveStreamState) => void>()
      let streamState: LiveStreamState = 'connecting'
      let hasBeenLive = false
      const updates: LiveUpdateStream = {
        get state() {
          return streamState
        },
        get hasBeenLive() {
          return hasBeenLive
        },
        subscribe(listener) {
          listeners.add(listener)
          return () => listeners.delete(listener)
        },
        observeState(listener) {
          stateListeners.add(listener)
          return () => stateListeners.delete(listener)
        },
        close: () => undefined,
      }
      const announce = (update: LiveUpdate) => {
        for (const listener of [...listeners]) listener(update)
      }
      const active: PreparationView = {
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: true,
        actionable: false,
        paused: false,
        libraries: [],
      }
      const preparationReads: number[] = []
      const http: ReviewHttp = {
        ...createHttp(),
        getPreparation: vi.fn(async () => {
          preparationReads.push(Date.now())
          return active
        }),
      }
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const router = createApplicationRouter(
        http,
        queryClient,
        createMemoryHistory({ initialEntries: ['/library?lens=all'] }),
        updates,
      )
      render(
        <QueryClientProvider client={queryClient}>
          <RouterProvider router={router} />
        </QueryClientProvider>,
      )
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0)
      })
      await vi.waitFor(
        () => expect(screen.getByRole('heading', { level: 2, name: 'Works' })).toBeVisible(),
        { interval: 1 },
      )
      expect(screen.getByRole('heading', { level: 2, name: 'Works' })).toBeVisible()
      const before = {
        attention: vi.mocked(http.getAttention).mock.calls.length,
        library: vi.mocked(http.getLibrary).mock.calls.length,
        preparation: vi.mocked(http.getPreparation).mock.calls.length,
      }
      expect(before).toEqual({ attention: 1, library: 1, preparation: 1 })
      await act(async () => {
        streamState = 'live'
        hasBeenLive = true
        for (const listener of [...stateListeners]) listener(streamState)
      })

      // Replay the fixed baseline's 98 preparation and 69 Library refresh
      // causes uniformly rather than in their original bursts. Uniform spacing
      // is the harder case for coalescing and would still cost the old bridge
      // 236 requests during this untouched 42-minute foreground session.
      const probeMilliseconds = 42 * 60 * 1_000
      const frames = [
        ...Array.from({ length: 98 }, (_, index) => ({
          at: Math.floor(((index + 1) * probeMilliseconds) / 99),
          topic: 'preparation' as const,
        })),
        ...Array.from({ length: 69 }, (_, index) => ({
          at: Math.floor(((index + 1) * probeMilliseconds) / 70),
          topic: 'library' as const,
        })),
      ].sort((left, right) => left.at - right.at)
      for (const [index, frame] of frames.entries())
        setTimeout(
          () => announce({ sequence: index + 1, subject: null, topic: frame.topic }),
          frame.at,
        )
      await act(async () => {
        await vi.advanceTimersByTimeAsync(probeMilliseconds + coalesceMilliseconds)
      })
      expect(vi.mocked(http.getAttention)).toHaveBeenCalledTimes(before.attention)
      expect(vi.mocked(http.getLibrary)).toHaveBeenCalledTimes(before.library)
      const afterIdle = {
        attention: vi.mocked(http.getAttention).mock.calls.length,
        library: vi.mocked(http.getLibrary).mock.calls.length,
        preparation: vi.mocked(http.getPreparation).mock.calls.length,
      }
      const idleRequests =
        afterIdle.attention -
        before.attention +
        (afterIdle.library - before.library) +
        (afterIdle.preparation - before.preparation)
      expect(idleRequests).toBe(20)
      const idlePreparationReads = preparationReads.slice(before.preparation)
      expect(idlePreparationReads).toHaveLength(20)
      expect(
        idlePreparationReads
          .slice(1)
          .map((at, index) => at - (idlePreparationReads[index] ?? Number.NaN)),
      ).toEqual(Array.from({ length: 19 }, () => 126_000))
      expect(afterIdle).toEqual({ attention: 1, library: 1, preparation: 21 })

      visibility = 'hidden'
      document.dispatchEvent(new Event('visibilitychange'))
      announce({ sequence: 1, subject: null, topic: 'library' })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(200)
      })
      expect(vi.mocked(http.getLibrary)).toHaveBeenCalledTimes(afterIdle.library)

      visibility = 'visible'
      document.dispatchEvent(new Event('visibilitychange'))
      await act(async () => {
        await vi.advanceTimersByTimeAsync(200)
      })
      expect(vi.mocked(http.getAttention)).toHaveBeenCalledTimes(afterIdle.attention + 1)
      expect(vi.mocked(http.getLibrary)).toHaveBeenCalledTimes(afterIdle.library + 1)
      expect(vi.mocked(http.getPreparation)).toHaveBeenCalledTimes(afterIdle.preparation + 1)

      await act(async () => {
        streamState = 'degraded'
        for (const listener of [...stateListeners]) listener(streamState)
      })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_600)
      })
      expect(vi.mocked(http.getPreparation)).toHaveBeenCalledTimes(afterIdle.preparation + 1)
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not refetch preparation when a delayed route observer joins the shell query', async () => {
    let now = 0
    const clock = vi.spyOn(Date, 'now').mockImplementation(() => now)
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async (): Promise<PreparationView> => ({
        ...idlePreparation,
        schema_version: 'review-preparation-v3',
        recovery_required: false,
        active: true,
        actionable: false,
        paused: false,
        libraries: [],
      })),
    }
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const shellObserver = new QueryObserver(queryClient, preparationQuery(http, true))
    const stopShell = shellObserver.subscribe(() => undefined)
    let stopRoute: () => void = () => undefined
    try {
      await waitFor(() => expect(http.getPreparation).toHaveBeenCalledOnce())

      now = 1_001
      const routeObserver = new QueryObserver(queryClient, preparationQuery(http, true))
      stopRoute = routeObserver.subscribe(() => undefined)

      await waitFor(() => expect(http.getPreparation).toHaveBeenCalledOnce())
    } finally {
      stopRoute()
      stopShell()
      clock.mockRestore()
    }
  })

  it('lets TanStack cancellation abort one held preparation read', async () => {
    let aborted = false
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(
        (signal?: AbortSignal) =>
          new Promise<PreparationView>((_resolve, reject) => {
            signal?.addEventListener('abort', () => {
              aborted = true
              reject(new DOMException('aborted', 'AbortError'))
            })
          }),
      ),
    }
    const { queryClient } = renderRoute('/library?lens=all', http)
    await waitFor(() => expect(http.getPreparation).toHaveBeenCalledOnce())

    await queryClient.cancelQueries({ queryKey: ['review-preparation'], exact: true })

    expect(aborted).toBe(true)
  })

  it('takes a distinct authoritative read for an event arriving during a slow refresh', async () => {
    const updates = createLiveStream()
    const initial: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
    }
    const afterFirstEvent = { ...initial, paused: true }
    const afterSecondEvent = { ...initial, actionable: true }
    let releaseFirstEvent: (value: PreparationView) => void = () => undefined
    let firstEventAborted = false
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn((signal?: AbortSignal) => {
        const request = vi.mocked(http.getPreparation).mock.calls.length
        if (request === 1) return Promise.resolve(initial)
        if (request === 2)
          return new Promise<PreparationView>((resolve) => {
            releaseFirstEvent = resolve
            signal?.addEventListener('abort', () => {
              firstEventAborted = true
            })
          })
        return Promise.resolve(afterSecondEvent)
      }),
    }
    const { queryClient } = renderRoute('/library?lens=all', http, updates)
    await waitFor(() => expect(queryClient.getQueryData(['review-preparation'])).toBe(initial))

    act(() => updates.announce({ sequence: 1, subject: null, topic: 'preparation' }))
    await waitFor(() => expect(http.getPreparation).toHaveBeenCalledTimes(2))
    act(() => updates.announce({ sequence: 2, subject: null, topic: 'preparation' }))

    const query = queryClient
      .getQueryCache()
      .find({ queryKey: ['review-preparation'], exact: true })
    if (!query) throw new Error('preparation query required')
    await waitFor(() => expect(hasBackgroundDebt(queryClient, query)).toBe(true))
    expect(http.getPreparation).toHaveBeenCalledTimes(2)
    expect(firstEventAborted).toBe(false)
    await act(async () => releaseFirstEvent(afterFirstEvent))
    await waitFor(() => expect(http.getPreparation).toHaveBeenCalledTimes(3))
    expect(queryClient.getQueryData(['review-preparation'])).toBe(afterSecondEvent)
  })

  it('keeps reconnect debt through an old success and a failed follow-up read', async () => {
    const updates = createLiveStream()
    const runId = `preparation_run_${'c'.repeat(64)}`
    const initialPresentation: NonNullable<PreparationView['presentation']> = {
      now: null,
      run_id: runId,
      state: 'running',
      triggers: [
        {
          trigger: 'manual_scan',
          accepted_count: 1,
          first_accepted_at: 100,
          last_accepted_at: 100,
        },
      ],
      passage: { read: 1, searches_finished: 0, compared: 0, checked: 0, ready: 0, failed: 0 },
      active_books: [{ name: 'Confirmed title', stage: 'Reading library record' }],
      active_overflow: 0,
      recent_completions: [],
      throughput_per_minute: 0,
      started_at: 100,
      updated_at: 100,
      completed_at: null,
      total: 1,
      dismissible: false,
    }
    const initial: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
      presentation: initialPresentation,
    }
    const confirmed: PreparationView = {
      ...initial,
      presentation: { ...initialPresentation, updated_at: 101 },
    }
    let heldAborted = false
    let releaseHeld: (value: PreparationView) => void = () => undefined
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn((signal?: AbortSignal) => {
        const request = vi.mocked(http.getPreparation).mock.calls.length
        if (request === 1) return Promise.resolve(initial)
        if (request === 2)
          return new Promise<PreparationView>((resolve, reject) => {
            releaseHeld = resolve
            signal?.addEventListener('abort', () => {
              heldAborted = true
              reject(new DOMException('aborted', 'AbortError'))
            })
          })
        if (request === 3) return Promise.reject(new ApiError(503, 'unavailable'))
        return Promise.resolve(confirmed)
      }),
    }
    const { queryClient } = renderRoute('/library?lens=all', http, updates)
    await waitFor(() => expect(queryClient.getQueryData(['review-preparation'])).toBe(initial))
    await screen.findByRole('button', { name: /^Preparing libraries\s*(This run|Reconnecting)/u })
    // Finish the real lazy route mount before controlling the recovery cadence.
    vi.useFakeTimers()
    onTestFinished(() => {
      vi.useRealTimers()
    })
    const debtHistory: boolean[] = []
    const preparationActions: string[] = []
    const stopObservingDebt = queryClient.getQueryCache().subscribe((event) => {
      if (event.query.queryHash === '["review-preparation-invalidation-debt"]')
        debtHistory.push(
          queryClient.getQueryData(['review-preparation-invalidation-debt']) === true,
        )
      if (event.query.queryHash === '["review-preparation"]' && event.type === 'updated')
        preparationActions.push(
          `${event.action.type}:${'manual' in event.action ? String(event.action.manual) : '-'}:${event.query.state.fetchStatus}`,
        )
    })

    act(() => updates.setState('degraded'))
    act(() => updates.setState('live'))
    await act(() => vi.advanceTimersByTimeAsync(0))
    expect(http.getPreparation).toHaveBeenCalledTimes(2)
    act(() => updates.announce({ sequence: 1, subject: null, topic: 'preparation' }))

    const query = queryClient
      .getQueryCache()
      .find({ queryKey: ['review-preparation'], exact: true })
    if (!query) throw new Error('preparation query required')
    await act(() => vi.advanceTimersByTimeAsync(coalesceMilliseconds))
    expect(hasBackgroundDebt(queryClient, query)).toBe(true)
    expect(heldAborted).toBe(false)
    await act(async () => releaseHeld(initial))
    await act(() => vi.advanceTimersByTimeAsync(coalesceMilliseconds))
    expect(http.getPreparation).toHaveBeenCalledTimes(3)
    expect(query.state.status).toBe('error')
    expect(heldAborted).toBe(false)
    expect(queryClient.getQueryData(['review-preparation-invalidation-debt'])).toBe(true)
    expect(screen.getByText(/^Reconnecting…$/u)).toBeVisible()
    expect(queryClient.getQueryData(['review-preparation'])).toBe(initial)
    expect(debtHistory).not.toContain(false)

    await act(() => vi.advanceTimersByTimeAsync(1_499))
    expect(http.getPreparation).toHaveBeenCalledTimes(3)
    expect(queryClient.getQueryData(['review-preparation-invalidation-debt'])).toBe(true)
    await act(() => vi.advanceTimersByTimeAsync(1))
    expect(http.getPreparation).toHaveBeenCalledTimes(4)
    expect(queryClient.getQueryData(['review-preparation'])).toBe(confirmed)
    expect(preparationActions.at(-1)).toBe('success:undefined:idle')
    expect(queryClient.getQueryData(['review-preparation-invalidation-debt'])).toBe(false)
    expect(queryClient.getQueryData(['review-preparation'])).toBe(confirmed)
    stopObservingDebt()
  })

  it('does not discharge reconnect debt from a cancellation state restoration', async () => {
    const updates = createLiveStream()
    const initial: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi
        .fn<ReviewHttp['getPreparation']>()
        .mockResolvedValueOnce(initial)
        .mockImplementation(() => new Promise<PreparationView>(() => undefined)),
    }
    const { queryClient } = renderRoute('/library?lens=all', http, updates)
    await waitFor(() => expect(queryClient.getQueryData(['review-preparation'])).toBe(initial))

    act(() => updates.setState('degraded'))
    act(() => updates.setState('live'))
    await waitFor(() => expect(http.getPreparation).toHaveBeenCalledTimes(2))
    act(() => {
      const preparation = queryClient
        .getQueryCache()
        .find<PreparationView>({ queryKey: ['review-preparation'] })
      if (!preparation) throw new Error('preparation query must exist')
      preparation.setState({ ...preparation.state, fetchStatus: 'idle', status: 'success' })
    })

    expect(queryClient.getQueryData(['review-preparation-invalidation-debt'])).toBe(true)
  })

  it('supersedes a held degraded poll with a distinct live confirmation read', async () => {
    const stateListeners = new Set<(state: LiveStreamState) => void>()
    let streamState: LiveStreamState = 'degraded'
    let hasBeenLive = false
    const updates: LiveUpdateStream & { setState: (state: LiveStreamState) => void } = {
      get state() {
        return streamState
      },
      get hasBeenLive() {
        return hasBeenLive
      },
      subscribe: () => () => undefined,
      observeState: (listener) => {
        stateListeners.add(listener)
        return () => stateListeners.delete(listener)
      },
      close: () => undefined,
      setState: (state) => {
        streamState = state
        if (state === 'live') hasBeenLive = true
        for (const listener of [...stateListeners]) listener(state)
      },
    }
    const degraded: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: true,
      libraries: [],
    }
    const confirmedLive = { ...degraded, actionable: true, paused: false }
    let releaseDegraded: (value: PreparationView) => void = () => undefined
    let degradedAborted = false
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn((signal?: AbortSignal) => {
        const request = vi.mocked(http.getPreparation).mock.calls.length
        if (request === 1)
          return new Promise<PreparationView>((resolve) => {
            releaseDegraded = resolve
            signal?.addEventListener('abort', () => {
              degradedAborted = true
            })
          })
        return Promise.resolve(confirmedLive)
      }),
    }
    const { queryClient } = renderRoute('/library?lens=all', http, updates)
    await waitFor(() => expect(http.getPreparation).toHaveBeenCalledOnce())
    act(() => updates.setState('live'))

    await waitFor(() => expect(http.getPreparation).toHaveBeenCalledTimes(2))
    expect(degradedAborted).toBe(true)
    expect(queryClient.getQueryData(['review-preparation'])).toBe(confirmedLive)
    await act(async () => releaseDegraded(degraded))
    expect(queryClient.getQueryData(['review-preparation'])).toBe(confirmedLive)
  })

  it('says the stream is down only once it has stayed down', async () => {
    vi.useFakeTimers()
    try {
      const stateListeners = new Set<(state: LiveStreamState) => void>()
      const stream: { state: LiveStreamState } = { state: 'degraded' }
      const updates: LiveUpdateStream = {
        get state() {
          return stream.state
        },
        subscribe: () => () => undefined,
        observeState(listener) {
          stateListeners.add(listener)
          return () => stateListeners.delete(listener)
        },
        close: () => undefined,
      }
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const router = createApplicationRouter(
        createHttp(),
        queryClient,
        createMemoryHistory({ initialEntries: ['/library?lens=all'] }),
        updates,
      )
      render(
        <QueryClientProvider client={queryClient}>
          <RouterProvider router={router} />
        </QueryClientProvider>,
      )
      await act(async () => {
        await vi.advanceTimersByTimeAsync(200)
      })

      // A momentary reconnect is not news, so the first second is silent.
      expect(screen.queryByText('Reconnecting…')).toBeNull()
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_200)
      })
      expect(screen.getByText('Reconnecting…')).toBeVisible()

      await act(async () => {
        stream.state = 'live'
        for (const listener of [...stateListeners]) listener(stream.state)
        await vi.advanceTimersByTimeAsync(200)
      })
      expect(screen.queryByText('Reconnecting…')).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('Theme rule', () => {
  const systemDark = () =>
    vi.stubGlobal(
      'matchMedia',
      vi.fn((query: string) => ({
        matches: query === '(prefers-color-scheme: dark)',
        media: query,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    )
  afterEach(() => {
    document.cookie = 'ml_theme=; Path=/; Max-Age=0'
    delete document.documentElement.dataset.theme
  })

  it('follows a dark system preference when no theme is saved', async () => {
    systemDark()
    renderRoute('/library?lens=all')
    const toggle = await screen.findByRole('button', { name: 'Use light mode' })
    expect(toggle).toHaveAttribute('aria-pressed', 'true')
    expect(document.documentElement.dataset.theme).toBe('dark')
    expect(document.cookie).not.toContain('ml_theme=')
    await userEvent.setup().click(toggle)
    expect(document.documentElement.dataset.theme).toBe('light')
    expect(document.cookie).toContain('ml_theme=light')
  })

  it('shows the theme switch and Sign out as icons with their names and tooltips (#1494)', async () => {
    document.cookie = 'ml_theme=light; Path=/'
    renderRoute('/library?lens=all')
    const theme = await screen.findByRole('button', { name: 'Use dark mode' })
    const signOut = screen.getByRole('button', { name: 'Sign out' })
    for (const button of [theme, signOut]) {
      expect(button.querySelector('svg')).toHaveAttribute('aria-hidden', 'true')
      const tooltip = button.querySelector('.masthead-tooltip')
      expect(tooltip).toHaveAttribute('aria-hidden', 'true')
      // The tooltip is the only text, and it says the name.
      expect(button).toHaveTextContent(tooltip?.textContent ?? '', { normalizeWhitespace: true })
      expect(tooltip?.textContent).toBe(button.getAttribute('aria-label'))
    }
    expect(theme).not.toHaveTextContent(/^(Light|Dark)/u)
  })

  it('keeps a saved choice over the system preference', async () => {
    systemDark()
    document.cookie = 'ml_theme=light; Path=/'
    renderRoute('/library?lens=all')
    expect(await screen.findByRole('button', { name: 'Use dark mode' })).toHaveAttribute(
      'aria-pressed',
      'false',
    )
    expect(document.documentElement.dataset.theme).toBe('light')
  })

  // A system that changes while the page is open, with listeners that work.
  const liveSystem = () => {
    type Listener = (event: { matches: boolean }) => void
    const listeners = new Set<Listener>()
    const dark = {
      matches: false,
      media: '(prefers-color-scheme: dark)',
      addEventListener: (_type: string, listener: Listener) => listeners.add(listener),
      removeEventListener: (_type: string, listener: Listener) => listeners.delete(listener),
    }
    vi.stubGlobal(
      'matchMedia',
      vi.fn((query: string) =>
        query === dark.media
          ? dark
          : {
              matches: false,
              media: query,
              addEventListener: vi.fn(),
              removeEventListener: vi.fn(),
            },
      ),
    )
    return {
      listeners,
      change: (matches: boolean) => {
        act(() => {
          dark.matches = matches
          listeners.forEach((listener) => {
            listener({ matches })
          })
        })
      },
    }
  }

  it('follows the system live until a choice is saved', async () => {
    const system = liveSystem()
    renderRoute('/library?lens=all')
    await screen.findByRole('button', { name: 'Use dark mode' })
    expect(document.documentElement.dataset.theme).toBe('light')
    system.change(true)
    expect(document.documentElement.dataset.theme).toBe('dark')
    expect(screen.getByRole('button', { name: 'Use light mode' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    await userEvent.setup().click(screen.getByRole('button', { name: 'Use light mode' }))
    expect(document.cookie).toContain('ml_theme=light')
    system.change(true)
    expect(document.documentElement.dataset.theme).toBe('light')
    cleanup()
    expect(system.listeners.size).toBe(0)
  })

  it('leaves a saved choice alone when the system changes', async () => {
    const system = liveSystem()
    document.cookie = 'ml_theme=light; Path=/'
    renderRoute('/library?lens=all')
    await screen.findByRole('button', { name: 'Use dark mode' })
    system.change(true)
    expect(document.documentElement.dataset.theme).toBe('light')
  })

  it('keeps the masthead switch and the Settings choice in step on one page (#1341)', async () => {
    const system = liveSystem()
    const user = userEvent.setup()
    const { view: settingsView } = await import('./settingsFixtures')
    const http: ReviewHttp = { ...createHttp(), getSettings: vi.fn(async () => settingsView()) }
    renderRoute('/settings?group=appearance', http)
    const choice = within(await screen.findByRole('group', { name: 'Theme' }))
    const pressed = () => choice.getByRole('button', { pressed: true }).textContent
    expect(pressed()).toBe('Follow system')

    await user.click(screen.getByRole('button', { name: 'Use dark mode' }))
    expect(pressed()).toBe('Dark')
    await user.click(screen.getByRole('button', { name: 'Use light mode' }))
    expect(pressed()).toBe('Light')

    await user.click(choice.getByRole('button', { name: 'Dark' }))
    expect(screen.getByRole('button', { name: 'Use light mode' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    await user.click(choice.getByRole('button', { name: 'Follow system' }))
    expect(screen.getByRole('button', { name: 'Use dark mode' })).toHaveAttribute(
      'aria-pressed',
      'false',
    )
    system.change(true)
    expect(screen.getByRole('button', { name: 'Use light mode' })).toBeVisible()
    expect(pressed()).toBe('Follow system')
    expect(document.cookie).not.toContain('ml_theme')
    cleanup()
    expect(system.listeners.size).toBe(0)
  })
})

it('says only that a route is loading, with no eyebrow above it (#1286, #1765)', () => {
  // The pending state the shell shows while a route's code loads names the
  // page, in plain words and without a label stacked over the heading.
  render(<RoutePending title="Policy" />)
  const heading = screen.getByRole('heading', { level: 1, name: 'Loading policy…' })
  expect(heading).toBeVisible()
  expect(heading.closest('[aria-busy="true"]')).not.toBeNull()
  expect(heading.closest('[aria-busy="true"]')?.querySelector('.eyebrow')).toBeNull()
  expect(screen.queryByText('Private workspace')).toBeNull()
  expect(screen.queryByText('Authenticated review')).toBeNull()
})

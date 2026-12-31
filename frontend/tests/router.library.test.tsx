import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { RouterProvider, createMemoryHistory } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeAll, describe, expect, it, onTestFinished, vi } from 'vitest'

import {
  ApiError,
  BuildMismatchError,
  CsrfRenewedError,
  EMPTY_TARGET_TEXT,
  UncertainMutationError,
  mapCoverConsideration,
} from '../src/api/http'
import labsWire from './wire/get-reviewer-access-labs.200.json'
import descriptionAdviceFixture from './descriptionAdviceFixture.json'
import {
  coalesceMilliseconds,
  libraryRefreshMilliseconds,
  ownerIdleMilliseconds,
} from '../src/liveInvalidation'
import { UNOFFERED_DISSENT_TEXT } from '../src/fieldReasons'
import { descriptionAdviceStatus } from '../src/descriptionAdviceStatus'
import { reconciliationKey } from '../src/reviewDecisionController'
import { sourceStatusLabels } from '../src/labels'
import { advancePresentationSettled } from '../src/reviewAdvancePresentation'
import type {
  AttentionSearch,
  CaseDetailView,
  DecisionCommand,
  FieldCause,
  LibrarySearch,
  LibraryProgressView,
  LibraryView,
  LibraryWorkView,
  PreparationView,
  ProviderThrottleEntry,
  ProviderThrottlingView,
  ReviewHttp,
  ReviewerAccessView,
  ReviewerLabAccessView,
  TargetDestination,
} from '../src/api/http'
import { detailQuery, createApplicationRouter, normalizeLibrarySearch } from '../src/router'
import {
  activity,
  consentOf,
  createHttp,
  createLiveStream,
  detail,
  idlePreparation,
  library,
  permissionReadiness,
  readCaseDetail,
  recordedAcknowledgement,
  renderRoute,
  wholeText,
  loadRouteModules,
  noLimitSpending,
} from './fixtures'
import { formatWhen } from '../src/dates'
import {
  choiceContext,
  coverCandidate,
  coverConsideration,
  coverIdentity,
  coverPolicyReport,
} from './wireFixtures'

// A finished run's status line says when it finished, as Library reads a
// recorded time (#1765).
const finishedLine = (seconds: number) => `Finished ${formatWhen(seconds, new Date())}`
import { view as settingsView } from './settingsFixtures'

beforeAll(loadRouteModules)

// jsdom has no native dialog methods; real focus trapping/Escape are browser proof.
Object.defineProperties(HTMLDialogElement.prototype, {
  showModal: {
    configurable: true,
    value(this: HTMLDialogElement) {
      this.setAttribute('open', '')
    },
  },
  close: {
    configurable: true,
    value(this: HTMLDialogElement) {
      this.removeAttribute('open')
    },
  },
})

it('keeps the active search caret through debounced Library URL changes', async () => {
  const user = userEvent.setup()
  const { router } = renderRoute('/library?lens=all', createHttp())
  // Library's first render can pass the default second when the whole suite
  // runs at once; on main too, it failed only there, at this first find.
  const search = await screen.findByRole('searchbox', {}, { timeout: 4_000 })
  await user.click(search)
  await user.keyboard('synthetic')
  await waitFor(() => expect(router.state.location.search.q).toBe('synthetic'))
  expect(search).toHaveFocus()
  await user.keyboard('{ArrowLeft}{Backspace}')
  await waitFor(() => expect(router.state.location.search.q).toBe('synthetc'))
  expect(search).toHaveFocus()
  expect(search).toHaveProperty('selectionStart', 7)
  expect(search).toHaveProperty('selectionEnd', 7)
  await user.clear(search)
  await user.type(search, 'replacement')
  await waitFor(() => expect(router.state.location.search.q).toBe('replacement'))
  await user.click(screen.getByRole('button', { name: 'Clear search text' }))
  expect(search).toHaveFocus()
  await waitFor(() => expect(router.state.location.search.q).toBeUndefined())
  expect(screen.getByText('1 work', { selector: '[role=status]' })).toHaveAttribute(
    'role',
    'status',
  )
  expect(screen.getByText('1 work', { selector: '[role=status]' })).toHaveAttribute(
    'aria-live',
    'polite',
  )
})

it('keeps resync debt with its exact collection while search and cursor replace old requests', async () => {
  const user = userEvent.setup()
  const reads: {
    resolve: (value: LibraryView) => void
    signal: AbortSignal | undefined
    search: LibrarySearch
  }[] = []
  const http = createHttp()
  let first = true
  http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(async (search, signal) => {
    if (first) {
      first = false
      return library
    }
    return new Promise((resolve) => reads.push({ resolve, signal, search }))
  })
  const updates = createLiveStream()
  const { router, queryClient } = renderRoute('/library?lens=all&preview=case-1', http, updates)
  expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()
  await act(async () => {
    void queryClient.invalidateQueries({ queryKey: ['library'] })
  })
  await waitFor(() => expect(reads).toHaveLength(1))
  const resync = async () =>
    act(async () => {
      updates.announce({ sequence: 0, subject: null, topic: 'resync' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    })
  await resync()
  expect(reads).toHaveLength(1)
  expect(reads[0]?.signal?.aborted).toBe(false)
  const search = screen.getByRole('searchbox')
  await user.click(search)
  // One input, so a slow runner's gap between keys cannot let the search's
  // debounce send part of the word as a read of its own.
  await user.paste('later')
  await waitFor(() => expect(reads).toHaveLength(2))
  // The unsearched read is the library summary, which the toolbar still needs.
  expect(reads[0]?.search.q).toBeUndefined()
  expect(reads[0]?.signal?.aborted).toBe(false)
  expect(reads[1]?.search.q).toBe('later')
  expect(search).toHaveFocus()
  await resync()
  expect(reads).toHaveLength(2)
  expect(reads[1]?.signal?.aborted).toBe(false)
  await act(async () =>
    router.navigate({
      to: '/library',
      search: { lens: 'all', preview: 'case-1', q: 'later', cursor: 'second' },
    }),
  )
  await waitFor(() => expect(reads).toHaveLength(3))
  expect(reads[1]?.signal?.aborted).toBe(true)
  await resync()
  const work = library.works[0]
  if (!work) throw new Error('public work fixture required')
  const result = { ...library, works: [{ ...work, title: 'Current result' }] }
  await act(async () => {
    reads[0]?.resolve({ ...library, works: [{ ...work, title: 'Obsolete result' }] })
    reads[1]?.resolve({ ...library, works: [{ ...work, title: 'Obsolete result' }] })
    reads[2]?.resolve(result)
  })
  expect(await screen.findByRole('heading', { name: 'Current result' })).toBeVisible()
  expect(screen.queryByText('Obsolete result')).toBeNull()
  // Each collection settles its own resync debt once: the summary and this page.
  await waitFor(() => expect(reads).toHaveLength(5))
  expect(reads.slice(3).map((read) => [read.search.q, read.search.cursor])).toEqual([
    [undefined, undefined],
    ['later', 'second'],
  ])
  await act(async () => {
    reads[3]?.resolve(library)
    reads[4]?.resolve(result)
  })
  expect(router.state.location.search).toMatchObject({
    q: 'later',
    cursor: 'second',
    preview: 'case-1',
  })
  expect(http.getLibrary).toHaveBeenCalledTimes(6)
})

// One connected library, so the list fills from its first scan by itself.
const connectedPreparation: PreparationView = {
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
}

it.each([
  ['/library?lens=all', true, 'No works yet.', false],
  ['/library?lens=not_matched', true, 'No works here.', false],
  ['/library?lens=not_matched', false, 'No works here.', false],
  ['/library?lens=all&q=needle', true, 'No works match this search.', true],
  ['/library?lens=all&q=needle', false, 'No works match this search.', true],
] as const)(
  'says an empty Works list at %s (library connected: %s) in one line (#1765)',
  async (path, connected, line, clear) => {
    const { queryClient } = renderRoute(path, {
      ...createHttp(),
      getPreparation: vi.fn(async () => (connected ? connectedPreparation : idlePreparation)),
      getLibrary: vi.fn(async (search: LibrarySearch) => ({
        ...library,
        lens: search.lens,
        counts: { attention: 0, all: 0, clear: 0, notMatched: 0, failed: 0, flagged: 0, new: 0 },
        works: [],
      })),
    })
    await waitFor(() => expect(queryClient.getQueryData(['review-preparation'])).toBeDefined())
    const empty = (await screen.findByText(line)).closest('.empty-copy')
    if (!(empty instanceof HTMLElement)) throw new Error('the empty Works line is required')
    expect(empty.textContent).toBe(clear ? `${line}Clear search` : line)
    expect(Boolean(within(empty).queryByRole('button', { name: 'Clear search' }))).toBe(clear)
    expect(within(empty).queryByRole('link')).toBeNull()
  },
)

it('names Settings as the way to fill Works when no library is connected (#1765)', async () => {
  const { queryClient } = renderRoute('/library?lens=all', {
    ...createHttp(),
    getPreparation: vi.fn(async () => idlePreparation),
    getLibrary: vi.fn(async (search: LibrarySearch) => ({
      ...library,
      lens: search.lens,
      counts: { attention: 0, all: 0, clear: 0, notMatched: 0, failed: 0, flagged: 0, new: 0 },
      works: [],
    })),
  })
  await waitFor(() =>
    expect(queryClient.getQueryData(['review-preparation'])).toEqual(idlePreparation),
  )
  const empty = (await screen.findByText(/^No works yet\. Add a library in/u)).closest(
    '.empty-copy',
  )
  if (!(empty instanceof HTMLElement)) throw new Error('the empty Works line is required')
  expect(empty.textContent).toBe('No works yet. Add a library in Settings.')
  const settings = within(empty).getByRole('link', { name: 'Settings' })
  expect(settings).toHaveAttribute('href', '/settings?group=libraries')
  expect(within(empty).queryByRole('button', { name: 'Clear search' })).toBeNull()
})

it('retries unavailable Works while the Library shell remains usable', async () => {
  const user = userEvent.setup()
  // Library opens once the handoff's read settles, and opening retries a read
  // that failed meanwhile, so the failure is shown only once it recurs.
  const getLibrary = vi
    .fn()
    .mockRejectedValueOnce(new Error('temporary Library failure'))
    .mockRejectedValueOnce(new Error('temporary Library failure'))
    .mockResolvedValue(library)
  renderRoute('/library?lens=all', { ...createHttp(), getLibrary })
  expect(
    await screen.findByText(
      'Works could not be loaded. If trying again does not help, restart Mechanical Librarian.',
    ),
  ).toBeVisible()
  const failedReads = getLibrary.mock.calls.length
  await user.click(screen.getByRole('button', { name: 'Try again' }))
  expect(await screen.findByRole('heading', { name: 'Library' })).toBeVisible()
  expect(getLibrary.mock.calls.length).toBeGreaterThan(failedReads)
  await waitFor(() =>
    expect(
      screen.queryByText(
        'Works could not be loaded. If trying again does not help, restart Mechanical Librarian.',
      ),
    ).toBeNull(),
  )
})

it.each(['mismatch', 'success', 'held read'] as const)(
  'moves focus to what replaces the Works Try again after a %s (#1742)',
  async (outcome) => {
    const user = userEvent.setup()
    let pressed = false
    let release: () => void = () => undefined
    const getLibrary = vi.fn<ReviewHttp['getLibrary']>(async () => {
      if (!pressed) throw new ApiError(503, 'unavailable')
      if (outcome === 'mismatch') throw new BuildMismatchError()
      if (outcome === 'held read')
        await new Promise<void>((resolve) => {
          release = resolve
        })
      return library
    })
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary })
    const list = await waitFor(() => {
      const found = document.querySelector<HTMLElement>('.library-work-list')
      if (!found) throw new Error('the works list is required')
      return found
    })
    await within(list).findByText(/^Works could not be loaded\./u)
    pressed = true
    await user.click(within(list).getByRole('button', { name: 'Try again' }))
    if (outcome === 'held read') {
      // A first-read retry renders the loading line in place of Try again.
      const loading = await within(list).findByText('Loading works…')
      expect(document.body).not.toHaveFocus()
      expect(document.activeElement).toContainElement(loading)
      release()
    }
    const target =
      outcome === 'mismatch'
        ? await within(list).findByRole('button', { name: 'Reload' })
        : await screen.findByRole('heading', { name: 'Works', level: 2 })
    await waitFor(() => expect(target).toHaveFocus())
    expect(document.body).not.toHaveFocus()
  },
)

it.each(['/library?lens=all', '/library?lens=all&q=needle'])(
  'offers a reload, not another try, when Works meet a newer build at %s',
  async (path) => {
    const getLibrary = vi.fn(async () => {
      throw new BuildMismatchError()
    })
    renderRoute(path, { ...createHttp(), getLibrary })
    const lead = await screen.findByText('Works were not loaded.', { exact: false })
    expect(lead).toBeVisible()
    expect(lead).not.toHaveAttribute('role')
    const list = document.querySelector<HTMLElement>('.library-work-list')
    if (!list) throw new Error('the works list is required')
    expect(within(list).getByRole('button', { name: 'Reload' })).toBeVisible()
    expect(
      screen.queryByText(
        'Works could not be loaded. If trying again does not help, restart Mechanical Librarian.',
      ),
    ).toBeNull()
    expect(within(list).queryByRole('button', { name: 'Try again' })).toBeNull()
  },
)

it('offers a reload for the selected work when only the Works read met a newer build', async () => {
  const http: ReviewHttp = {
    ...createHttp(),
    getLibrary: vi.fn(async () => {
      throw new BuildMismatchError()
    }),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
      throw new ApiError(503, 'unavailable')
    }),
  }
  renderRoute('/library?lens=all&preview=case-1', http)
  const lead = await screen.findByText('Selected work was not loaded.', { exact: false })
  expect(lead).toBeVisible()
  expect(lead).not.toHaveAttribute('role')
  expect(screen.queryByText(/Selected work could not be loaded\./u)).toBeNull()
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
})

const restartSentence = 'If trying again does not help, restart Mechanical Librarian.'
const restartCount = () => document.body.textContent.split(restartSentence).length - 1

it('says to restart the service once when Works, the selected work and Attention all fail (#1765)', async () => {
  const unavailable = async () => {
    throw new ApiError(503, 'unavailable')
  }
  renderRoute('/library?lens=all&preview=case-1&attention=open', {
    ...createHttp(),
    getLibrary: vi.fn(unavailable),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(unavailable),
    getAttention: vi.fn(unavailable),
  })
  const works = await screen.findByText(`Works could not be loaded. ${restartSentence}`)
  const selected = await screen.findByText(/Selected work could not be loaded\./u)
  const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
  const attention = await within(rail).findByText(/Attention could not be loaded\./u)
  expect(works).toBeVisible()
  // Each failure keeps its own Try again; only the Works failure says to restart.
  expect(selected.textContent.trim()).toBe('Selected work could not be loaded. Try again')
  expect(attention.textContent).toBe('Attention could not be loaded. Try again')
  expect(restartCount()).toBe(1)
})

it('keeps the restart sentence where a narrow layout hides the Works failure (#1765)', async () => {
  // Every width query matches: the selected work replaces the list, and the
  // Attention rail covers the workspace.
  const previousMatchMedia = window.matchMedia
  vi.stubGlobal(
    'matchMedia',
    vi.fn(() => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })),
  )
  onTestFinished(() => {
    vi.stubGlobal('matchMedia', previousMatchMedia)
  })
  const unavailable = async () => {
    throw new ApiError(503, 'unavailable')
  }
  renderRoute('/library?lens=all&preview=case-1&attention=open', {
    ...createHttp(),
    getLibrary: vi.fn(unavailable),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(unavailable),
    getAttention: vi.fn(unavailable),
  })
  await screen.findByText(`Works could not be loaded. ${restartSentence}`)
  const selected = await screen.findByText(/Selected work could not be loaded\./u)
  const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
  const attention = await within(rail).findByText(/Attention could not be loaded\./u)
  expect(selected.textContent.trim()).toBe(
    `Selected work could not be loaded. ${restartSentence} Try again`,
  )
  expect(attention.textContent).toBe(`Attention could not be loaded. ${restartSentence} Try again`)
})

it('says to restart the service on the selected work when only it fails (#1765)', async () => {
  renderRoute('/library?lens=all&preview=case-1', {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
      throw new ApiError(503, 'unavailable')
    }),
  })
  const selected = await screen.findByText(/Selected work could not be loaded\./u)
  expect(selected.textContent.trim()).toBe(
    `Selected work could not be loaded. ${restartSentence} Try again`,
  )
  expect(screen.queryByText(/Works could not be loaded\./u)).toBeNull()
  expect(restartCount()).toBe(1)
})

it('moves focus to Reload when a selected-work retry meets a newer build (#1288)', async () => {
  const user = userEvent.setup()
  let retried = false
  const http: ReviewHttp = {
    ...createHttp(),
    getLibrary: vi.fn(async () => {
      if (retried) throw new BuildMismatchError()
      throw new ApiError(503, 'unavailable')
    }),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
      throw new ApiError(503, 'unavailable')
    }),
  }
  renderRoute('/library?lens=all&preview=case-1', http)
  const failure = await screen.findByText(/Selected work could not be loaded\./u)
  retried = true
  await user.click(within(failure).getByRole('button', { name: 'Try again' }))
  // The retry removes Try again; the failed read focuses the control that
  // replaces it, which on a newer build is the reload.
  await screen.findByText('Selected work was not loaded.', {
    exact: false,
  })
  const workspace = document.querySelector<HTMLElement>('#main-content .workspace-detail')
  if (!workspace) throw new Error('the selected work workspace is required')
  await waitFor(() =>
    expect(within(workspace).getByRole('button', { name: 'Reload' })).toHaveFocus(),
  )
  expect(document.body).not.toHaveFocus()
})

it('moves focus to Reload when both selected-work reads meet a newer build, the case first (#1288)', async () => {
  const user = userEvent.setup()
  let retried = false
  let releaseWorks: () => void = () => undefined
  const http: ReviewHttp = {
    ...createHttp(),
    getLibrary: vi.fn(async () => {
      if (!retried) throw new ApiError(503, 'unavailable')
      // The works read is still in flight when the case read settles stale.
      await new Promise<void>((resolve) => {
        releaseWorks = resolve
      })
      throw new BuildMismatchError()
    }),
    getAttention: vi.fn(async () => {
      if (retried) throw new BuildMismatchError()
      throw new ApiError(503, 'unavailable')
    }),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
      if (retried) throw new BuildMismatchError()
      throw new ApiError(503, 'unavailable')
    }),
  }
  renderRoute('/library?lens=all&preview=case-1', http)
  const failure = await screen.findByText(/Selected work could not be loaded\./u)
  retried = true
  await user.click(within(failure).getByRole('button', { name: 'Try again' }))
  await waitFor(() => expect(http.getCaseDetail).toHaveBeenCalledTimes(2))
  await waitFor(() => expect(http.getAttention).toHaveBeenCalledTimes(2))
  await screen.findByText('Loading selected work…')
  // The workspace holds focus while the reads are pending (#1742).
  expect(document.body).not.toHaveFocus()
  expect(document.querySelector('#main-content .workspace-detail')).toHaveFocus()
  releaseWorks()
  await screen.findByText('Selected work was not loaded.', {
    exact: false,
  })
  const workspace = document.querySelector<HTMLElement>('#main-content .workspace-detail')
  if (!workspace) throw new Error('the selected work workspace is required')
  await waitFor(() =>
    expect(within(workspace).getByRole('button', { name: 'Reload' })).toHaveFocus(),
  )
  expect(document.body).not.toHaveFocus()
})

it('moves focus to Reload when a selected detail retry meets a newer build (#1288)', async () => {
  const user = userEvent.setup()
  let retried = false
  const http: ReviewHttp = {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
      if (retried) throw new BuildMismatchError()
      throw new ApiError(503, 'unavailable')
    }),
  }
  renderRoute('/library?lens=all&preview=case-1', http)
  const failure = await screen.findByText(/Selected work could not be loaded\./u)
  retried = true
  await user.click(within(failure).getByRole('button', { name: 'Try again' }))
  await screen.findByText('Selected work was not loaded.', {
    exact: false,
  })
  const workspace = document.querySelector<HTMLElement>('#main-content .workspace-detail')
  if (!workspace) throw new Error('the selected work workspace is required')
  await waitFor(() =>
    expect(within(workspace).getByRole('button', { name: 'Reload' })).toHaveFocus(),
  )
  expect(document.body).not.toHaveFocus()
})

it('holds focus in the workspace while a selected detail retry reads (#1742)', async () => {
  const user = userEvent.setup()
  let retried = false
  let release: () => void = () => undefined
  const http: ReviewHttp = {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
      if (!retried) throw new ApiError(503, 'unavailable')
      await new Promise<void>((resolve) => {
        release = resolve
      })
      throw new BuildMismatchError()
    }),
  }
  renderRoute('/library?lens=all&preview=case-1', http)
  const failure = await screen.findByText(/Selected work could not be loaded\./u)
  retried = true
  await user.click(within(failure).getByRole('button', { name: 'Try again' }))
  await screen.findByText('Loading selected work…')
  const workspace = document.querySelector<HTMLElement>('#main-content .workspace-detail')
  if (!workspace) throw new Error('the selected work workspace is required')
  expect(document.body).not.toHaveFocus()
  expect(workspace).toHaveFocus()
  release()
  await waitFor(() =>
    expect(within(workspace).getByRole('button', { name: 'Reload' })).toHaveFocus(),
  )
})

it('keeps focus on a selected detail Try again that stays mounted while it reads and fails again (#1742)', async () => {
  const user = userEvent.setup()
  const base = createHttp()
  const updates = createLiveStream()
  let failing = false
  let release: () => void = () => undefined
  let held = false
  const http: ReviewHttp = {
    ...base,
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (...args) => {
      if (!failing) return base.getCaseDetail(...args)
      if (held)
        await new Promise<void>((resolve) => {
          release = resolve
        })
      throw new ApiError(503, 'unavailable')
    }),
  }
  renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
  expect(
    await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
  ).toBeVisible()
  // A background read of the loaded case fails: the case keeps its data, so its
  // retry stays in error, and Try again stays mounted, while it reads.
  failing = true
  await act(async () => {
    updates.announce({ sequence: 1, subject: 'case-1', topic: 'case' })
  })
  const failure = await screen.findByText(/Selected work could not be loaded\./u)
  const retry = within(failure).getByRole('button', { name: 'Try again' })
  held = true
  retry.focus()
  await user.click(retry)
  await waitFor(() => expect(http.getCaseDetail).toHaveBeenCalledTimes(3))
  expect(retry).toBeInTheDocument()
  expect(retry).toHaveFocus()
  await act(async () => {
    release()
  })
  await new Promise((resolve) => setTimeout(resolve, 50))
  expect(within(failure).getByRole('button', { name: 'Try again' })).toHaveFocus()
  expect(document.body).not.toHaveFocus()
})

it('moves focus to Reload when a lineage check outlasts a selected-work retry (#1742)', async () => {
  const user = userEvent.setup()
  let retried = false
  let released = false
  const heldWorks: (() => void)[] = []
  let releaseSuccessor: (successor: string | null) => void = () => undefined
  const updates = createLiveStream()
  const http: ReviewHttp = {
    ...createHttp(),
    getLibrary: vi.fn(async () => {
      if (!retried) throw new ApiError(503, 'unavailable')
      if (!released) await new Promise<void>((resolve) => heldWorks.push(resolve))
      throw new BuildMismatchError()
    }),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
      if (retried) throw new BuildMismatchError()
      throw new ApiError(503, 'unavailable')
    }),
    getCaseSuccessor: vi.fn(
      () =>
        new Promise<string | null>((resolve) => {
          releaseSuccessor = resolve
        }),
    ),
  }
  renderRoute('/library?lens=all&preview=case-1', http, updates)
  const failure = await screen.findByText(/Selected work could not be loaded\./u)
  retried = true
  await user.click(within(failure).getByRole('button', { name: 'Try again' }))
  expect(await screen.findByText('Loading selected work…')).toBeVisible()
  // A Library update with no subject starts a lineage check while the retry reads.
  await act(async () => {
    updates.announce({ sequence: 1, subject: null, topic: 'library' })
  })
  await waitFor(() => expect(http.getCaseSuccessor).toHaveBeenCalled())
  await act(async () => {
    released = true
    for (const release of heldWorks) release()
  })
  // Every read has failed, but the check still shows the work as loading.
  expect(screen.getByText('Loading selected work…')).toBeVisible()
  await act(async () => {
    releaseSuccessor(null)
  })
  const workspace = document.querySelector<HTMLElement>('#main-content .workspace-detail')
  if (!workspace) throw new Error('the selected work workspace is required')
  const reload = await within(workspace).findByRole('button', {
    name: 'Reload',
  })
  await waitFor(() => expect(reload).toHaveFocus())
  expect(document.body).not.toHaveFocus()
})

it('holds Library in its pending state until the handoff consent read settles', async () => {
  let release: (value: ReturnType<typeof consentOf>) => void = () => undefined
  const getActivityConsent = vi.fn(
    () =>
      new Promise<ReturnType<typeof consentOf>>((resolve) => {
        release = resolve
      }),
  )
  renderRoute('/library?lens=all', { ...createHttp(), getActivityConsent })
  expect(await screen.findByRole('heading', { level: 1, name: 'Loading library…' })).toBeVisible()
  await waitFor(() => expect(getActivityConsent).toHaveBeenCalledTimes(1))
  expect(screen.queryByRole('heading', { name: 'Library' })).toBeNull()
  await act(async () => {
    release(consentOf(activity()))
    await Promise.resolve()
  })
  expect(await screen.findByRole('heading', { name: 'Library' })).toBeVisible()
  expect(screen.queryByRole('heading', { name: 'Loading library…' })).toBeNull()
  // A failed read settles too, and Library shows without the notice.
  cleanup()
  const getFailingConsent = vi.fn(async () => {
    throw new Error('consent unavailable')
  })
  renderRoute('/library?lens=all', { ...createHttp(), getActivityConsent: getFailingConsent })
  expect(await screen.findByRole('heading', { name: 'Library' })).toBeVisible()
  expect(document.querySelector('.cm-library-handoff')).toBeNull()
  expect(getFailingConsent.mock.calls.length).toBeLessThanOrEqual(2)
})

it('holds Library pending for the library names a consented handoff states', async () => {
  const consented = activity({
    capabilities: [
      {
        connection: 'primary',
        library: 'fiction',
        state: 'allowed' as const,
        destinations: [
          {
            consented: true,
            destination: 'title' as const,
            prepared: 2,
            state: 'allowed' as const,
          },
        ],
      },
    ],
    waiting: {
      applying: 0,
      awaiting_permission: 0,
      awaiting_preparation: 0,
      held_for_recovery: 0,
      retrying: 0,
      scheduled: 2,
    },
  })
  let release: (value: ReturnType<typeof settingsView>) => void = () => undefined
  const getSettings = vi.fn(
    () =>
      new Promise<ReturnType<typeof settingsView>>((resolve) => {
        release = resolve
      }),
  )
  renderRoute('/library?lens=all', {
    ...createHttp(),
    getActivityConsent: vi.fn(async () => consentOf(consented)),
    getSettings,
  })
  await waitFor(() => expect(getSettings).toHaveBeenCalled())
  expect(screen.getByRole('heading', { level: 1, name: 'Loading library…' })).toBeVisible()
  expect(screen.queryByRole('heading', { name: 'Library' })).toBeNull()
  await act(async () => {
    release(settingsView())
    await Promise.resolve()
  })
  // The works and the notice arrive together.
  expect(await screen.findByRole('heading', { name: 'Library' })).toBeVisible()
  expect(document.querySelector('.cm-library-handoff')).not.toBeNull()
  // A names read that fails falls through: Library opens without waiting on it.
  cleanup()
  const getFailingSettings = vi.fn(async () => {
    throw new Error('settings unavailable')
  })
  renderRoute('/library?lens=all', {
    ...createHttp(),
    getActivityConsent: vi.fn(async () => consentOf(consented)),
    getSettings: getFailingSettings,
  })
  expect(await screen.findByRole('heading', { name: 'Library' })).toBeVisible()
  // Open, it stays open: the notice's own read of the names never loops.
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 300))
  })
  expect(screen.getByRole('heading', { name: 'Library' })).toBeVisible()
  expect(getFailingSettings.mock.calls.length).toBeGreaterThan(0)
  expect(getFailingSettings.mock.calls.length).toBeLessThanOrEqual(3)
})

const terminalPreparation = (
  runId: string,
  updatedAt = 101,
): PreparationView & { presentation: NonNullable<PreparationView['presentation']> } => ({
  ...idlePreparation,
  schema_version: 'review-preparation-v3',
  recovery_required: false,
  active: false,
  actionable: true,
  paused: false,
  libraries: [],
  connections: [],
  presentation: {
    run_id: runId,
    state: 'completed_with_failures',
    triggers: [
      {
        trigger: 'manual_scan',
        accepted_count: 1,
        first_accepted_at: 100,
        last_accepted_at: 100,
      },
    ],
    passage: {
      read: 1,
      searches_finished: 1,
      compared: 1,
      checked: 1,
      ready: 1,
      failed: 1,
    },
    active_books: [],
    active_overflow: 0,
    recent_completions: [{ name: 'Finished title', outcome: 'failed', completed_at: 101 }],
    throughput_per_minute: 1,
    started_at: 100,
    updated_at: updatedAt,
    completed_at: 101,
    total: 1,
    dismissible: true,
    now: { ready: 1, recorded: 0, not_matched: 0, failed: 1, in_progress: 0, scan_ids: [] },
  },
})

it('keeps Attention in the Library search scope with its own cursor', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  const item = {
    id: 'case-1',
    destination: 'title' as const,
    title: 'Scoped work',
    authors: [],
    library: 'Books',
    mediaKind: 'epub' as const,
    notices: [],
    provenance: [],
    workAttentionCount: 1,
  }
  http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ q, cursor }) => ({
    total: q === 'none' ? 0 : 1,
    items:
      q === 'none' ? [] : [cursor ? { ...item, id: 'case-2', title: 'Later scoped work' } : item],
    ...(cursor ? {} : { nextCursor: 'attention-page-2' }),
  }))
  const { router } = renderRoute(
    '/library?lens=all&q=needle&cursor=library-page&attention=open',
    http,
  )
  expect(await screen.findByRole('button', { name: /^Title · .*, Scoped work$/u })).toBeVisible()
  expect(http.getAttention).toHaveBeenCalledWith(
    { q: 'needle', cursor: undefined },
    expect.any(AbortSignal),
    'foreground',
  )
  await user.click(screen.getByRole('button', { name: 'Load more attention' }))
  expect(
    await screen.findByRole('button', { name: /^Title · .*, Later scoped work$/u }),
  ).toBeVisible()
  expect(http.getAttention).toHaveBeenCalledWith(
    { q: 'needle', cursor: 'attention-page-2' },
    expect.any(AbortSignal),
    'foreground',
  )
  await user.click(screen.getByRole('button', { name: 'Close' }))
  await user.clear(screen.getByRole('searchbox'))
  await user.type(screen.getByRole('searchbox'), 'none')
  await waitFor(() => expect(router.state.location.search.q).toBe('none'))
  expect(router.state.location.search.cursor).toBeUndefined()
  expect(router.state.location.search.attentionCursor).toBeUndefined()
  await user.click(screen.getByRole('button', { name: /^Attention /u }))
  await waitFor(() =>
    expect(http.getAttention).toHaveBeenCalledWith(
      { q: 'none', cursor: undefined },
      expect.any(AbortSignal),
      'foreground',
    ),
  )
  expect(screen.queryByRole('button', { name: /^Title · .*, Scoped work$/u })).toBeNull()
  expect(screen.queryByRole('button', { name: /^Title · .*, Later scoped work$/u })).toBeNull()
})

// The shell moves focus to the route a frame after it is ready, unless focus
// has moved since. A choice made inside that frame whose control re-renders
// returns focus to the body, so the route takes it from the control the test
// expects; a test that acts at once waits for the route to settle (#1552).
const routeSettled = () =>
  waitFor(() =>
    expect(document.getElementById('main-content')).toHaveAttribute(
      'data-restored-path',
      '/library',
    ),
  )

describe('Library route', () => {
  it('retains a setup handoff until the first authoritative preparation snapshot selects it', async () => {
    const runId = `preparation_run_${'9'.repeat(64)}`
    const confirmed = terminalPreparation(runId)
    let release!: (value: PreparationView) => void
    const http = createHttp()
    http.getPreparation = vi.fn<ReviewHttp['getPreparation']>(
      () =>
        new Promise<PreparationView>((resolve) => {
          release = resolve
        }),
    )
    const { router } = renderRoute(`/library?lens=all&preparation=${runId}`, http)

    await waitFor(() => expect(release).toBeTypeOf('function'))
    expect(router.state.location.search).toMatchObject({ preparation: runId })
    expect(
      screen.queryByRole('heading', { name: 'Preparation completed with failures' }),
    ).toBeNull()

    await act(async () => release(confirmed))
    expect(
      await screen.findByText(wholeText(finishedLine(101)), {
        selector: '.preparation-run-state',
      }),
    ).toBeVisible()
    expect(router.state.location.search).toMatchObject({ preparation: runId })
    await waitFor(() =>
      expect(
        screen.getByRole('heading', { name: 'Preparation completed with failures' }),
      ).toHaveFocus(),
    )
    expect(http.getPreparation).toHaveBeenCalledTimes(1)
  })

  it('lets the preparation status line speak instead of the whole detail (#1288)', async () => {
    const runId = `preparation_run_${'7'.repeat(64)}`
    const http = createHttp()
    http.getPreparation = vi
      .fn<ReviewHttp['getPreparation']>()
      .mockResolvedValue(terminalPreparation(runId))
    renderRoute(`/library?lens=all&preparation=${runId}`, http)
    const state = await screen.findByText(wholeText(finishedLine(101)), {
      selector: '.preparation-run-state',
    })
    expect(state).toHaveAttribute('role', 'status')
    const detail = state.closest('.workspace-detail')
    expect(detail).not.toBeNull()
    expect(detail).not.toHaveAttribute('aria-live')
  })

  it('retains a failed cold handoff and normalizes only after authoritative absence', async () => {
    const runId = `preparation_run_${'8'.repeat(64)}`
    const http = createHttp()
    http.getPreparation = vi
      .fn<ReviewHttp['getPreparation']>()
      .mockRejectedValueOnce(new ApiError(503, 'unavailable'))
      .mockResolvedValueOnce({
        ...terminalPreparation(runId),
        presentation: null,
      })
    const { queryClient, router } = renderRoute(`/library?lens=all&preparation=${runId}`, http)

    await waitFor(() => expect(http.getPreparation).toHaveBeenCalledTimes(1))
    expect(router.state.location.search).toMatchObject({ preparation: runId })

    await act(async () => {
      await queryClient.refetchQueries({ queryKey: ['review-preparation'] })
    })
    await waitFor(() => expect(router.state.location.search).toEqual({ lens: 'all' }))
    expect(http.getPreparation).toHaveBeenCalledTimes(2)
  })

  it('hands one preparation run from the Works summary into shared detail and restores work selection', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const updates = createLiveStream()
    const confirmed: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3' as const,
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
      connections: [],
      presentation: {
        now: null,
        run_id: `preparation_run_${'a'.repeat(64)}`,
        state: 'running' as const,
        triggers: [
          {
            trigger: 'initial_setup' as const,
            accepted_count: 1,
            first_accepted_at: 100,
            last_accepted_at: 100,
          },
        ],
        passage: { read: 4, searches_finished: 3, compared: 2, checked: 2, ready: 1, failed: 1 },
        active_books: [{ name: 'Private title', stage: 'Comparing sources' }],
        active_overflow: 2,
        recent_completions: [
          { name: 'Finished title', outcome: 'failed' as const, completed_at: 101 },
        ],
        throughput_per_minute: 1.2,
        started_at: 100,
        updated_at: 101,
        completed_at: null,
        total: 4,
        dismissible: false,
      },
    }
    const confirmedPresentation = confirmed.presentation
    if (!confirmedPresentation) throw new Error('preparation fixture requires a presentation')
    http.getPreparation = vi.fn(async () => confirmed)
    http.getAttention = vi.fn(async () => ({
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
    }))
    const { queryClient, router } = renderRoute('/library?lens=all', http, updates)

    const summary = await screen.findByRole('button', {
      name: /^Preparing libraries\s*(This run|Reconnecting)/u,
    })
    expect(summary).toBeVisible()
    expect(screen.getByRole('heading', { name: 'Works' })).toBeVisible()
    await user.click(summary)
    expect(await screen.findByRole('heading', { name: 'Now preparing' })).toBeVisible()
    const passage = screen.getAllByRole('progressbar')
    expect(passage).toHaveLength(4)
    expect(
      passage.map((item) => [item.getAttribute('aria-label'), item.getAttribute('value')]),
    ).toEqual([
      ['Files read: 4 of 4', '4'],
      ['Sources asked: 3 of 4', '3'],
      ['Sources compared: 2 of 4', '2'],
      ['Automatic choices checked: 2 of 4', '2'],
    ])
    for (const item of passage) {
      expect(item).toHaveAttribute('max', '4')
      expect(item).not.toHaveAttribute('style')
    }
    expect(document.querySelector('.preparation-run-state')).not.toHaveClass('reported-change')
    expect(screen.getByText('Private title')).toBeVisible()
    expect(screen.getByText('1.2 works a minute')).toBeVisible()
    expect(screen.getByText('Finished title')).toBeVisible()
    let releaseOlderFetch!: (value: Awaited<ReturnType<typeof http.getPreparation>>) => void
    vi.mocked(http.getPreparation).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          releaseOlderFetch = resolve
        }),
    )
    act(() => {
      void queryClient.refetchQueries({ queryKey: ['review-preparation'] })
    })
    await waitFor(() => expect(releaseOlderFetch).toBeTypeOf('function'))
    act(() => updates.setState('degraded'))
    expect(
      await screen.findByText(
        /Reconnecting… The progress shown is from before the connection dropped\./u,
      ),
    ).toBeVisible()
    expect(screen.getByText('Private title')).toBeVisible()
    const changedDuringOutage = {
      ...confirmed,
      presentation: {
        ...confirmedPresentation,
        active_books: [{ name: 'Unconfirmed title', stage: 'Checking automatic choices' }],
        updated_at: 102,
      },
    }
    act(() => {
      releaseOlderFetch(changedDuringOutage)
    })
    expect(queryClient.getQueryData(['review-preparation'])).toBe(confirmed)
    expect(screen.getByText('Private title')).toBeVisible()
    expect(screen.queryByText('Unconfirmed title')).toBeNull()
    await act(async () => new Promise((resolve) => window.setTimeout(resolve, 1_600)))
    expect(http.getPreparation).toHaveBeenCalledTimes(2)
    let releaseRefresh!: (value: Awaited<ReturnType<typeof http.getPreparation>>) => void
    vi.mocked(http.getPreparation).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          releaseRefresh = resolve
        }),
    )
    act(() => updates.setState('live'))
    expect(
      screen.getByText(/Reconnecting… The progress shown is from before the connection dropped\./u),
    ).toBeVisible()
    await waitFor(() => expect(releaseRefresh).toBeTypeOf('function'))
    expect(
      screen.getByText(/Reconnecting… The progress shown is from before the connection dropped\./u),
    ).toBeVisible()
    act(() => updates.setState('degraded'))
    await act(async () => releaseRefresh(changedDuringOutage))
    expect(queryClient.getQueryData(['review-preparation'])).toBe(confirmed)
    expect(screen.getByText('Private title')).toBeVisible()
    expect(screen.queryByText('Unconfirmed title')).toBeNull()
    act(() => updates.setState('live'))
    await waitFor(() =>
      expect(
        screen.queryByText(
          /Reconnecting… The progress shown is from before the connection dropped\./u,
        ),
      ).toBeNull(),
    )
    expect(screen.getByText('Private title')).toBeVisible()
    expect(document.querySelector('.preparation-run-state')).not.toHaveClass('reported-change')
    expect(http.getPreparation).toHaveBeenCalledTimes(4)

    await user.click(await screen.findByRole('button', { name: /^A Book\./u }))
    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Now preparing' })).toBeNull()
    await user.click(
      screen.getByRole('button', { name: /^Preparing libraries\s*(This run|Reconnecting)/u }),
    )
    expect(await screen.findByRole('heading', { name: 'Now preparing' })).toBeVisible()
    expect(document.querySelector('.preparation-run-state')).not.toHaveClass('reported-change')

    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...confirmed,
        presentation: { ...confirmedPresentation, updated_at: 102 },
      })
    })
    expect(document.querySelector('.preparation-run-state')).not.toHaveClass('reported-change')
    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...confirmed,
        presentation: {
          ...confirmedPresentation,
          throughput_per_minute: 9.9,
          updated_at: 103,
        },
      })
    })
    await waitFor(() => expect(screen.getByText('9.9 works a minute')).toBeVisible())
    expect(document.querySelector('.preparation-run-state')).not.toHaveClass('reported-change')
    // Counts, books and completions move on every poll; the status line's wipe
    // plays only when the run's state changes (#1516).
    for (const [step, change] of [
      ['passage', { passage: { ...confirmedPresentation.passage, ready: 2, checked: 3 } }],
      ['active books', { active_books: [{ name: 'Next title', stage: 'Reading files' }] }],
      [
        'completions',
        {
          recent_completions: [
            ...confirmedPresentation.recent_completions,
            { name: 'Another title', outcome: 'ready' as const, completed_at: 104 },
          ],
        },
      ],
      [
        'counts',
        {
          now: {
            ready: 3,
            recorded: 0,
            not_matched: 0,
            failed: 0,
            in_progress: 1,
            scan_ids: confirmedPresentation.now?.scan_ids ?? [],
          },
        },
      ],
    ] as const) {
      act(() => {
        queryClient.setQueryData(['review-preparation'], {
          ...confirmed,
          presentation: { ...confirmedPresentation, ...change, updated_at: 104 },
        })
      })
      await act(async () => new Promise((resolve) => window.setTimeout(resolve, 20)))
      expect(
        document.querySelector('.preparation-run-state'),
        `${step} replayed the wipe`,
      ).not.toHaveClass('reported-change')
    }
    const stateChange = {
      ...confirmed,
      presentation: { ...confirmedPresentation, state: 'blocked' as const, updated_at: 105 },
    }
    act(() => {
      queryClient.setQueryData(['review-preparation'], stateChange)
    })
    await waitFor(() =>
      expect(document.querySelector('.preparation-run-state')).toHaveClass('reported-change'),
    )
    await waitFor(
      () =>
        expect(document.querySelector('.preparation-run-state')).not.toHaveClass('reported-change'),
      { timeout: 1_000 },
    )
    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...stateChange,
        presentation: { ...stateChange.presentation, updated_at: 106 },
      })
    })
    expect(document.querySelector('.preparation-run-state')).not.toHaveClass('reported-change')
    act(() => {
      queryClient.setQueryData(['review-preparation'], confirmed)
    })
    await waitFor(() =>
      expect(document.querySelector('.preparation-run-state')).toHaveClass('reported-change'),
    )
    // A service that needs a restart is the "Preparation stopped" state, so it
    // plays the wipe too, though the run's own state has not moved.
    await waitFor(
      () =>
        expect(document.querySelector('.preparation-run-state')).not.toHaveClass('reported-change'),
      { timeout: 1_000 },
    )
    act(() => {
      queryClient.setQueryData(['review-preparation'], { ...confirmed, recovery_required: true })
    })
    expect(await screen.findByRole('heading', { name: 'Preparation stopped' })).toBeVisible()
    await waitFor(() =>
      expect(document.querySelector('.preparation-run-state')).toHaveClass('reported-change'),
    )
    act(() => {
      queryClient.setQueryData(['review-preparation'], confirmed)
    })
    expect(await screen.findByRole('heading', { name: 'Preparing libraries' })).toBeVisible()

    await user.click(screen.getByRole('button', { name: 'Attention 1 work' }))
    const attentionRail = await screen.findByLabelText('Attention queue')
    await user.click(within(attentionRail).getByRole('button', { name: /, A Book$/u }))
    const selectedHeading = await screen.findByRole('heading', { name: 'A Book' })
    await waitFor(() => expect(selectedHeading.closest('[data-route-focus]')).toHaveFocus())
    expect(screen.queryByRole('heading', { name: 'Now preparing' })).toBeNull()
    expect(screen.getByRole('radio', { name: /Choose current value/u })).toBeEnabled()
    expect(router.state.location.search).toEqual({
      lens: 'all',
      preview: 'case-1',
      field: 'title',
    })
  })

  it('summarizes preparation states truthfully while Works remains usable', async () => {
    const runId = `preparation_run_${'7'.repeat(64)}`
    const running = terminalPreparation(runId)
    const presentation = running.presentation
    const runningPresentation = {
      ...presentation,
      state: 'running' as const,
      passage: { ...presentation.passage, ready: 1, failed: 0 },
      active_books: [{ name: 'Active title', stage: 'Checking automatic choices' }],
      completed_at: null,
      dismissible: false,
      now: { ready: 1, recorded: 0, not_matched: 0, failed: 0, in_progress: 0, scan_ids: [] },
    }
    const current: PreparationView = {
      ...running,
      active: true,
      actionable: false,
      presentation: runningPresentation,
    }
    const http = createHttp()
    http.getPreparation = vi.fn(async () => current)
    const { queryClient } = renderRoute('/library?lens=all', http)

    let summary = await screen.findByRole('button', {
      name: /^Preparing libraries\s*(This run|Reconnecting)/u,
    })
    expect(
      within(summary).getByText(wholeText('This run: 1 ready to browse · 1 active')),
    ).toBeVisible()
    expect(screen.getByRole('button', { name: /^A Book\./u })).toBeEnabled()

    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...current,
        presentation: {
          ...runningPresentation,
          state: 'starting',
          passage: { read: 0, searches_finished: 0, compared: 0, checked: 0, ready: 0, failed: 0 },
          active_books: [],
          updated_at: 101,
          now: { ready: 0, recorded: 0, not_matched: 0, failed: 0, in_progress: 0, scan_ids: [] },
        },
      })
    })
    summary = await screen.findByRole('button', { name: /Preparation is starting/u })
    expect(
      within(summary).getByText(wholeText('This run: 0 ready to browse · 0 active')),
    ).toBeVisible()
    expect(screen.getByRole('button', { name: /^A Book\./u })).toBeEnabled()

    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...current,
        paused: true,
        presentation: { ...runningPresentation, state: 'blocked', updated_at: 102 },
      })
    })
    summary = await screen.findByRole('button', { name: /^Preparation paused\s*This run/u })
    expect(
      within(summary).getByText(wholeText('This run: 1 ready to browse · 1 active')),
    ).toBeVisible()
    expect(screen.getByRole('button', { name: /^A Book\./u })).toBeEnabled()

    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...current,
        active: false,
        actionable: true,
        presentation: {
          ...runningPresentation,
          state: 'completed_clean',
          active_books: [],
          updated_at: 103,
          completed_at: 103,
          dismissible: true,
        },
      })
    })
    summary = await screen.findByRole('button', { name: /Preparation complete/u })
    expect(within(summary).getByText(wholeText('This run: 1 ready to browse'))).toBeVisible()
    expect(screen.getByRole('button', { name: /^A Book\./u })).toBeEnabled()

    act(() => {
      queryClient.setQueryData(['review-preparation'], terminalPreparation(runId, 104))
    })
    summary = await screen.findByRole('button', { name: /Preparation completed with failures/u })
    expect(
      within(summary).getByText(wholeText('This run: 1 ready to browse · 1 could not finish')),
    ).toBeVisible()
    expect(screen.getByRole('button', { name: /^A Book\./u })).toBeEnabled()
  })

  it.each([
    ['starting', 'Preparation is starting', 'Waiting for the first work to begin'],
    [
      'running',
      'Preparing libraries',
      'Prepared works can be reviewed while the rest of the run finishes.',
    ],
    ['blocked', 'Preparation paused', 'Prepared works can still be reviewed.'],
    // A finished run's line says when it finished (#1765).
    ['completed_clean', 'Preparation complete', finishedLine(104)],
    ['completed_with_failures', 'Preparation completed with failures', finishedLine(104)],
  ] as const)(
    'describes the %s preparation detail truthfully',
    async (state, heading, runState) => {
      const runId = `preparation_run_${'8'.repeat(64)}`
      const base = terminalPreparation(runId)
      const terminal = state === 'completed_clean' || state === 'completed_with_failures'
      const presentation = {
        ...base.presentation,
        state,
        passage: {
          ...base.presentation.passage,
          failed: state === 'completed_with_failures' ? 1 : 0,
        },
        now: {
          ready: 1,
          recorded: 0,
          not_matched: 0,
          failed: state === 'completed_with_failures' ? 1 : 0,
          in_progress: 0,
          scan_ids: [],
        },
        active_books: terminal ? [] : base.presentation.active_books,
        completed_at: terminal ? 104 : null,
        dismissible: terminal,
      }
      const current: PreparationView = {
        ...base,
        active: !terminal,
        actionable: terminal,
        paused: state === 'blocked',
        presentation,
      }
      const http = createHttp()
      http.getPreparation = vi.fn(async () => current)
      renderRoute(`/library?lens=all&preparation=${runId}`, http)

      const detailHeading = await screen.findByRole('heading', { name: heading })
      // The heading names the state and one status line says the rest; no
      // introduction repeats either (#1765).
      expect(document.querySelector('.preparation-detail header p')).toBeNull()
      expect(
        screen.getByText(wholeText(runState), { selector: '.preparation-run-state' }),
      ).toBeVisible()
      await waitFor(() => expect(detailHeading).toHaveFocus())
    },
  )

  it('keeps search focused when the run arriving from setup is read after it', async () => {
    const runId = `preparation_run_${'8'.repeat(64)}`
    let answer: (view: PreparationView) => void = () => undefined
    const http = createHttp()
    http.getPreparation = vi.fn(
      () =>
        new Promise<PreparationView>((resolve) => {
          answer = resolve
        }),
    )
    renderRoute(`/library?lens=all&preparation=${runId}`, http)

    const search = await screen.findByRole('searchbox')
    await waitFor(() => expect(http.getPreparation).toHaveBeenCalled())
    search.focus()
    answer(terminalPreparation(runId))
    await screen.findByRole('heading', { name: 'Preparation completed with failures' })
    await new Promise((resolve) => requestAnimationFrame(resolve))
    expect(search).toHaveFocus()
  })

  it('routes every completed book into Works and states what a failed one becomes', async () => {
    const runId = `preparation_run_${'c'.repeat(64)}`
    const base = terminalPreparation(runId)
    const runningPresentation = {
      ...base.presentation,
      state: 'running' as const,
      passage: { read: 2, searches_finished: 2, compared: 1, checked: 1, ready: 1, failed: 0 },
      active_books: [{ name: 'Active title', stage: 'Comparing sources' }],
      recent_completions: [{ name: 'Ready title', outcome: 'ready' as const, completed_at: 101 }],
      total: 3,
      completed_at: null,
      dismissible: false,
      now: { ready: 1, recorded: 0, not_matched: 0, failed: 0, in_progress: 2, scan_ids: [] },
    }
    const running: PreparationView = {
      ...base,
      active: true,
      actionable: false,
      presentation: runningPresentation,
    }
    const http = createHttp()
    http.getPreparation = vi.fn(async () => running)
    // With live updates connected nothing polls preparation, so a slow
    // runner's 1.5-second poll never replaces the states this test sets.
    const { queryClient } = renderRoute('/library?lens=all', http, createLiveStream())

    fireEvent.click(
      await screen.findByRole('button', {
        name: /^Preparing libraries\s*(This run|Reconnecting)/u,
      }),
    )
    await screen.findByRole('heading', { name: 'Preparing libraries' })
    // The title is the link; there is no separate Find in Works (#1516).
    const readyLink = screen.getByRole('link', { name: 'Ready title' })
    expect(screen.queryByRole('link', { name: 'Find in Works' })).toBeNull()
    expect(readyLink).toHaveAttribute('href', '/library?lens=all&q=Ready+title')
    expect(screen.getByText('A work appears in Works once it is prepared.')).toBeVisible()
    expect(document.querySelectorAll('.preparation-active-books a')).toHaveLength(0)
    expect(screen.queryByText(/Preparation unavailable/u)).toBeNull()
    // The reconciliation reads once, in the outcomes row; the header keeps the
    // short count it always carried rather than repeating it.
    expect(screen.getByText(wholeText('1 ready to browse · 2 in progress'))).toBeVisible()
    // Each number and its first word are one inline unit with an ordinary
    // space, so they move to the next line together and break only when wider
    // than a line; no line starts with a separator (#1013, #1366).
    const scope = document.querySelector('.preparation-outcomes strong')
    expect(
      [...(scope?.querySelectorAll(':scope > .count-pair') ?? [])].map((node) => node.textContent),
    ).toEqual(['1 ready', '2 in'])
    expect(scope?.textContent).toBe('1 ready to browse\u00a0· 2 in progress')
    expect(document.querySelector('.preparation-detail > header > strong')?.textContent).toBe(
      '1 ready to browse in this run',
    )
    expect(screen.getByText('Started by Scan now')).toBeVisible()
    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...running,
        presentation: {
          ...runningPresentation,
          triggers: [
            ...runningPresentation.triggers,
            {
              trigger: 'title_recovery',
              accepted_count: 1,
              first_accepted_at: 101,
              last_accepted_at: 101,
            },
          ],
          passage: { ...runningPresentation.passage, failed: 1 },
          now: { ...runningPresentation.now, failed: 1, in_progress: 1 },
          recent_completions: [
            { name: 'Unrelated unfinished title', outcome: 'failed', completed_at: 101 },
          ],
        },
      })
    })
    expect(
      await screen.findByText(
        'Started by Scan now · Started when the hold on Title and subtitle was released',
      ),
    ).toBeVisible()
    expect(screen.getByText('Active title')).toBeVisible()
    expect(screen.getByText('Unrelated unfinished title')).toBeVisible()
    expect(
      screen.getByText(wholeText('1 ready to browse · 1 could not finish · 1 in progress')),
    ).toBeVisible()

    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...running,
        active: false,
        actionable: true,
        presentation: {
          ...runningPresentation,
          state: 'completed_with_failures',
          passage: { ...runningPresentation.passage, checked: 2, failed: 1 },
          now: { ...runningPresentation.now, failed: 1, in_progress: 1 },
          active_books: [],
          recent_completions: [
            { name: 'Ready title', outcome: 'ready', completed_at: 101 },
            { name: 'Unfinished title', outcome: 'failed', completed_at: 102 },
          ],
          updated_at: 105,
          completed_at: 105,
          dismissible: true,
        },
      })
    })

    const failureSentence = await screen.findByText(
      'Works that could not finish are listed in Works.',
    )
    expect(failureSentence).toBeVisible()
    const links = [...document.querySelectorAll('.preparation-completions li')].map((row) => {
      // One row per book: its title link and its outcome label, nothing else.
      expect([...row.children].map((child) => child.tagName)).toEqual(['A', 'SMALL'])
      return within(row as HTMLElement).getByRole('link')
    })
    expect(links.map((link) => link.textContent)).toEqual(['Ready title', 'Unfinished title'])
    expect(
      [...document.querySelectorAll('.preparation-completions small')].map(
        (label) => label.textContent,
      ),
    ).toEqual(['Prepared', "Couldn't finish"])
    expect(screen.getByText('2 finished')).toBeVisible()
    expect(links.map((link) => link.getAttribute('href'))).toEqual([
      '/library?lens=all&q=Ready+title',
      '/library?lens=all&q=Unfinished+title',
    ])
    expect(
      screen.getByText(wholeText('1 ready to browse · 1 could not finish · 1 in progress')),
    ).toBeVisible()

    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...running,
        presentation: {
          ...runningPresentation,
          run_id: `preparation_run_${'d'.repeat(64)}`,
          state: 'running',
          triggers: [
            {
              trigger: 'manual_scan' as const,
              accepted_count: 3,
              first_accepted_at: 200,
              last_accepted_at: 220,
            },
          ],
          passage: { read: 1, searches_finished: 0, compared: 0, checked: 0, ready: 0, failed: 0 },
          recent_completions: [],
          updated_at: 221,
        },
      })
    })

    fireEvent.click(
      await screen.findByRole('button', {
        name: /^Preparing libraries\s*(This run|Reconnecting)/u,
      }),
    )
    expect(await screen.findByText('Scan now used 3 times')).toBeVisible()

    // Initial setup accepts once per library; that is never a repeated request.
    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...running,
        presentation: {
          ...runningPresentation,
          run_id: `preparation_run_${'d'.repeat(64)}`,
          state: 'running',
          triggers: [
            {
              trigger: 'initial_setup' as const,
              accepted_count: 2,
              first_accepted_at: 200,
              last_accepted_at: 220,
            },
          ],
          passage: { read: 1, searches_finished: 0, compared: 0, checked: 0, ready: 0, failed: 0 },
          recent_completions: [],
          updated_at: 222,
        },
      })
    })
    expect(await screen.findByText('Started by setup')).toBeVisible()
    expect(screen.queryByText(/Initial setup requested/u)).toBeNull()

    expect(screen.queryByText(/Preparation unavailable/u)).toBeNull()
    expect(document.querySelectorAll('.preparation-completions a')).toHaveLength(0)
  })

  // Turning on Automatic prepares the current works again (#1573); that is
  // its own cause, never title recovery. Saving Book matching re-checks
  // current works the same way, as its own cause (#1355), and so do a
  // reviewer change (#2289) and an added metadata source (#1495).
  it.each([
    ['automatic_confirmed', 1, 'Started when Automatic was turned on'],
    ['automatic_confirmed', 2, 'Automatic turned on 2 times'],
    ['matching_changed', 1, 'Started when Book matching was saved'],
    ['matching_changed', 2, 'Book matching saved 2 times'],
    ['reviewer_changed', 1, 'Started when the reviewer changed'],
    ['reviewer_changed', 2, 'Reviewer changed 2 times'],
    ['source_added', 1, 'Started when a metadata source was added to a library'],
    ['source_added', 2, 'Started when a metadata source was added to a library'],
  ] as const)(
    'names a run started by %s %i time(s) as its own cause',
    async (trigger, count, line) => {
      const base = terminalPreparation(`preparation_run_${'d'.repeat(64)}`)
      const running: PreparationView = {
        ...base,
        active: true,
        actionable: false,
        presentation: {
          ...base.presentation,
          state: 'running',
          triggers: [
            {
              trigger,
              accepted_count: count,
              first_accepted_at: 200,
              last_accepted_at: 200 + count,
            },
          ],
          passage: { read: 1, searches_finished: 0, compared: 0, checked: 0, ready: 0, failed: 0 },
          recent_completions: [],
          completed_at: null,
          dismissible: false,
          updated_at: 223,
        },
      }
      const http = createHttp()
      http.getPreparation = vi.fn(async () => running)
      renderRoute('/library?lens=all', http, createLiveStream())

      fireEvent.click(
        await screen.findByRole('button', {
          name: /^Preparing libraries\s*(This run|Reconnecting)/u,
        }),
      )
      expect(await screen.findByText(line)).toBeVisible()
      expect(screen.queryByText(/hold on Title and subtitle|Title and subtitle hold/u)).toBeNull()
    },
  )

  it('states every passage numerator and only a current throughput', async () => {
    const runId = `preparation_run_${'e'.repeat(64)}`
    const base = terminalPreparation(runId)
    const runningPresentation = {
      ...base.presentation,
      state: 'running' as const,
      passage: { read: 3, searches_finished: 2, compared: 1, checked: 1, ready: 1, failed: 0 },
      active_books: [{ name: 'Active title', stage: 'Comparing sources' }],
      recent_completions: [],
      throughput_per_minute: 0,
      total: 4,
      completed_at: null,
      dismissible: false,
    }
    const running: PreparationView = {
      ...base,
      active: true,
      actionable: false,
      presentation: runningPresentation,
    }
    const http = createHttp()
    http.getPreparation = vi.fn(async () => running)
    const { queryClient } = renderRoute(`/library?lens=all&preparation=${runId}`, http)

    await screen.findByRole('heading', { name: 'Preparing libraries' })
    // How the stages count is said in the product page, not on the screen (#1765).
    expect(screen.queryByText(/first reached it in this run/u)).toBeNull()
    expect(
      screen
        .getAllByRole('progressbar')
        .map((bar) => bar.parentElement?.querySelector('strong')?.textContent.trim()),
    ).toEqual(['3 of 4', '2 of 4', '1 of 4', '1 of 4'])
    expect(screen.getByText('Nothing finished in the last five minutes')).toBeVisible()

    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...running,
        presentation: { ...runningPresentation, throughput_per_minute: 2.5, updated_at: 106 },
      })
    })
    expect(await screen.findByText('2.5 works a minute')).toBeVisible()

    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...running,
        active: false,
        actionable: true,
        presentation: {
          ...runningPresentation,
          state: 'completed_with_failures',
          passage: { ...runningPresentation.passage, failed: 1 },
          active_books: [],
          throughput_per_minute: 7,
          updated_at: 107,
          completed_at: 107,
          dismissible: true,
        },
      })
    })
    await screen.findByText(wholeText(finishedLine(107)), {
      selector: '.preparation-run-state',
    })
    expect(screen.queryByText(/a minute/u)).toBeNull()
    expect(screen.queryByText('Nothing finished in the last five minutes')).toBeNull()
  })

  // The stage bars glide to each new count in about 300 ms, and with reduced
  // motion, from the system or from Settings, they jump straight to it (#1516).
  it.each([
    ['glides', 'none'],
    ['jumps with the system reduced-motion setting', 'system'],
    ['jumps with Settings set to always reduce motion', 'settings'],
  ] as const)('a stage bar %s to a new count', async (_case, reduced) => {
    const previousMatchMedia = window.matchMedia
    vi.stubGlobal(
      'matchMedia',
      vi.fn((query: string) => ({
        matches: reduced === 'system' && query.includes('prefers-reduced-motion: reduce'),
        media: query,
        onchange: null,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    )
    try {
      const runId = `preparation_run_${'e'.repeat(64)}`
      const base = terminalPreparation(runId)
      const runningPresentation = {
        ...base.presentation,
        state: 'running' as const,
        passage: { read: 0, searches_finished: 0, compared: 0, checked: 0, ready: 0, failed: 0 },
        recent_completions: [],
        total: 100,
        completed_at: null,
        dismissible: false,
      }
      const running: PreparationView = {
        ...base,
        active: true,
        actionable: false,
        presentation: runningPresentation,
      }
      const http = createHttp()
      http.getPreparation = vi.fn(async () => running)
      // Settings › Appearance marks the page itself, whatever the system says.
      if (reduced === 'settings')
        http.getAppearance = vi.fn(async () => ({ reduced_motion: 'always_reduced' as const }))
      const { queryClient } = renderRoute(`/library?lens=all&preparation=${runId}`, http)
      await screen.findByRole('heading', { name: 'Preparing libraries' })
      if (reduced === 'settings')
        await waitFor(() =>
          expect(document.documentElement.dataset.reducedMotion).toBe('always-reduced'),
        )
      const filesRead = () => screen.getByRole('progressbar', { name: /^Files read/u })
      expect(filesRead()).toHaveAttribute('value', '0')

      const seen = new Set<number>()
      const observer = new MutationObserver(() =>
        seen.add(Number(filesRead().getAttribute('value'))),
      )
      observer.observe(document.body, { attributes: true, subtree: true })
      act(() => {
        queryClient.setQueryData(['review-preparation'], {
          ...running,
          presentation: {
            ...runningPresentation,
            passage: { ...runningPresentation.passage, read: 80 },
            updated_at: 106,
          },
        })
      })
      // The label states the real count at once, wherever the bar is.
      expect(await screen.findByRole('progressbar', { name: 'Files read: 80 of 100' })).toBe(
        filesRead(),
      )
      await waitFor(() => expect(filesRead()).toHaveAttribute('value', '80'), { timeout: 1_000 })
      observer.disconnect()
      expect(filesRead()).not.toHaveAttribute('style')
      const between = [...seen].filter((value) => value > 0 && value < 80)
      if (reduced === 'none') expect(between.length).toBeGreaterThan(0)
      else expect(between).toEqual([])
    } finally {
      delete document.documentElement.dataset.reducedMotion
      vi.stubGlobal('matchMedia', previousMatchMedia)
    }
  })

  // The route bounds `q` by UTF-16 units and the backend by characters, so a
  // name is cut to at most 128 units -- never through an astral pair, and never
  // to a length the route would drop.
  it.each([
    // 127 ASCII plus one astral character is 128 characters but 129 units:
    // bounding by characters makes the route drop `q` entirely.
    ['an astral character past the unit bound', `${'a'.repeat(127)}\u{1f4d8}tail`, 'a'.repeat(127)],
    // 64 astral characters are exactly 128 units, so all of them survive.
    ['a name that is entirely astral characters', '\u{1f4d8}'.repeat(80), '\u{1f4d8}'.repeat(64)],
    [
      'a multibyte name inside both bounds',
      '\u63a8\u7406\u5c0f\u8aac'.repeat(20),
      '\u63a8\u7406\u5c0f\u8aac'.repeat(20),
    ],
  ])('bounds a completion search with %s', async (_case, name, expected) => {
    const runId = `preparation_run_${'e'.repeat(64)}`
    const http = createHttp()
    http.getPreparation = vi.fn(async () => {
      const view = terminalPreparation(runId)
      return {
        ...view,
        presentation: {
          ...view.presentation,
          recent_completions: [{ name, outcome: 'ready' as const, completed_at: 120 }],
        },
      }
    })
    renderRoute(`/library?lens=all&preparation=${runId}`, http)

    const href = (await screen.findByRole('link', { name })).getAttribute('href')
    const query = new URLSearchParams(href?.split('?')[1] ?? '').get('q')
    expect(query).toBe(expected)
    expect(query?.length).toBeLessThanOrEqual(128)
    expect(query).not.toContain('\ufffd')
    expect(Array.from(query ?? '').join('')).toBe(query)
  })

  it('gives preparation exclusive left selection and restores the retained work', async () => {
    const user = userEvent.setup()
    const runId = `preparation_run_${'9'.repeat(64)}`
    const http = createHttp()
    http.getPreparation = vi.fn(async () => terminalPreparation(runId))
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    const work = await screen.findByRole('button', { name: /^A Book\./u })
    expect(work).toHaveAttribute('aria-current', 'true')
    const summary = await screen.findByRole('button', {
      name: /Preparation completed with failures/u,
    })
    await user.click(summary)
    expect(summary).toHaveAttribute('aria-current', 'true')
    expect(work).not.toHaveAttribute('aria-current')
    expect(work).not.toHaveClass('active')
    expect(
      document.querySelectorAll(
        '.preparation-summary[aria-current="true"],.library-work-row[aria-current="true"]',
      ),
    ).toHaveLength(1)

    await user.click(work)
    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()
    expect(work).toHaveAttribute('aria-current', 'true')
    expect(summary).not.toHaveAttribute('aria-current')
    expect(
      screen.queryByRole('heading', { name: 'Preparation completed with failures' }),
    ).toBeNull()
  })

  it('keeps preparation selected while changing the Library lens', async () => {
    const user = userEvent.setup()
    const runId = `preparation_run_${'9'.repeat(64)}`
    const http = createHttp()
    http.getPreparation = vi.fn(async () => terminalPreparation(runId))
    renderRoute(`/library?lens=all&preview=case-1&field=title&preparation=${runId}`, http)

    const summary = await screen.findByRole('button', {
      name: /Preparation completed with failures/u,
    })
    const work = screen.getByRole('button', { name: /^A Book\./u })
    expect(summary).toHaveAttribute('aria-current', 'true')
    await user.click(screen.getByRole('link', { name: 'Needs you' }))

    expect(summary).toHaveAttribute('aria-current', 'true')
    expect(work).not.toHaveAttribute('aria-current')
    expect(
      await screen.findByRole('heading', { name: 'Preparation completed with failures' }),
    ).toBeVisible()
    await user.click(await screen.findByRole('button', { name: /^A Book\./u }))
    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()
  })

  it.each(['pointer', 'Enter', 'Space'])(
    'adopts a reconnecting dismissal by %s and restores the selected work',
    async (interaction) => {
      const user = userEvent.setup()
      const http = createHttp()
      const updates = createLiveStream()
      const runId = `preparation_run_${'d'.repeat(64)}`
      const confirmed = terminalPreparation(runId)
      const dismissed: PreparationView = {
        ...confirmed,
        presentation: null,
      }
      http.getPreparation = vi
        .fn<ReviewHttp['getPreparation']>()
        .mockResolvedValueOnce(confirmed)
        .mockResolvedValue(dismissed)
      http.dismissPreparation = vi.fn(async () => dismissed)
      const { queryClient, router } = renderRoute(
        '/library?lens=all&preview=case-1&field=title',
        http,
        updates,
      )

      expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()
      await waitFor(() =>
        expect(
          screen.getByRole('heading', { name: 'A Book' }).closest('[data-route-focus]'),
        ).toHaveFocus(),
      )
      const queued = new Map<number, FrameRequestCallback>()
      let nextFrame = 0
      vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
        queued.set(++nextFrame, callback)
        return nextFrame
      })
      vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((id) => {
        queued.delete(id)
      })
      await user.click(screen.getByRole('button', { name: /Preparation completed with failures/u }))
      expect(
        await screen.findByText(wholeText(finishedLine(101)), {
          selector: '.preparation-run-state',
        }),
      ).toBeVisible()
      act(() => updates.setState('degraded'))
      expect(
        await screen.findByText(
          /Reconnecting… The progress shown is from before the connection dropped\./u,
        ),
      ).toBeVisible()
      const invalidateQueries = vi.spyOn(queryClient, 'invalidateQueries')

      const dismissButton = screen.getByRole('button', { name: 'Dismiss preparation' })
      if (interaction === 'pointer') await user.click(dismissButton)
      else {
        dismissButton.focus()
        expect(dismissButton).toHaveFocus()
        fireEvent.keyDown(dismissButton, { key: interaction === 'Enter' ? 'Enter' : ' ' })
        fireEvent.click(dismissButton, { detail: 0 })
        fireEvent.keyUp(dismissButton, { key: interaction === 'Enter' ? 'Enter' : ' ' })
      }

      await waitFor(() => expect(http.dismissPreparation).toHaveBeenCalledTimes(1))
      expect(queryClient.getQueryData(['review-preparation'])).toBe(dismissed)
      await waitFor(() =>
        expect(router.state.location.search).toEqual({
          lens: 'all',
          preview: 'case-1',
          field: 'title',
        }),
      )
      const workHeading = await screen.findByRole('heading', { name: 'A Book' })
      await act(async () => {
        for (const callback of queued.values()) callback(0)
        queued.clear()
      })
      if (interaction === 'pointer')
        await waitFor(() => expect(workHeading.closest('[data-route-focus]')).toHaveFocus())
      expect(screen.getByRole('radio', { name: /Choose current value/u })).toBeEnabled()
      expect(invalidateQueries).toHaveBeenCalledWith({
        queryKey: ['review-preparation'],
        exact: true,
        refetchType: 'none',
      })
      expect(document.querySelector('.reported-change')).toBeNull()
    },
  )

  it('adopts a deferred dismissal without overriding later route ownership', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const runId = `preparation_run_${'d'.repeat(64)}`
    const confirmed = terminalPreparation(runId)
    const dismissed: PreparationView = {
      ...confirmed,
      presentation: null,
    }
    let releaseDismissal!: (value: PreparationView) => void
    http.getPreparation = vi
      .fn<ReviewHttp['getPreparation']>()
      .mockResolvedValueOnce(confirmed)
      .mockResolvedValue(dismissed)
    http.dismissPreparation = vi.fn<ReviewHttp['dismissPreparation']>(
      () =>
        new Promise<PreparationView>((resolve) => {
          releaseDismissal = resolve
        }),
    )
    const { queryClient, router } = renderRoute(
      '/library?lens=all&preview=case-1&field=title',
      http,
    )
    await user.click(
      await screen.findByRole('button', { name: /Preparation completed with failures/u }),
    )
    expect(
      await screen.findByText(wholeText(finishedLine(101)), {
        selector: '.preparation-run-state',
      }),
    ).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Dismiss preparation' }))
    await waitFor(() => expect(releaseDismissal).toBeTypeOf('function'))

    await router.navigate({
      to: '/activity',
      search: { eventType: 'all', rangeDays: 30, page: 1, pageSize: 25 },
    })
    expect(await screen.findByRole('heading', { name: 'Activity' })).toBeVisible()
    await act(async () => releaseDismissal(dismissed))
    await waitFor(() => expect(queryClient.getQueryData(['review-preparation'])).toBe(dismissed))
    expect(router.state.location.pathname).toBe('/activity')
    expect(http.dismissPreparation).toHaveBeenCalledTimes(1)
  })

  it('does not clean up a newer same-route search after deferred dismissal', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const runId = `preparation_run_${'d'.repeat(64)}`
    const confirmed = terminalPreparation(runId)
    const dismissed: PreparationView = {
      ...confirmed,
      presentation: null,
    }
    let releaseDismissal!: (value: PreparationView) => void
    http.getPreparation = vi
      .fn<ReviewHttp['getPreparation']>()
      .mockResolvedValueOnce(confirmed)
      .mockResolvedValue(dismissed)
    http.dismissPreparation = vi.fn<ReviewHttp['dismissPreparation']>(
      () =>
        new Promise<PreparationView>((resolve) => {
          releaseDismissal = resolve
        }),
    )
    const { queryClient, router } = renderRoute(
      '/library?lens=all&preview=case-1&field=title',
      http,
    )
    await user.click(
      await screen.findByRole('button', { name: /Preparation completed with failures/u }),
    )
    expect(
      await screen.findByText(wholeText(finishedLine(101)), {
        selector: '.preparation-run-state',
      }),
    ).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Dismiss preparation' }))
    await waitFor(() => expect(releaseDismissal).toBeTypeOf('function'))

    const laterSearch = {
      lens: 'needs_attention' as const,
      preview: 'case-1',
      field: 'authors',
      q: 'later choice',
    }
    await router.navigate({ to: '/library', search: laterSearch })
    await act(async () => releaseDismissal(dismissed))
    await waitFor(() => expect(queryClient.getQueryData(['review-preparation'])).toBe(dismissed))
    expect(router.state.location.search).toEqual(laterSearch)
    expect(http.dismissPreparation).toHaveBeenCalledTimes(1)
  })

  it('does not let dismissal normalization cancel a newer held Library navigation', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const runId = `preparation_run_${'d'.repeat(64)}`
    const confirmed = terminalPreparation(runId)
    const dismissed: PreparationView = {
      ...confirmed,
      presentation: null,
    }
    let releaseDismissal!: (value: PreparationView) => void
    let releaseLibrary!: (value: LibraryView) => void
    http.getPreparation = vi
      .fn<ReviewHttp['getPreparation']>()
      .mockResolvedValueOnce(confirmed)
      .mockResolvedValue(dismissed)
    http.dismissPreparation = vi.fn<ReviewHttp['dismissPreparation']>(
      () =>
        new Promise<PreparationView>((resolve) => {
          releaseDismissal = resolve
        }),
    )
    http.getLibrary = vi.fn<ReviewHttp['getLibrary']>((search) =>
      search.q === 'held destination'
        ? new Promise((resolve) => {
            releaseLibrary = resolve
          })
        : Promise.resolve(library),
    )
    const { queryClient, router } = renderRoute(
      '/library?lens=all&preview=case-1&field=title',
      http,
    )
    await user.click(
      await screen.findByRole('button', { name: /Preparation completed with failures/u }),
    )
    await user.click(screen.getByRole('button', { name: 'Dismiss preparation' }))
    await waitFor(() => expect(releaseDismissal).toBeTypeOf('function'))

    const laterSearch = {
      lens: 'needs_attention' as const,
      preview: 'case-1',
      field: 'authors',
      q: 'held destination',
    }
    const navigation = router.navigate({ to: '/library', search: laterSearch })
    await waitFor(() => expect(releaseLibrary).toBeTypeOf('function'))
    await act(async () => releaseDismissal(dismissed))
    await waitFor(() => expect(queryClient.getQueryData(['review-preparation'])).toBe(dismissed))

    await act(async () => releaseLibrary(library))
    await navigation
    expect(router.state.location.search).toEqual(laterSearch)
    expect(http.dismissPreparation).toHaveBeenCalledTimes(1)
    expect(
      vi.mocked(http.getLibrary).mock.calls.filter(([search]) => search.q === 'held destination'),
    ).toHaveLength(1)
  })

  it('leaves dismissal cache, reconnect debt, and URL unchanged on errors and stale responses', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const runId = `preparation_run_${'e'.repeat(64)}`
    const confirmed = terminalPreparation(runId)
    const dismissed: PreparationView = {
      ...confirmed,
      presentation: null,
    }
    const other = terminalPreparation(`preparation_run_${'f'.repeat(64)}`)
    const otherDismissed: PreparationView = {
      ...other,
      presentation: { ...other.presentation, state: 'dismissed', dismissible: false },
    }
    let releaseOlder!: (value: PreparationView) => void
    http.getPreparation = vi.fn(async () => confirmed)
    http.dismissPreparation = vi
      .fn<ReviewHttp['dismissPreparation']>()
      .mockRejectedValueOnce(new ApiError(409, 'stale_preparation'))
      .mockResolvedValueOnce(otherDismissed)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            releaseOlder = resolve
          }),
      )
    const { queryClient, router } = renderRoute(
      '/library?lens=all&preview=case-1&field=title',
      http,
    )
    await user.click(
      await screen.findByRole('button', { name: /Preparation completed with failures/u }),
    )
    expect(
      await screen.findByText(wholeText(finishedLine(101)), {
        selector: '.preparation-run-state',
      }),
    ).toBeVisible()
    const readsBeforeDismissal = vi.mocked(http.getPreparation).mock.calls.length

    await user.click(screen.getByRole('button', { name: 'Dismiss preparation' }))
    await waitFor(() => expect(http.dismissPreparation).toHaveBeenCalledTimes(1))
    expect(queryClient.getQueryData(['review-preparation'])).toBe(confirmed)
    expect(router.state.location.search).toMatchObject({ preparation: runId })

    await user.click(screen.getByRole('button', { name: 'Dismiss preparation' }))
    await waitFor(() => expect(http.dismissPreparation).toHaveBeenCalledTimes(2))
    expect(queryClient.getQueryData(['review-preparation'])).toBe(confirmed)
    expect(router.state.location.search).toMatchObject({ preparation: runId })

    await user.click(screen.getByRole('button', { name: 'Dismiss preparation' }))
    await waitFor(() => expect(releaseOlder).toBeTypeOf('function'))
    const later = terminalPreparation(`preparation_run_${'f'.repeat(64)}`, 102)
    act(() => {
      queryClient.setQueryData(['review-preparation'], later)
      releaseOlder(dismissed)
    })
    await waitFor(() => expect(http.dismissPreparation).toHaveBeenCalledTimes(3))
    expect(queryClient.getQueryData(['review-preparation'])).toBe(later)
    expect(router.state.location.search).toEqual({
      lens: 'all',
      preview: 'case-1',
      field: 'title',
    })
    expect(http.getPreparation).toHaveBeenCalledTimes(readsBeforeDismissal)
  })

  // A dismissal answered with a body the decoder refuses is as unconfirmed as
  // one whose answer was lost (#1685).
  const undecodableDismissal = () =>
    new UncertainMutationError({
      operation: 'POST /api/v1/review-preparation/dismiss',
      responseStatus: 200,
      at: '/presentation/now',
      reason: 'required',
    })
  it.each([
    ['committed', true, () => new ApiError(503, 'persistence')],
    ['not committed', false, () => new ApiError(503, 'persistence')],
    ['committed, answered undecodably', true, undecodableDismissal],
    ['not committed, answered undecodably', false, undecodableDismissal],
  ])(
    'refreshes preparation after an unconfirmed dismissal that %s',
    async (_name, committed, failure) => {
      const user = userEvent.setup()
      const http = createHttp()
      const runId = `preparation_run_${'e'.repeat(64)}`
      const confirmed = terminalPreparation(runId)
      let current: PreparationView = confirmed
      http.getPreparation = vi.fn(async () => current)
      http.dismissPreparation = vi.fn<ReviewHttp['dismissPreparation']>(async () => {
        // Only the response was lost; the write may or may not have committed.
        if (committed)
          current = {
            ...confirmed,
            presentation: { ...confirmed.presentation, state: 'dismissed', dismissible: false },
          }
        throw failure()
      })
      renderRoute('/library?lens=all&preview=case-1&field=title', http)
      await user.click(
        await screen.findByRole('button', { name: /Preparation completed with failures/u }),
      )
      // Opening the detail moves route focus to its heading; let that settle
      // before pressing Dismiss so the focus assertions measure the dismissal.
      await waitFor(() =>
        expect(
          screen
            .getByRole('heading', { name: 'Preparation completed with failures' })
            .closest('[data-route-focus]'),
        ).toHaveFocus(),
      )
      await screen.findByRole('button', { name: 'Dismiss preparation' })
      const readsBeforeDismissal = vi.mocked(http.getPreparation).mock.calls.length

      await user.click(screen.getByRole('button', { name: 'Dismiss preparation' }))

      await waitFor(() =>
        expect(vi.mocked(http.getPreparation).mock.calls.length).toBeGreaterThan(
          readsBeforeDismissal,
        ),
      )
      if (committed) {
        // The refreshed state no longer holds the run, so its detail and the
        // control close; nothing claims the dismissal failed.
        await waitFor(() =>
          expect(screen.queryByRole('button', { name: 'Dismiss preparation' })).toBeNull(),
        )
        expect(screen.queryByRole('alert')).toBeNull()
      } else {
        expect(await screen.findByRole('alert')).toHaveTextContent(
          'No answer came back. Check whether the run was dismissed before dismissing it again.',
        )
        const dismiss = screen.getByRole('button', { name: 'Dismiss preparation' })
        expect(dismiss).not.toHaveAttribute('aria-disabled', 'true')
        expect(dismiss).toHaveFocus()
      }
      expect(http.dismissPreparation).toHaveBeenCalledOnce()
    },
  )

  it('keeps focus on a pending dismissal through an unconfirmed failure', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const runId = `preparation_run_${'e'.repeat(64)}`
    let fail!: (error: unknown) => void
    http.getPreparation = vi.fn(async () => terminalPreparation(runId))
    http.dismissPreparation = vi.fn<ReviewHttp['dismissPreparation']>(
      () =>
        new Promise((_resolve, reject) => {
          fail = reject
        }),
    )
    renderRoute('/library?lens=all&preview=case-1&field=title', http)
    await user.click(
      await screen.findByRole('button', { name: /Preparation completed with failures/u }),
    )
    // Opening the detail moves route focus to its heading; let that settle
    // before pressing Dismiss so the focus assertions measure the dismissal.
    await waitFor(() =>
      expect(
        screen
          .getByRole('heading', { name: 'Preparation completed with failures' })
          .closest('[data-route-focus]'),
      ).toHaveFocus(),
    )
    await user.click(await screen.findByRole('button', { name: 'Dismiss preparation' }))
    const pending = await screen.findByRole('button', { name: 'Dismissing…' })
    expect(pending).not.toBeDisabled()
    expect(pending).toHaveAttribute('aria-disabled', 'true')
    expect(pending).toHaveFocus()
    await user.click(pending)
    expect(http.dismissPreparation).toHaveBeenCalledOnce()

    await act(async () => fail(new ApiError(503, 'persistence')))
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'No answer came back. Check whether the run was dismissed before dismissing it again.',
    )
    expect(screen.getByRole('button', { name: 'Dismiss preparation' })).toHaveFocus()
  })

  it('disables Dismiss while preparation needs a restart', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const runId = `preparation_run_${'e'.repeat(64)}`
    http.getPreparation = vi.fn(async () => ({
      ...terminalPreparation(runId),
      recovery_required: true,
    }))
    renderRoute(`/library?lens=all&preparation=${runId}`, http)
    expect(await screen.findByRole('heading', { name: 'Preparation stopped' })).toBeVisible()
    const dismiss = screen.getByRole('button', { name: 'Dismiss preparation' })
    expect(dismiss).toBeDisabled()

    await user.click(dismiss)
    fireEvent.click(dismiss)
    expect(http.dismissPreparation).not.toHaveBeenCalled()
  })

  it('does not carry an unconfirmed dismissal over to a later run', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const first = terminalPreparation(`preparation_run_${'e'.repeat(64)}`)
    const later = terminalPreparation(`preparation_run_${'f'.repeat(64)}`, 102)
    let current: PreparationView = first
    http.getPreparation = vi.fn(async () => current)
    http.dismissPreparation = vi.fn<ReviewHttp['dismissPreparation']>(async () => {
      current = later
      throw new ApiError(503, 'persistence')
    })
    renderRoute('/library?lens=all&preview=case-1&field=title', http)
    await user.click(
      await screen.findByRole('button', { name: /Preparation completed with failures/u }),
    )
    await user.click(await screen.findByRole('button', { name: 'Dismiss preparation' }))
    await waitFor(() => expect(http.dismissPreparation).toHaveBeenCalledOnce())
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: 'Dismiss preparation' })).toBeNull(),
    )

    await user.click(
      await screen.findByRole('button', { name: /Preparation completed with failures/u }),
    )
    expect(await screen.findByRole('button', { name: 'Dismiss preparation' })).toBeVisible()
    expect(screen.queryByText(/No answer came back/u)).toBeNull()
  })

  it('keeps a refused dismissal silent', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const runId = `preparation_run_${'e'.repeat(64)}`
    http.getPreparation = vi.fn(async () => terminalPreparation(runId))
    http.dismissPreparation = vi
      .fn<ReviewHttp['dismissPreparation']>()
      .mockRejectedValue(new ApiError(409, 'stale'))
    renderRoute('/library?lens=all&preview=case-1&field=title', http)
    await user.click(
      await screen.findByRole('button', { name: /Preparation completed with failures/u }),
    )
    await user.click(await screen.findByRole('button', { name: 'Dismiss preparation' }))
    await waitFor(() => expect(http.dismissPreparation).toHaveBeenCalledOnce())
    expect(screen.queryByText(/No answer came back/u)).toBeNull()
  })

  it('retries a failed live confirmation until authoritative HTTP succeeds', async () => {
    const http = createHttp()
    const updates = createLiveStream()
    const confirmed: PreparationView = {
      ...idlePreparation,
      schema_version: 'review-preparation-v3',
      recovery_required: false,
      active: true,
      actionable: false,
      paused: false,
      libraries: [],
      connections: [],
      presentation: {
        now: null,
        run_id: `preparation_run_${'b'.repeat(64)}`,
        state: 'starting',
        triggers: [
          {
            trigger: 'manual_scan',
            accepted_count: 1,
            first_accepted_at: 100,
            last_accepted_at: 100,
          },
        ],
        passage: { read: 0, searches_finished: 0, compared: 0, checked: 0, ready: 0, failed: 0 },
        active_books: [],
        active_overflow: 0,
        recent_completions: [],
        throughput_per_minute: 0,
        started_at: 100,
        updated_at: 100,
        completed_at: null,
        total: 0,
        dismissible: false,
      },
    }
    http.getPreparation = vi
      .fn<ReviewHttp['getPreparation']>()
      .mockResolvedValueOnce(confirmed)
      .mockRejectedValueOnce(new ApiError(503, 'unavailable'))
      .mockResolvedValue(confirmed)
    const { queryClient } = renderRoute('/library?lens=all', http, updates)

    const summary = await screen.findByRole('button', { name: /Preparation is starting/u })
    expect(summary).toBeVisible()
    await userEvent.click(summary)
    expect(await screen.findByRole('heading', { name: 'Preparation is starting' })).toBeVisible()
    // A starting run has nothing in flight and nothing finished, so those
    // sections are left out, and it has no rate yet (#1765).
    expect(screen.queryByRole('heading', { name: 'Now preparing' })).toBeNull()
    expect(screen.queryByRole('heading', { name: 'Recent completions' })).toBeNull()
    expect(screen.queryByText(/books\/min|No book finished/u)).toBeNull()
    // Mount the actual panel before controlling the fallback sampling cadence.
    vi.useFakeTimers()
    onTestFinished(() => {
      vi.useRealTimers()
    })
    act(() => updates.setState('degraded'))
    expect(
      screen.getByText(/Reconnecting… The progress shown is from before the connection dropped\./u),
    ).toBeVisible()
    act(() => updates.setState('live'))

    await act(() => vi.advanceTimersByTimeAsync(0))
    expect(http.getPreparation).toHaveBeenCalledTimes(2)
    expect(
      screen.getByText(/Reconnecting… The progress shown is from before the connection dropped\./u),
    ).toBeVisible()
    await act(() => vi.advanceTimersByTimeAsync(1_499))
    expect(http.getPreparation).toHaveBeenCalledTimes(2)
    expect(
      screen.getByText(/Reconnecting… The progress shown is from before the connection dropped\./u),
    ).toBeVisible()
    await act(() => vi.advanceTimersByTimeAsync(1))
    expect(http.getPreparation).toHaveBeenCalledTimes(3)
    expect(queryClient.getQueryState(['review-preparation'])?.status).toBe('success')
    expect(queryClient.getQueryData(['review-preparation'])).toBe(confirmed)
    expect(queryClient.getQueryData(['review-preparation-invalidation-debt'])).toBe(false)
    // Query publishes to React on its separate zero-delay notification turn.
    await act(() => vi.advanceTimersByTimeAsync(1))
    expect(http.getPreparation).toHaveBeenCalledTimes(3)
    expect(
      screen.queryByText(
        /Reconnecting… The progress shown is from before the connection dropped\./u,
      ),
    ).toBeNull()
  })

  it('shows the terminal first-boot measurement without a Library self-action', async () => {
    const previousMatchMedia = window.matchMedia
    vi.stubGlobal(
      'matchMedia',
      vi.fn(() => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })),
    )
    renderRoute('/library?lens=all', {
      ...createHttp(),
      getPreparation: vi.fn(async () => ({
        ...idlePreparation,
        schema_version: 'review-preparation-v3' as const,
        recovery_required: false,
        active: false,
        actionable: false,
        paused: false,
        first_boot: true,
        first_boot_complete: true,
        first_boot_works: 1,
        presentation: {
          run_id: `preparation_run_${'a'.repeat(64)}`,
          state: 'completed_with_failures' as const,
          triggers: [
            {
              trigger: 'initial_setup' as const,
              accepted_count: 1,
              first_accepted_at: 100,
              last_accepted_at: 100,
            },
          ],
          passage: { read: 1, searches_finished: 1, compared: 1, checked: 1, ready: 0, failed: 1 },
          active_books: [],
          active_overflow: 0,
          recent_completions: [
            { name: 'Unfinished work', outcome: 'failed' as const, completed_at: 101 },
          ],
          throughput_per_minute: 1,
          started_at: 100,
          updated_at: 101,
          completed_at: 101,
          total: 1,
          dismissible: true,
          now: { ready: 0, recorded: 0, not_matched: 0, failed: 1, in_progress: 0, scan_ids: [] },
        },
        libraries: [
          {
            blocked: 1,
            recorded: 0,
            not_matched: 0,
            checked: 1,
            connection: 'primary',
            library: 'books',
            library_id: 'books',
            ready: 0,
            rescan_requested: false,
            discovery_failure: null,
            next_scan_at: null,
            scan_id: null,
            state: 'completed' as const,
            total: 1,
            stages: [],
          },
        ],
      })),
    })

    const summary = await screen.findByRole('button', {
      name: /Preparation completed with failures/u,
    })
    expect(screen.getByRole('heading', { name: 'Works' })).toBeVisible()
    fireEvent.click(summary)
    expect(
      await screen.findByText(wholeText(finishedLine(101)), {
        selector: '.preparation-run-state',
      }),
    ).toBeVisible()
    // A completion is first-finish history, so its label is never a phrase the
    // run line uses for the books as they stand now (#1366).
    const completions = [...document.querySelectorAll('.preparation-completions small')].map(
      (label) => label.textContent,
    )
    expect(completions).toContain("Couldn't finish")
    for (const label of completions)
      expect(label).not.toMatch(
        /ready to browse|recorded, nothing to decide|not matched|could not finish/iu,
      )
    expect(screen.getByText('Unfinished work')).toBeVisible()
    expect(screen.getByRole('button', { name: 'Dismiss preparation' })).toBeVisible()
    vi.stubGlobal('matchMedia', previousMatchMedia)
  })

  it('keeps a target route pending until its selected field commits', () => {
    const presentation = {
      destination: 'authors' as const,
      sourceRevision: 'source-revision',
      target: 'target-search',
    }

    expect(
      advancePresentationSettled(presentation, 'target-search', 'target-revision', 'title'),
    ).toBe(false)
    expect(
      advancePresentationSettled(presentation, 'target-search', 'target-revision', 'authors'),
    ).toBe(true)
    expect(
      advancePresentationSettled(presentation, 'source-search', 'source-replacement', 'title'),
    ).toBe(true)
  })

  it('bounds and normalizes URL-owned library search state', () => {
    expect(
      normalizeLibrarySearch({ lens: 'all', q: 'title', cursor: 'next', preview: 'case-1' }),
    ).toEqual({
      lens: 'all',
      q: 'title',
      cursor: 'next',
      preview: 'case-1',
    })
    expect(normalizeLibrarySearch({ lens: 'hostile', q: 'x'.repeat(129) })).toEqual({ lens: 'all' })
  })

  it("keeps Covers' internal picks tab and drops an unknown one (#1372 PR 3)", () => {
    expect(normalizeLibrarySearch({ lens: 'all', view: 'covers', tab: 'picks' })).toEqual({
      lens: 'all',
      view: 'covers',
      tab: 'picks',
    })
    expect(normalizeLibrarySearch({ lens: 'all', view: 'covers', tab: 'calibrate' })).toEqual({
      lens: 'all',
      view: 'covers',
      tab: 'decide',
    })
  })

  it("keeps Switched's Show only under Switched and only as the server reads it (#2383)", () => {
    const covers = (search: Record<string, unknown>) =>
      normalizeLibrarySearch({ lens: 'all', view: 'covers', ...search })
    for (const show of ['taste-1', 'taste-999999999', 'below_floor', 'edition_preference'])
      expect(covers({ tab: 'switched', show })).toEqual({
        lens: 'all',
        view: 'covers',
        tab: 'switched',
        show,
      })
    expect(covers({ tab: 'all', show: 'below_floor' })).toEqual({
      lens: 'all',
      view: 'covers',
      tab: 'all',
    })
    for (const show of ['taste-0', 'taste-01', 'taste-1234567890', 'bogus', '', 7])
      expect(covers({ tab: 'switched', show })).toEqual({
        lens: 'all',
        view: 'covers',
        tab: 'switched',
      })
  })

  it.each(['needs_attention', 'no_attention_needed'] as const)(
    'keeps primary Library navigation active for the %s lens',
    async (lens) => {
      renderRoute(`/library?lens=${lens}`)
      expect(await screen.findByRole('heading', { level: 2, name: 'Works' })).toBeVisible()
      expect(screen.queryByText('Every work, with exceptions first')).toBeNull()
      expect(screen.getByRole('link', { name: 'Library' })).toHaveAttribute('aria-current', 'page')
    },
  )

  it('does not query successor lineage without a preview selection', async () => {
    const getCaseSuccessor = vi.fn<ReviewHttp['getCaseSuccessor']>()
    renderRoute('/library?lens=all', { ...createHttp(), getCaseSuccessor })

    expect(await screen.findByRole('heading', { level: 2, name: 'Works' })).toBeVisible()
    expect(getCaseSuccessor).not.toHaveBeenCalled()
  })

  it('keeps one heading outline on Library and review (#1288)', async () => {
    // Page h1, works and the work at h2, the question or completion at h3,
    // and never a level skipped on the way down.
    const outline = () => {
      // The closed key list is not shown, so its heading is not in the outline (#1337).
      const levels = [...document.querySelectorAll('main :is(h1, h2, h3, h4, h5, h6)')]
        .filter((heading) => !heading.closest('dialog:not([open])'))
        .map((heading) => `${heading.tagName.slice(1)} ${heading.textContent.trim()}`)
      const skips = levels.filter(
        (entry, index) => index > 0 && Number(entry[0]) > Number(levels[index - 1]?.[0]) + 1,
      )
      return { levels, skips }
    }
    const user = userEvent.setup()
    renderRoute('/library?lens=all&preview=case-1&field=title&attention=open')
    await screen.findByRole('heading', { level: 3, name: 'Which title should this work use?' })
    await screen.findByRole('heading', { level: 2, name: 'Attention' })
    const open = outline()
    expect(open.skips).toEqual([])
    expect(open.levels.slice(0, 2)).toEqual(['1 Library', '2 Works'])
    expect(open.levels).toEqual(
      expect.arrayContaining(['2 A Book', '3 Which title should this work use?', '2 Attention']),
    )
    await user.click(screen.getByRole('button', { name: 'Close' }))
    await user.click(await screen.findByRole('radio', { name: 'Choose proposed value: New title' }))
    await screen.findByRole('heading', { level: 3, name: 'Review complete' })
    const complete = outline()
    expect(complete.skips).toEqual([])
    expect(complete.levels).toEqual(expect.arrayContaining(['2 A Book', '3 Review complete']))
  })

  it('keeps the selected-work header as the only Library route-focus target', async () => {
    renderRoute('/library?lens=all&preview=case-1&field=title')
    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    const targets = document.querySelectorAll('[data-route-focus]')
    expect(targets).toHaveLength(1)
    expect(targets[0]).toHaveClass('selected-work-header')
  })

  it('puts compact selected-work navigation below the masthead and before the work', async () => {
    renderRoute('/library?lens=all&preview=case-1&field=title')
    const heading = await screen.findByRole('heading', { level: 2, name: 'A Book' })
    const back = screen.getByRole('button', { name: 'Back to works' })
    const attention = screen.getByRole('button', { name: 'Attention 1 work' })
    const masthead = document.querySelector('.masthead')
    if (!masthead) throw new Error('application fixture requires the masthead')

    expect(masthead.compareDocumentPosition(back) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(back.compareDocumentPosition(heading) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(
      attention.compareDocumentPosition(heading) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
    expect(screen.getByRole('heading', { level: 1, name: 'Library' })).toBeInTheDocument()
    // One Attention control, in the toolbar; Back to works leads the workspace (#1284).
    expect(screen.getAllByRole('button', { name: /^Attention/u })).toEqual([attention])
    expect(attention.closest('header[aria-label="Library controls"]')).not.toBeNull()
    expect(back).toHaveClass('compact-workspace-back')
    expect(back.parentElement?.firstElementChild).toBe(back)
    expect(back.parentElement).toHaveClass('library-workspace')
  })

  it('loads the critical library query and progressively reveals detail', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        title: 'item-1',
        subtitle: 'internal identity',
      })),
    }
    renderRoute('/library?lens=all&q=title', http)

    expect(await screen.findByRole('heading', { level: 2, name: 'Works' })).toBeVisible()
    expect(http.getLibrary).toHaveBeenCalledWith(
      { lens: 'all', q: 'title' },
      expect.any(AbortSignal),
      'foreground',
    )
    await user.click(await screen.findByRole('button', { name: /^A Book\./u }))
    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    expect(screen.queryByText('item-1')).toBeNull()
    expect(
      screen.getByText(wholeText('Author details unavailable · Books · Ebook (EPUB)')),
    ).toBeVisible()
    expect(http.getCaseDetail).toHaveBeenCalledWith('case-1', expect.any(AbortSignal), 'foreground')
    expect(screen.getByRole('link', { name: 'Evidence' })).toHaveAttribute(
      'href',
      '/review/case-1?field=title&lens=all&subview=evidence&q=title',
    )
    // History lies under More in the work's header (#1477, L1).
    expect(screen.queryByRole('link', { name: 'History' })).toBeNull()
    const actions = screen.getByRole('navigation', { name: 'Work actions' })
    await userEvent
      .setup()
      .click(within(actions).getByRole('button', { name: 'More for this work' }))
    expect(within(actions).getByRole('link', { name: 'History' })).toHaveAttribute(
      'href',
      '/review/case-1?field=title&lens=all&subview=history&q=title',
    )
  })

  it('opens a current summary and its source ledger for a work with no review case', async () => {
    const firstWork = library.works[0]
    if (!firstWork) throw new Error('library fixture requires one work')
    const baseWork = { ...firstWork }
    delete baseWork.reviewCaseId
    const failed = {
      ...baseWork,
      id: 'failed-work',
      title: 'Preparation unavailable',
      attentionCount: 0,
      attention: 'preparation_failed' as const,
      // Neither a case nor a report: there is nothing here to open.
      detailUrl: null,
      detailKind: null,
      preparation: {
        attempt: 1,
        checkGivenUp: false,
        diagnosticReference: 'prep-0123456789abcdef',
        mediaHealth: [],
        provider: 'hardcover-main',
        reason: 'A source refused access.',
        recovery: 'Check it in Settings → Metadata sources, then scan this library again.',
        recoveryAttempt: 0,
        stage: 'provider' as const,
        status: 'authentication' as const,
      },
      preparationOutcomes: [
        {
          companionIsbn: false,
          anchored: false,
          coverOnly: false,
          providerRequests: 1,
          laneKind: 'work' as const,
          provider: 'hardcover-main',
          reason: 'Nothing was recorded from it. Check it in Settings → Metadata sources.',
          status: 'authentication' as const,
        },
      ],
      summary: {
        state: 'preparation_failed' as const,
        reason: 'A source refused access.',
        fields: [],
      },
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async (search: LibrarySearch) => ({
        lens: search.lens,
        listing: library.listing,
        page: 1,
        counts: { attention: 0, all: 1, clear: 0, notMatched: 0, failed: 1, flagged: 0, new: 0 },
        works: [failed],
      })),
    }
    renderRoute('/library?lens=all', http)

    expect(await screen.findByText('Could not finish', { selector: '.status-pill' })).toBeVisible()
    // Counted as failed beside the Works count, never as needing no attention,
    // under its own heading in All (#1413).
    expect(await screen.findByText('1 work · 1 could not finish')).toBeVisible()
    expect(screen.getByRole('heading', { name: 'Could not finish' })).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Settled' })).toBeNull()
    const terminal = document.querySelector('.library-work-row.is-terminal')
    expect(terminal?.tagName).toBe('ARTICLE')
    expect(terminal).toHaveAttribute('aria-label', 'Could not finish')
    expect(terminal?.querySelector('button, a, details, [tabindex]')).toBeNull()
    expect(screen.queryByRole('button', { name: /^Preparation unavailable\./u })).toBeNull()
    expect(terminal).toHaveTextContent(
      'Check it in Settings → Metadata sources, then scan this library again.',
    )
    expect(screen.getByText('prep-0123456789abcdef')).toBeVisible()

    // Its own lens reads only failed works, alphabetically and without a group.
    await userEvent.setup().click(screen.getByRole('link', { name: 'Could not finish' }))
    await waitFor(() =>
      expect(http.getLibrary).toHaveBeenCalledWith(
        expect.objectContaining({ lens: 'preparation_failed' }),
        expect.anything(),
        expect.anything(),
      ),
    )
    expect(await screen.findByRole('link', { name: 'Could not finish' })).toHaveAttribute(
      'aria-current',
      'true',
    )
    expect(screen.queryByRole('heading', { name: 'Could not finish' })).toBeNull()
    expect(screen.getByText('Could not finish', { selector: '.status-pill' })).toBeVisible()
  })

  it.each([
    { chapterBasis: false, entry: 'click' },
    { chapterBasis: true, entry: 'click' },
    { chapterBasis: false, entry: 'desktop' },
    { chapterBasis: false, entry: 'resize' },
    { chapterBasis: false, entry: 'conflicting-preview' },
  ])(
    'opens recorded audiobook evidence with $chapterBasis attribution via $entry',
    async ({ chapterBasis, entry }) => {
      const user = userEvent.setup()
      const firstWork = library.works[0]
      if (!firstWork) throw new Error('library fixture requires one work')
      const baseWork = { ...firstWork }
      delete baseWork.reviewCaseId
      const detailUrl = '/api/v1/library/report?connection=primary&library=audio&item=item-9'
      const recorded = {
        ...baseWork,
        id: 'library_work_audio',
        workId: 'library_work_audio',
        title: 'Recorded work',
        mediaKind: 'm4b' as const,
        attentionCount: 0,
        attention: 'no_attention_needed' as const,
        detailUrl,
        detailKind: 'report' as const,
        summary: {
          state: 'no_decision_recorded' as const,
          reason: 'Nothing to decide for this work.',
          fields: [],
        },
        // An audiobook whose providers admitted no work identity completes on
        // the recorded outcome, so it reports no preparation failure at all.
        // The row must not read as a failure, and must open (#966).
        preparation: null,
      }
      const getReportDetail = vi.fn<ReviewHttp['getReportDetail']>(async () => ({
        chapters: [
          { endMilliseconds: 1_800_000, ordinal: 1, startMilliseconds: 0, title: 'Chapter One' },
        ],
        chaptersTruncated: false,
        connection: 'primary',
        coverPresent: true,
        coverSurface: 'container_stream',
        evidence: [
          {
            basis: 'sidecar',
            passage: null,
            kind: 'asin',
            role: null,
            state: 'valid',
            value: 'B0CW1KL2QD',
          },
          {
            basis: 'sidecar',
            passage: null,
            kind: 'contributor',
            role: 'narrator',
            state: 'valid',
            value: 'Recorded Narrator',
          },
          {
            basis: 'embedded_tag',
            passage: null,
            kind: 'duration',
            role: null,
            state: 'valid',
            value: '43200.000',
          },
          {
            basis: 'path',
            passage: null,
            kind: 'asin',
            role: null,
            state: 'malformed',
            value: 'B0XXXXXXXX',
          },
          {
            basis: 'path',
            passage: null,
            kind: 'duration',
            role: null,
            state: 'malformed',
            value: '7200',
          },
        ],
        evidenceTruncated: false,
        item: 'item-9',
        library: 'audio',
        mediaHealth: [
          {
            bound:
              'A complete recording runs within 1 min 30 s of the edition’s stated running time.',
            cited: ['local_abc123', 'audible-product-B0SYNE7P1K'],
            expected: '20 h stated by this edition',
            kind: 'runtime_short_of_provider' as const,
            observed: '12 h of local audio, 8 h shorter than this edition',
            tracks: [],
          },
        ],
        sidecarsSetAside: [],
        mediaKind: 'm4b' as const,
        providerSources: [
          {
            companionIsbn: false,
            anchored: false,
            coverOnly: false,
            providerRequests: 1,
            laneKind: 'asin' as const,
            provider: 'Audnexus',
            reason: 'The provider had nothing matching this work.',
            status: 'no_match' as const,
          },
        ],
        providerEvidence: [],
        providerEvidenceTruncated: false,
        audiobookReviewScope: chapterBasis ? ('recording' as const) : null,
        recordingIdentityBasis: chapterBasis
          ? {
              basis: 'chapter_runtime_and_structure' as const,
              provider: 'Audnexus',
              candidate: 'recording-1',
            }
          : null,
        recordingAdmissionBasis: null,
        reportId: 'report_' + 'a'.repeat(64),
        title: 'Recorded work',
      }))
      const http: ReviewHttp = {
        ...createHttp(),
        getReportDetail,
        getLibrary: vi.fn(async () => ({
          lens: 'all' as const,
          listing: library.listing,
          page: 1,
          counts: { attention: 0, all: 1, clear: 1, notMatched: 0, failed: 0, flagged: 0, new: 0 },
          works: [...library.works, recorded],
        })),
      }
      const previousMatchMedia = window.matchMedia
      const changes = new Set<() => void>()
      const media = {
        matches: entry !== 'resize',
        addEventListener: (_type: string, listener: () => void) => changes.add(listener),
        removeEventListener: (_type: string, listener: () => void) => changes.delete(listener),
      }
      vi.stubGlobal(
        'matchMedia',
        vi.fn(() => media),
      )
      const route =
        entry === 'click'
          ? '/library?lens=all'
          : `/library?lens=all&work=library_work_audio${entry === 'conflicting-preview' ? '&preview=case-1' : ''}`
      const { router } = renderRoute(route, http)

      const row = await screen.findByRole('button', { name: /^Recorded work\./u })
      expect(row).not.toHaveClass('is-terminal')
      expect(document.querySelector('.library-work-row.is-terminal')).toBeNull()
      expect(row).toHaveTextContent('Recorded, nothing to decide')

      if (entry === 'click') {
        await waitFor(() => expect(router.state.location.search.preview).toBe('case-1'))
        await user.click(row)
      }
      if (entry === 'resize') {
        act(() => {
          media.matches = true
          changes.forEach((listener) => listener())
        })
      }
      await waitFor(() => expect(row).toHaveAttribute('aria-current', 'true'))
      expect(document.querySelectorAll('.library-work-row[aria-current="true"]')).toHaveLength(1)
      expect(router.state.location.search.work).toBe('library_work_audio')
      if (entry !== 'conflicting-preview')
        expect(router.state.location.search.preview).toBeUndefined()

      const evidence = await screen.findByRole('region', { name: 'Recorded evidence' })
      if (chapterBasis) {
        expect(
          within(evidence).getByRole('region', { name: 'How this recording was matched' }),
        ).toHaveTextContent(
          'Its chapter timings and structure confirm this recording, since no total running time is available.',
        )
      } else {
        expect(
          within(evidence).queryByRole('region', { name: 'How this recording was matched' }),
        ).toBeNull()
      }
      expect(getReportDetail).toHaveBeenCalledWith(detailUrl, expect.anything(), 'foreground')
      expect(within(evidence).getByText('B0CW1KL2QD')).toBeVisible()
      expect(within(evidence).getByText('Recorded Narrator')).toBeVisible()
      // A running time reads in hours and minutes, never as raw seconds (#1286).
      expect(within(evidence).getByText('12 h')).toBeVisible()
      expect(within(evidence).queryByText(/43200/u)).toBeNull()
      // A running time the extraction could not trust is no running time: it
      // keeps its recorded text rather than reading as `2 h` (#1286 C5).
      expect(within(evidence).getByText('7200')).toBeVisible()
      expect(within(evidence).queryByText('2 h')).toBeNull()
      // A claim the extraction could not trust must not read as sound evidence.
      expect(within(evidence).getAllByText(/Unreadable/u)).toHaveLength(2)
      expect(within(evidence).getByText(/Embedded cover art is present/u)).toBeVisible()
      // What is wrong with the media, stated as its own section: the observation,
      // the rule it broke, and what it was read from -- with the opaque local
      // reference standing for the evidence it points at rather than shown.
      const health = within(evidence).getByRole('region', { name: 'Media health' })
      expect(within(health).getByText('Shorter than the edition')).toBeVisible()
      expect(
        within(health).getByText(
          /12 h of local audio, 8 h shorter than this edition · expected 20 h/u,
        ),
      ).toBeVisible()
      expect(
        within(health).getByText(
          'A complete recording runs within 1 min 30 s of the edition’s stated running time.',
        ),
      ).toBeVisible()
      expect(
        within(health).getByText('Read from local evidence, Audible product B0SYNE7P1K'),
      ).toBeVisible()
      // Chapters are a bounded structured section, disclosed like the source
      // ledger beside them rather than filling the panel.
      await user.click(within(evidence).getByText(/Chapters \(1\)/u))
      expect(within(evidence).getByText('Chapter One')).toBeVisible()
      expect(within(evidence).getByText('00:00:00 – 00:30:00')).toBeVisible()
      vi.stubGlobal('matchMedia', previousMatchMedia)
    },
  )

  it('marks an oversized recorded value as truncated', async () => {
    const firstWork = library.works[0]
    if (!firstWork) throw new Error('library fixture requires one work')
    const baseWork = { ...firstWork }
    delete baseWork.reviewCaseId
    const detailUrl = '/api/v1/library/report?connection=primary&library=ebooks&item=item-5'
    const recorded = {
      ...baseWork,
      id: 'library_work_long',
      workId: 'library_work_long',
      title: 'Long description work',
      attentionCount: 0,
      attention: 'no_attention_needed' as const,
      detailUrl,
      detailKind: 'report' as const,
      summary: {
        state: 'no_decision_recorded' as const,
        reason: 'Nothing to decide for this work.',
        fields: [],
      },
    }
    const claim = (state: 'oversized' | 'valid', value: string) => ({
      basis: 'package_metadata' as const,
      passage: null,
      kind: 'description' as const,
      role: null,
      state,
      value,
    })
    const previousMatchMedia = window.matchMedia
    vi.stubGlobal(
      'matchMedia',
      vi.fn(() => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })),
    )
    renderRoute('/library?lens=all&work=library_work_long', {
      ...createHttp(),
      getReportDetail: vi.fn<ReviewHttp['getReportDetail']>(async () => ({
        chapters: [],
        chaptersTruncated: false,
        connection: 'primary',
        coverPresent: false,
        coverSurface: null,
        evidence: [
          claim('oversized', 'The beginning of a long description'),
          claim('valid', 'Whole'),
        ],
        evidenceTruncated: false,
        item: 'item-5',
        library: 'ebooks',
        mediaHealth: [],
        sidecarsSetAside: [],
        mediaKind: 'epub' as const,
        providerSources: [],
        providerEvidence: [],
        providerEvidenceTruncated: false,
        audiobookReviewScope: null,
        recordingIdentityBasis: null,
        recordingAdmissionBasis: null,
        reportId: 'report_' + 'b'.repeat(64),
        title: 'Long description work',
      })),
      getLibrary: vi.fn(async () => ({ ...library, works: [...library.works, recorded] })),
    })
    const evidence = await screen.findByRole('region', { name: 'Recorded evidence' })
    const [oversized, whole] = within(evidence).getAllByRole('definition')
    expect(oversized).toHaveTextContent(/^The beginning of a long description…/u)
    expect(oversized).toHaveTextContent('Only the beginning is shown')
    expect(whole).not.toHaveTextContent('…')
    expect(whole).not.toHaveTextContent('Only the beginning is shown')
    vi.stubGlobal('matchMedia', previousMatchMedia)
  })

  it.each(['mismatch', 'success', 'held read'] as const)(
    'moves focus to what replaces the recorded evidence Try again after a %s (#1742)',
    async (outcome) => {
      const user = userEvent.setup()
      let release: () => void = () => undefined
      const firstWork = library.works[0]
      if (!firstWork) throw new Error('library fixture requires one work')
      const baseWork = { ...firstWork }
      delete baseWork.reviewCaseId
      const recorded = {
        ...baseWork,
        id: 'library_work_retry',
        workId: 'library_work_retry',
        title: 'Retried evidence work',
        attentionCount: 0,
        attention: 'no_attention_needed' as const,
        detailUrl: '/api/v1/library/report?connection=primary&library=ebooks&item=item-6',
        detailKind: 'report' as const,
        summary: {
          state: 'no_decision_recorded' as const,
          reason: 'No review decision is recorded.',
          fields: [],
        },
      }
      let reads = 0
      renderRoute('/library?lens=all&work=library_work_retry', {
        ...createHttp(),
        getReportDetail: vi.fn<ReviewHttp['getReportDetail']>(async () => {
          reads += 1
          if (reads === 1) throw new ApiError(503, 'unavailable')
          if (outcome === 'mismatch') throw new BuildMismatchError()
          if (outcome === 'held read')
            await new Promise<void>((resolve) => {
              release = resolve
            })
          return {
            chapters: [],
            chaptersTruncated: false,
            connection: 'primary',
            coverPresent: false,
            coverSurface: null,
            evidence: [],
            evidenceTruncated: false,
            item: 'item-6',
            library: 'ebooks',
            mediaHealth: [],
            sidecarsSetAside: [],
            mediaKind: 'epub' as const,
            providerSources: [],
            providerEvidence: [],
            providerEvidenceTruncated: false,
            audiobookReviewScope: null,
            recordingIdentityBasis: null,
            recordingAdmissionBasis: null,
            reportId: 'report_' + 'c'.repeat(64),
            title: 'Retried evidence work',
          }
        }),
        getLibrary: vi.fn(async () => ({ ...library, works: [...library.works, recorded] })),
      })
      const failure = await screen.findByText(/Recorded evidence could not be loaded\./u)
      // The route's ready focus is deferred a frame and applies while focus is
      // still where the route left it, the page. On a slow runner that frame
      // can land after this retry settles, when focus is briefly on the page
      // again, and take it to the work's header first. Let it land before the
      // reader acts, as it does for a reader.
      await waitFor(() => expect(document.querySelector('.selected-work-header')).toHaveFocus())
      await user.click(within(failure).getByRole('button', { name: 'Try again' }))
      if (outcome === 'held read') {
        // A first-read retry renders the loading line in place of Try again.
        const loading = await screen.findByText('Loading recorded evidence…')
        expect(document.body).not.toHaveFocus()
        expect(document.activeElement).toContainElement(loading)
        release()
      }
      const target =
        outcome === 'mismatch'
          ? await screen.findByRole('button', { name: 'Reload' })
          : await screen.findByRole('heading', { name: 'Recorded evidence' })
      await waitFor(() => expect(target).toHaveFocus())
      expect(document.body).not.toHaveFocus()
    },
  )

  it('does not let a retained report hide the latest real preparation failure', async () => {
    const firstWork = library.works[0]
    if (!firstWork) throw new Error('library fixture requires one work')
    const baseWork = { ...firstWork }
    delete baseWork.reviewCaseId
    const masked = {
      ...baseWork,
      id: 'library_work_masked',
      workId: 'library_work_masked',
      title: 'Retained work',
      attentionCount: 0,
      attention: 'no_attention_needed' as const,
      // Its earlier report is still browsable, but the latest attempt failed
      // for a real reason the owner has to act on.
      detailUrl: '/api/v1/library/report?connection=primary&library=ebooks&item=item-7',
      detailKind: 'report' as const,
      preparation: {
        attempt: 1,
        checkGivenUp: false,
        diagnosticReference: 'prep-masked-0123456789',
        mediaHealth: [],
        provider: 'hardcover-main',
        reason: 'A source refused access.',
        recovery: 'Check it in Settings → Metadata sources, then scan this library again.',
        recoveryAttempt: 0,
        stage: 'provider' as const,
        status: 'authentication' as const,
      },
      // The retained report matched nothing, which the failure still outranks.
      summary: {
        fields: [],
        reason: 'Nothing to decide for this work.',
        state: 'not_matched_no_match' as const,
      },
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => ({
        lens: 'all' as const,
        listing: library.listing,
        page: 1,
        counts: { attention: 0, all: 1, clear: 1, notMatched: 0, failed: 0, flagged: 0, new: 0 },
        works: [masked],
      })),
    }
    renderRoute('/library?lens=all', http)

    const row = await screen.findByRole('button', { name: /^Retained work\./u })
    // Openable, because the evidence is real -- but not reported as a success.
    expect(row).toHaveTextContent('Could not finish')
    expect(row).not.toHaveTextContent('Recorded, nothing to decide')
    expect(row).not.toHaveTextContent('No source matched')
    expect(row).toHaveAccessibleName(/Could not finish/u)
    expect(row).not.toHaveAccessibleName(/No source matched/u)
    expect(screen.getByRole('heading', { name: 'Could not finish' })).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Settled' })).toBeNull()
    expect(row.querySelector('.status-pill.is-notice')).not.toBeNull()
  })

  it('lists works no provider matched under their own lens, each with one reason (#1407)', async () => {
    const user = userEvent.setup()
    const firstWork = library.works[0]
    if (!firstWork) throw new Error('library fixture requires one work')
    const baseWork = { ...firstWork }
    delete baseWork.reviewCaseId
    const unmatched = (
      key: string,
      state:
        | 'not_matched_refused'
        | 'not_matched_unavailable_scheduled'
        | 'not_matched_unavailable'
        | 'not_matched_adapter_fault'
        | 'not_matched_no_match',
    ) => ({
      ...baseWork,
      id: `library_work_${key}`,
      workId: `library_work_${key}`,
      title: `Unmatched ${key}`,
      attentionCount: 0,
      attention: 'not_matched' as const,
      detailUrl: `/api/v1/library/report?connection=primary&library=ebooks&item=${key}`,
      detailKind: 'report' as const,
      preparation: null,
      preparationOutcomes: [],
      summary: { fields: [], reason: 'Nothing to decide for this work.', state },
    })
    const works = [
      unmatched('refused', 'not_matched_refused'),
      unmatched('scheduled', 'not_matched_unavailable_scheduled'),
      unmatched('unavailable', 'not_matched_unavailable'),
      unmatched('fault', 'not_matched_adapter_fault'),
      unmatched('nothing', 'not_matched_no_match'),
    ]
    const getLibrary = vi.fn(async (search: LibrarySearch) => ({
      lens: search.lens,
      listing: library.listing,
      page: 1,
      counts: { attention: 0, all: 5, clear: 0, notMatched: 5, failed: 0, flagged: 0, new: 0 },
      works,
    }))
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary })

    const lens = await screen.findByRole('link', { name: 'Not matched' })
    // The count sits beside the Works count, in the same words.
    expect(await screen.findByText('5 works · 5 not matched')).toBeVisible()
    expect(
      within(screen.getByRole('navigation', { name: 'Library lenses' })).getAllByRole('link'),
    ).toHaveLength(6)
    expect(screen.getByRole('heading', { name: 'Not matched' })).toBeVisible()
    for (const [key, reason] of [
      ['refused', 'Found, but not this work'],
      ['scheduled', 'Sources unavailable, retry scheduled'],
      ['unavailable', 'Sources unavailable'],
      ['fault', 'Failed in Mechanical Librarian'],
      ['nothing', 'No source matched'],
    ] as const) {
      const row = screen.getByRole('button', { name: new RegExp(`^Unmatched ${key}\\.`, 'u') })
      const status = row.querySelector('.library-work-status > span')
      expect(status).toHaveTextContent(new RegExp(`^${reason}$`, 'u'))
      expect(status).toHaveClass('status-pill', 'is-accent')
      expect(row).not.toHaveTextContent('Recorded, nothing to decide')
    }

    await user.click(lens)
    await waitFor(() =>
      expect(getLibrary).toHaveBeenCalledWith(
        expect.objectContaining({ lens: 'not_matched' }),
        expect.anything(),
        expect.anything(),
      ),
    )
    expect(await screen.findByRole('link', { name: 'Not matched' })).toHaveAttribute(
      'aria-current',
      'true',
    )
    // Inside its own lens the rows need no group heading.
    expect(screen.queryByRole('heading', { name: 'Not matched' })).toBeNull()
  })

  it('names the Not matched lens without a count it could not read', async () => {
    renderRoute('/library?lens=all', {
      ...createHttp(),
      getLibrary: vi.fn(async () => {
        throw new ApiError(503, 'unavailable')
      }),
    })
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Works could not be loaded. If trying again does not help, restart Mechanical Librarian.',
    )
    expect(screen.getByRole('link', { name: 'Not matched' })).toBeVisible()
  })

  it('adds Not matched and Could not finish to the Works count only when there is one to state and no search (#1407, #1413)', async () => {
    const page = (search: LibrarySearch, notMatched: number, failed = 0) => ({
      lens: search.lens,
      listing: library.listing,
      page: 1,
      counts: {
        attention: 0,
        all: 2,
        clear: 2 - notMatched - failed,
        notMatched,
        failed,
        flagged: 0,
        new: 0,
      },
      works: [],
    })
    const counted = async (getLibrary: ReviewHttp['getLibrary']) => {
      cleanup()
      renderRoute('/library?lens=not_matched', { ...createHttp(), getLibrary })
      const header = (await screen.findByRole('heading', { name: 'Works' })).parentElement
      if (!header) throw new Error('the Works heading has a header')
      return within(header).getByRole('status')
    }
    let status = await counted(vi.fn(async (search: LibrarySearch) => page(search, 0)))
    await waitFor(() => expect(status).toHaveTextContent(/^2 works$/u))
    status = await counted(
      vi.fn(async (search: LibrarySearch) =>
        search.lens === 'all' ? new Promise<never>(() => undefined) : page(search, 1),
      ),
    )
    await waitFor(() => expect(status).toHaveTextContent(/^2 works · …$/u))
    status = await counted(vi.fn(async (search: LibrarySearch) => page(search, 1, 1)))
    await waitFor(() =>
      expect(status).toHaveTextContent(/^2 works · 1 not matched · 1 could not finish$/u),
    )
    status = await counted(vi.fn(async (search: LibrarySearch) => page(search, 0, 1)))
    await waitFor(() => expect(status).toHaveTextContent(/^2 works · 1 could not finish$/u))
    status = await counted(
      vi.fn(async (search: LibrarySearch) => {
        if (search.lens === 'all') throw new ApiError(503, 'unavailable')
        return page(search, 1)
      }),
    )
    await waitFor(() => expect(status).toHaveTextContent(/^2 works$/u))
    // A search scopes the list, so the library-wide figure stays out of it.
    cleanup()
    renderRoute('/library?lens=not_matched&q=work', {
      ...createHttp(),
      getLibrary: vi.fn(async (search: LibrarySearch) => page(search, 1)),
    })
    const searched = within(
      (await screen.findByRole('heading', { name: 'Works' })).parentElement ?? document.body,
    ).getByRole('status')
    await waitFor(() => expect(searched).toHaveTextContent(/^Found 1 of 1 work not matched$/u))
  })

  it('keeps an unknown lens out of the URL it reads (#1407)', () => {
    expect(normalizeLibrarySearch({ lens: 'not_matched' })).toEqual({ lens: 'not_matched' })
    expect(normalizeLibrarySearch({ lens: 'not_matched_refused' })).toEqual({ lens: 'all' })
    expect(normalizeLibrarySearch({ lens: 'preparation_failed' })).toEqual({
      lens: 'preparation_failed',
    })
  })

  it('states media health on an openable row whose latest preparation could not read a file', async () => {
    const firstWork = library.works[0]
    if (!firstWork) throw new Error('library fixture requires one work')
    const baseWork = { ...firstWork }
    delete baseWork.reviewCaseId
    const retained = {
      ...baseWork,
      id: 'library_work_unreadable',
      workId: 'library_work_unreadable',
      title: 'Retained audiobook',
      attentionCount: 0,
      attention: 'no_attention_needed' as const,
      detailUrl: '/api/v1/library/report?connection=primary&library=audio&item=item-8',
      detailKind: 'report' as const,
      preparation: {
        attempt: 1,
        checkGivenUp: false,
        diagnosticReference: 'prep-unreadable-0123456789',
        mediaHealth: [
          {
            bound: 'Every declared track is readable by the installed decoder.',
            cited: ['track_4'],
            expected: null,
            kind: 'media_unreadable' as const,
            observed: null,
            tracks: [4],
          },
        ],
        provider: 'audiobookshelf-main',
        reason: 'One file in this work could not be read.',
        recovery: 'Repair or replace the unreadable file, then scan this library again.',
        recoveryAttempt: 0,
        stage: 'extraction' as const,
        status: 'unreadable_media' as const,
      },
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => ({
        lens: 'all' as const,
        listing: library.listing,
        page: 1,
        counts: { attention: 0, all: 1, clear: 1, notMatched: 0, failed: 0, flagged: 0, new: 0 },
        works: [retained],
      })),
    }
    renderRoute('/library?lens=all', http)

    // The row stays openable because the earlier evidence is real, and the
    // observation the failure produced travels with it instead of being
    // dropped with the terminal panel it used to live in.
    const row = await screen.findByRole('button', { name: /^Retained audiobook\./u })
    expect(row).toHaveTextContent('Could not finish')
    const health = screen.getByRole('region', { name: 'Media health' })
    expect(within(health).getByText('Audio could not be read')).toBeVisible()
    expect(within(health).getByText('Read from track_4')).toBeVisible()
    expect(row).not.toContainElement(health)
  })

  it.each([
    ['item_no_media', 'No file in Audiobookshelf'],
    ['item_oversized', 'Details too large'],
  ] as const)(
    'labels %s without a stage phrase, since nothing was read (#2013)',
    async (status, label) => {
      const firstWork = library.works[0]
      if (!firstWork) throw new Error('library fixture requires one work')
      const baseWork = { ...firstWork }
      delete baseWork.reviewCaseId
      const recovery =
        status === 'item_oversized'
          ? 'Raise it in Settings → Background work, or check this work in Audiobookshelf, then scan this library again.'
          : 'Add its file in Audiobookshelf, then scan this library again.'
      const unread = {
        ...baseWork,
        id: 'library_work_unread',
        workId: 'library_work_unread',
        title: 'Unread book',
        attentionCount: 0,
        attention: 'preparation_failed' as const,
        detailUrl: null,
        detailKind: null,
        preparation: {
          attempt: 0,
          checkGivenUp: false,
          diagnosticReference: 'prep-0123456789abcdef',
          mediaHealth: [],
          provider: '',
          reason: 'Audiobookshelf has no audio or ebook file for this work.',
          recovery,
          recoveryAttempt: 0,
          stage: 'extraction' as const,
          status,
        },
      }
      renderRoute('/library?lens=all&work=library_work_unread', {
        ...createHttp(),
        getLibrary: vi.fn(async () => ({ ...library, works: [...library.works, unread] })),
      })
      const condition = await screen.findByRole('complementary', {
        name: 'Preparation notice',
      })
      expect(within(condition).getByText(label, { selector: 'strong' })).toBeVisible()
      expect(condition).not.toHaveTextContent('while reading the file')
      expect(condition).toHaveTextContent(recovery)
      if (status === 'item_oversized') {
        expect(
          within(condition).getByRole('link', { name: 'Settings → Background work' }),
        ).toHaveAttribute('href', '/settings?group=background')
      }
    },
  )

  it.each([
    [
      'multi_file_budget_exceeded',
      'Audiobook too large to read',
      'This audiobook has more files, audio or tag text than Mechanical Librarian reads as one work.',
      'Use fewer or smaller files, or shorten their tags, then scan this library again.',
    ],
    [
      'multi_file_time_exceeded',
      'Audiobook took too long to read',
      'Mechanical Librarian could not read this audiobook’s files within ten minutes.',
      'Check the storage they are on and how busy the machine running Mechanical Librarian is, then scan this library again.',
    ],
    [
      'unreadable_media',
      'Unreadable media while reading the file',
      'One of this work’s files could not be read. It is track 3 of its audio files.',
      'Replace it with a readable copy, then scan this library again.',
    ],
  ] as const)(
    'heads a %s work panel with its label and stage as the status decides',
    async (status, heading, reason, recovery) => {
      const firstWork = library.works[0]
      if (!firstWork) throw new Error('library fixture requires one work')
      const baseWork = { ...firstWork }
      delete baseWork.reviewCaseId
      const stopped = {
        ...baseWork,
        id: 'library_work_stopped',
        workId: 'library_work_stopped',
        title: 'Stopped audiobook',
        attentionCount: 0,
        attention: 'preparation_failed' as const,
        detailUrl: null,
        detailKind: null,
        preparation: {
          attempt: 1,
          checkGivenUp: false,
          diagnosticReference: 'prep-0123456789abcdef',
          mediaHealth: [],
          provider: 'provider',
          reason,
          recovery,
          recoveryAttempt: 0,
          stage: 'extraction' as const,
          status,
        },
      }
      renderRoute('/library?lens=all&work=library_work_stopped', {
        ...createHttp(),
        getLibrary: vi.fn(async () => ({ ...library, works: [...library.works, stopped] })),
      })
      const condition = await screen.findByRole('complementary', {
        name: 'Preparation notice',
      })
      expect(condition.querySelector('strong')).toHaveTextContent(new RegExp(`^${heading}$`, 'u'))
      expect(condition).toHaveTextContent(`${reason} ${recovery}`)
    },
  )

  it('links the settings an inert could-not-finish row names (#2013)', async () => {
    const firstWork = library.works[0]
    if (!firstWork) throw new Error('library fixture requires one work')
    const baseWork = { ...firstWork }
    delete baseWork.reviewCaseId
    const unread = {
      ...baseWork,
      id: 'library_work_oversized',
      workId: 'library_work_oversized',
      title: 'Oversized book',
      attentionCount: 0,
      attention: 'preparation_failed' as const,
      detailUrl: null,
      detailKind: null,
      preparation: {
        attempt: 0,
        checkGivenUp: false,
        diagnosticReference: 'prep-0123456789abcdef',
        mediaHealth: [],
        provider: '',
        reason: 'This work’s details are over the Audiobookshelf response limit.',
        recovery:
          'Raise it in Settings → Background work, or check this work in Audiobookshelf, then scan this library again.',
        recoveryAttempt: 0,
        stage: 'extraction' as const,
        status: 'item_oversized' as const,
      },
    }
    renderRoute('/library?lens=all', {
      ...createHttp(),
      getLibrary: vi.fn(async () => ({ ...library, works: [...library.works, unread] })),
    })
    const title = await screen.findByText('Oversized book', { selector: 'strong *' })
    const row = title.closest('article')
    if (!row) throw new Error('the unread work renders as an inert row')
    expect(within(row).getByRole('link', { name: 'Settings → Background work' })).toHaveAttribute(
      'href',
      '/settings?group=background',
    )
    expect(row).toHaveTextContent(
      'over the Audiobookshelf response limit. Raise it in Settings → Background work, or check this work in Audiobookshelf, then scan this library again.',
    )
  })

  it('keeps a current case selectable while exposing its terminal preparation diagnostic', async () => {
    const user = userEvent.setup()
    const firstWork = library.works[0]
    if (!firstWork) throw new Error('library fixture requires one work')
    const current = {
      ...firstWork,
      preparation: {
        attempt: 1,
        checkGivenUp: false,
        diagnosticReference: 'prep-safe-0123456789abcdef',
        mediaHealth: [],
        provider: 'hardcover-main',
        reason: 'A <script> hostile diagnostic remains safe.',
        recovery: 'Scan again only after the source condition is corrected.',
        recoveryAttempt: 0,
        stage: 'provider' as const,
        status: 'failed' as const,
      },
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => ({
        lens: 'all' as const,
        listing: library.listing,
        page: 1,
        counts: { attention: 1, all: 1, clear: 0, notMatched: 0, failed: 0, flagged: 0, new: 0 },
        works: [current],
      })),
    }
    renderRoute('/library?lens=all', http)

    const card = await screen.findByRole('button', { name: /^A Book./u })
    expect(card).not.toHaveClass('is-terminal')
    expect(card).toHaveTextContent('A <script> hostile diagnostic remains safe.')
    expect(card).toHaveAccessibleDescription(
      /A <script> hostile diagnostic remains safe\. Scan again only after the source condition is corrected\. Reference: prep-safe-0123456789abcdef/u,
    )
    // The server's reason already names the step; the raw stage code is not shown.
    expect(card).not.toHaveTextContent(/provider:/u)
    expect(screen.getByText('prep-safe-0123456789abcdef')).toBeVisible()
    expect(screen.queryByRole('button', { name: /retry/i })).toBeNull()
    card.focus()
    fireEvent.keyDown(card, { key: 'Enter' })
    await user.click(card)
    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
  })

  it('keeps an open case-less work open when a search hides its card', async () => {
    const user = userEvent.setup()
    const firstWork = library.works[0]
    if (!firstWork) throw new Error('library fixture requires one work')
    const orphan = { ...firstWork }
    delete orphan.reviewCaseId
    const listed = {
      ...orphan,
      id: 'orphan-work',
      workId: 'work-orphan',
      title: 'Unfiled observation',
      attentionCount: 0,
      summary: {
        state: 'no_decision_recorded' as const,
        reason: 'Nothing to decide for this work.',
        fields: [
          { destination: 'title' as const, state: 'value' as const, value: 'Unfiled observation' },
        ],
      },
    }
    const getLibrary = vi.fn(async (search: { q?: string }) => ({
      lens: 'all' as const,
      listing: library.listing,
      page: 1,
      counts: { attention: 0, all: 1, clear: 1, notMatched: 0, failed: 0, flagged: 0, new: 0 },
      works: search.q ? [] : [listed],
    }))
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary })

    await user.click(await screen.findByRole('button', { name: /^Unfiled observation\./u }))
    expect(
      await screen.findByRole('heading', { level: 2, name: 'Unfiled observation' }),
    ).toBeVisible()
    expect(screen.queryByRole('link', { name: 'Evidence' })).toBeNull()
    expect(screen.queryByRole('link', { name: 'History' })).toBeNull()
    await user.type(
      screen.getByLabelText('Search title, author, identifier, library, or format'),
      'nothing matches',
    )

    // The card is gone from the narrowed result, but the open work stays open.
    await screen.findByText('No works match this search.')
    expect(screen.getByRole('heading', { level: 2, name: 'Unfiled observation' })).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Back to works' }))
    expect(screen.queryByRole('heading', { level: 2, name: 'Unfiled observation' })).toBeNull()
  })

  it('shows a formatted description in the work summary', async () => {
    const firstWork = library.works[0]
    if (!firstWork) throw new Error('library fixture requires one work')
    const work = { ...firstWork }
    delete work.reviewCaseId
    const formatted = {
      ...work,
      id: 'formatted',
      workId: 'work-formatted',
      title: 'Formatted work',
      attentionCount: 0,
      summary: {
        state: 'no_decision_recorded' as const,
        reason: 'Nothing to decide for this work.',
        fields: [
          { destination: 'title' as const, state: 'value' as const, value: 'A <b>title</b>' },
          {
            destination: 'description' as const,
            state: 'value' as const,
            value: '<p>A <i>summary</i></p><p>Two</p>',
          },
        ],
      },
    }
    const getLibrary = vi.fn(async () => ({
      lens: 'all' as const,
      listing: library.listing,
      page: 1,
      counts: { attention: 0, all: 1, clear: 1, notMatched: 0, failed: 0, flagged: 0, new: 0 },
      works: [formatted],
    }))
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary })
    fireEvent.click(await screen.findByRole('button', { name: /^Formatted work\./u }))
    const values = await waitFor(() => {
      const list = document.querySelector('.library-work-values')
      if (!list) throw new Error('the work summary is not shown')
      return list
    })
    const [title, description] = [...values.querySelectorAll('dd')]
    expect(description?.querySelector('.description-formatted')?.innerHTML).toBe(
      '<p>A <em>summary</em></p><p>Two</p>',
    )
    // Every other field stays text.
    expect(title?.textContent).toBe('A <b>title</b>')
    expect(title?.querySelector(':not(bdi)')).toBeNull()
  })

  it('keeps the latest case-less selection when an older navigation settles last', async () => {
    const user = userEvent.setup()
    const firstWork = library.works[0]
    if (!firstWork) throw new Error('library fixture requires one work')
    const caseLess = (id: string, title: string) => {
      const work = { ...firstWork }
      delete work.reviewCaseId
      return {
        ...work,
        id,
        workId: `work-${id}`,
        title,
        attentionCount: 0,
        summary: {
          state: 'no_decision_recorded' as const,
          reason: 'Nothing to decide for this work.',
          fields: [{ destination: 'title' as const, state: 'value' as const, value: title }],
        },
      }
    }
    const first = caseLess('first-observation', 'First observation')
    const second = caseLess('second-observation', 'Second observation')
    const getLibrary = vi.fn(async (search: { q?: string }) => ({
      lens: 'all' as const,
      listing: library.listing,
      page: 1,
      counts: { attention: 0, all: 2, clear: 2, notMatched: 0, failed: 0, flagged: 0, new: 0 },
      works: search.q ? [] : [first, second],
    }))
    const { router } = renderRoute('/library?lens=all', { ...createHttp(), getLibrary })
    const firstRow = await screen.findByRole('button', { name: /^First observation\./u })
    const secondRow = screen.getByRole('button', { name: /^Second observation\./u })
    const navigate = router.navigate.bind(router)
    let releaseFirstNavigation: () => void = () => undefined
    const firstNavigationHeld = new Promise<void>((resolve) => {
      releaseFirstNavigation = resolve
    })
    let selectionNavigations = 0
    vi.spyOn(router, 'navigate').mockImplementation(async (options) => {
      selectionNavigations += 1
      const invocation = selectionNavigations
      const result = await navigate(options)
      if (invocation === 1) await firstNavigationHeld
      return result
    })

    fireEvent.click(firstRow)
    fireEvent.click(secondRow)
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({
        lens: 'all',
        work: 'work-second-observation',
      }),
    )
    await act(async () => {
      releaseFirstNavigation()
      await firstNavigationHeld
    })
    await user.type(
      screen.getByLabelText('Search title, author, identifier, library, or format'),
      'hide both',
    )
    await screen.findByText('No works match this search.')
    expect(
      await screen.findByRole('heading', { level: 2, name: 'Second observation' }),
    ).toBeVisible()
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({
        lens: 'all',
        q: 'hide both',
        work: 'work-second-observation',
      }),
    )
  })

  describe('work marks (#1290)', () => {
    const [first] = library.works
    if (!first) throw new Error('library fixture requires a work')
    const preview = 'c'.repeat(64)
    const cover = {
      previewSha256: preview,
      width: 302,
      height: 452,
      url: `/api/v1/library/cover?connection=local&library=Books&item=internal-item-1&preview=${preview}`,
    }
    const spine = (index: number, title: string) => ({
      ...first,
      id: `case-${String(index)}`,
      reviewCaseId: `case-${String(index)}`,
      workId: `library_work_${String(index)}`,
      detailUrl: `/review/case-${String(index)}`,
      title,
    })
    const works: LibraryView = {
      ...library,
      counts: { ...library.counts, all: 3 },
      works: [
        { ...first, cover },
        spine(2, 'Persuasion (Penguin Classics)'),
        spine(3, 'Anansi & the Spider Web'),
      ],
    }
    const mark = (title: string) => {
      const row = screen
        .getAllByText(title, { selector: '.library-work-title *' })[0]
        ?.closest('.library-work-row')
      const found = row?.querySelector('.library-book-mark')
      if (!(found instanceof HTMLElement)) throw new Error(`no mark for ${title}`)
      return found
    }

    it('shows a retained cover in the row and header, and the spine mark otherwise', async () => {
      renderRoute('/library?lens=all&preview=case-1', {
        ...createHttp(),
        getLibrary: vi.fn(async () => works),
      })
      await screen.findByText('Persuasion (Penguin Classics)')
      const row = mark('A Book')
      expect(row).toHaveClass('has-cover')
      expect(row).toHaveAttribute('aria-hidden', 'true')
      const image = row.querySelector('img')
      expect(image).toHaveAttribute('src', cover.url)
      expect(image).toHaveAttribute('alt', '')
      expect(image).toHaveAttribute('loading', 'lazy')
      expect(image).toHaveAttribute('decoding', 'async')
      expect(row).not.toHaveTextContent(/./u)
      expect(mark('Persuasion (Penguin Classics)')).not.toHaveClass('has-cover')
      expect(mark('Persuasion (Penguin Classics)').querySelector('img')).toBeNull()

      // The open case's header shows the same cover its row does.
      const header = await screen.findByRole('heading', { level: 2, name: 'A Book' })
      const headerMark = header
        .closest('.selected-work-header')
        ?.querySelector('.library-book-mark')
      expect(headerMark).toHaveClass('has-cover')
      expect(headerMark?.querySelector('img')).toHaveAttribute('src', cover.url)

      // A cover that cannot be loaded leaves the spine, never a broken image.
      if (image) fireEvent.error(image)
      expect(mark('A Book')).not.toHaveClass('has-cover')
      expect(mark('A Book')).toHaveTextContent('AB')
    })

    it('builds initials from letters only', async () => {
      renderRoute('/library?lens=all', { ...createHttp(), getLibrary: vi.fn(async () => works) })
      await screen.findByText('Persuasion (Penguin Classics)')
      expect(mark('Persuasion (Penguin Classics)')).toHaveTextContent(/^PP$/u)
      expect(mark('Anansi & the Spider Web')).toHaveTextContent(/^AT$/u)
    })
  })

  it('normalises an unresolvable work selection out of the URL', async () => {
    const http: ReviewHttp = { ...createHttp(), getLibrary: vi.fn(async () => library) }
    const { router } = renderRoute('/library?lens=all&work=work-that-is-not-on-this-page', http)

    // The URL asserted a selection nothing can render, so it stops asserting it
    // rather than leaving the view and the address bar disagreeing.
    await waitFor(() => expect(router.state.location.search).toEqual({ lens: 'all' }))
    expect(screen.getByRole('heading', { name: 'Choose a work' })).toBeVisible()
  })

  it.each([
    ['its new answer lists', false],
    ['only a retry of its failed read lists', true],
  ])('opens a linked work an earlier answer to its search lacks and %s', async (_name, fails) => {
    const [listed] = library.works
    if (!listed) throw new Error('library fixture requires one work')
    const added = { ...listed, id: 'added', workId: 'library_work_added', title: 'Added Book' }
    delete added.reviewCaseId
    const held = () => {
      let resolve!: (view: LibraryView) => void
      let reject!: (error: Error) => void
      const promise = new Promise<LibraryView>((accept, refuse) => {
        resolve = accept
        reject = refuse
      })
      return { promise, resolve, reject }
    }
    let answer = held()
    const getLibrary = vi.fn(async () => library)
    const http: ReviewHttp = { ...createHttp(), getLibrary }
    const { router, queryClient } = renderRoute('/library?lens=all&q=Added+Book', http)
    await screen.findByRole('button', { name: /^A Book\./u })
    await router.navigate({ to: '/policy', search: { section: 'identity' } })
    await queryClient.invalidateQueries({ queryKey: ['library'] })
    getLibrary.mockImplementation(() => answer.promise)

    // The search was answered before the work was listed, and is being read again.
    const search = { lens: 'all', q: 'Added Book', work: 'library_work_added' } as const
    await router.navigate({ to: '/library', search })
    await screen.findByRole('button', { name: /^A Book\./u })
    expect(router.state.location.search).toEqual(search)

    if (fails) {
      const failed = answer
      answer = held()
      failed.reject(new Error('offline'))
      // The page has shown the failure, with no read under way, before the retry.
      await waitFor(() =>
        expect(queryClient.getQueryState(['library', 'all', 'Added Book', null])).toMatchObject({
          status: 'error',
          fetchStatus: 'idle',
        }),
      )
      await act(() => new Promise<void>((done) => setTimeout(done, 20)))
      expect(router.state.location.search).toEqual(search)
      await act(async () => void queryClient.refetchQueries({ queryKey: ['library', 'all'] }))
    }
    await act(async () => answer.resolve({ ...library, works: [added] }))
    expect(await screen.findByRole('heading', { name: 'Added Book' })).toBeVisible()
    expect(router.state.location.search).toEqual(search)
  })

  it.each([
    ['candidates', 'Matches found'],
    ['no_match', 'No match'],
    ['rate_limited', 'Limiting requests'],
    ['unavailable', 'Unavailable'],
    ['candidate_limit_exceeded', 'Too many matches'],
    ['authentication', 'API key refused'],
    ['malformed', 'Unreadable answer'],
    ['insufficient_input', 'Too little to search with'],
    // A status outside the closed set is refused at the transport (#1286).
  ] as const)('names the %s source status for an owner as %s', (status, label) => {
    expect(sourceStatusLabels[status]).toBe(label)
  })

  it('keeps the whole work card as the single selection target', async () => {
    const user = userEvent.setup()
    const { router } = renderRoute('/library?lens=all')

    const card = await screen.findByRole('button', { name: /^A Book\./u })
    expect(card).toHaveClass('library-work-row')
    // No nested title-only target competes with the card.
    expect(within(card).queryByRole('button')).toBeNull()
    expect(within(card).queryByRole('link')).toBeNull()
    expect(card).toHaveTextContent('A Book')
    expect(card).toHaveTextContent('Author details unavailable')
    expect(card).toHaveTextContent('1 field needs you')

    await user.click(card)
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', preview: 'case-1' }),
    )
    expect(screen.getByRole('button', { name: /^A Book\./u })).toHaveAttribute(
      'aria-current',
      'true',
    )
  })

  it('offers both pagination directions with readable page context', async () => {
    const user = userEvent.setup()
    const paged = { ...library, page: 2, nextCursor: 'page-3', previousCursor: 'page-1' }
    const http: ReviewHttp = { ...createHttp(), getLibrary: vi.fn(async () => paged) }
    const { router } = renderRoute('/library?lens=all&q=book&cursor=page-2', http)

    expect(await screen.findByText('Page 2')).toBeVisible()
    await user.click(screen.getByRole('button', { name: '← Previous' }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', q: 'book', cursor: 'page-1' }),
    )
    await user.click(screen.getByRole('button', { name: 'Next →' }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', q: 'book', cursor: 'page-3' }),
    )
  })

  it.each([
    ['first', { page: 1, nextCursor: 'page-2' }, false, true],
    ['middle', { page: 2, nextCursor: 'page-3', previousCursor: 'page-1' }, true, true],
    ['last', { page: 3, previousCursor: 'page-2' }, true, false],
  ] as const)(
    'offers only the moves the %s page has (#1520)',
    async (_name, cursors, previous, next) => {
      const http: ReviewHttp = {
        ...createHttp(),
        getLibrary: vi.fn(async () => ({ ...library, ...cursors })),
      }
      renderRoute('/library?lens=all', http)
      expect(await screen.findByText(`Page ${String(cursors.page)}`)).toBeVisible()
      expect(screen.queryAllByRole('button', { name: '← Previous' })).toHaveLength(previous ? 1 : 0)
      expect(screen.queryAllByRole('button', { name: 'Next →' })).toHaveLength(next ? 1 : 0)
      expect(screen.queryByText(/Last page|bounded current result/u)).toBeNull()
    },
  )

  it('shows no pager when the works fit on one page (#1520)', async () => {
    renderRoute('/library?lens=all')
    await screen.findByRole('button', { name: /^A Book\./u })
    expect(document.querySelector('.library-pager')).toBeNull()
    expect(screen.queryByText(/^Page /u)).toBeNull()
  })

  it('clears the search from inside the field, only while it has text (#1520)', async () => {
    const user = userEvent.setup()
    const { router } = renderRoute('/library?lens=all')
    const box = await screen.findByRole('searchbox')
    expect(box).toHaveAttribute('maxLength', '128')
    expect(screen.queryByRole('button', { name: 'Clear search text' })).toBeNull()
    await user.type(box, 'book')
    await waitFor(() => expect(router.state.location.search.q).toBe('book'))
    const clear = screen.getByRole('button', { name: 'Clear search text' })
    expect(box.parentElement).toContainElement(clear)
    await user.click(clear)
    expect(box).toHaveFocus()
    expect(box).toHaveValue('')
    await waitFor(() => expect(router.state.location.search.q).toBeUndefined())
    expect(screen.queryByRole('button', { name: 'Clear search text' })).toBeNull()
  })

  it('names one current page, with the current lens current within it (#1530)', async () => {
    renderRoute('/library?lens=needs_attention')
    const lenses = await screen.findByRole('navigation', { name: 'Library lenses' })
    await waitFor(() =>
      expect(within(lenses).getByRole('link', { name: 'Needs you' })).toHaveAttribute(
        'aria-current',
        'true',
      ),
    )
    for (const link of within(lenses).getAllByRole('link'))
      if (link.textContent !== 'Needs you') expect(link).not.toHaveAttribute('aria-current')
    expect(document.querySelectorAll('[aria-current="page"]')).toHaveLength(1)
    expect(
      within(screen.getByRole('navigation', { name: 'Primary workspace' })).getByRole('link', {
        name: 'Library',
      }),
    ).toHaveAttribute('aria-current', 'page')
  })

  describe('retention and intent prefetch', () => {
    const work = library.works[0]
    if (!work) throw new Error('library fixture requires one work')
    const page = (title: string, cursors: Partial<LibraryView> = {}): LibraryView => ({
      ...library,
      ...cursors,
      works: [{ ...work, id: title, title }],
    })
    interface Deferred {
      resolve: (value: LibraryView) => void
      reject: (error: Error) => void
    }
    const deferredLibrary = (first: LibraryView) => {
      const reads = new Map<string, Deferred>()
      const getLibrary = vi.fn<ReviewHttp['getLibrary']>(async (search) => {
        const key = search.q ? `q:${search.q}` : (search.cursor ?? '')
        if (!key) return first
        return new Promise<LibraryView>((resolve, reject) => reads.set(key, { resolve, reject }))
      })
      return { reads, getLibrary }
    }

    it('keeps the previous page busy in place until the newer page settles', async () => {
      const user = userEvent.setup()
      const { reads, getLibrary } = deferredLibrary(page('First page', { nextCursor: 'page-2' }))
      const http = { ...createHttp(), getLibrary }
      const { router } = renderRoute('/library?lens=all', http)
      const next = await screen.findByRole('button', { name: 'Next →' })
      next.focus()
      await user.keyboard('{Enter}')
      await waitFor(() => expect(router.state.location.search.cursor).toBe('page-2'))
      const list = document.querySelector<HTMLElement>('.library-work-list')
      expect(list).toHaveAttribute('aria-busy', 'true')
      expect(screen.getByRole('button', { name: /^First page\./u })).toBeVisible()
      expect(screen.queryByText('Loading works…')).toBeNull()
      expect(screen.getByText('1 work', { selector: '[role=status]' })).toHaveAttribute(
        'aria-busy',
        'true',
      )
      const announced = document.querySelector('.navigation-status')
      expect(announced).toHaveTextContent('Loading Library')
      expect(next).toHaveAttribute('aria-disabled', 'true')
      // The retained page's cursor belongs to the key the URL just left.
      await user.click(next)
      expect(router.state.location.search.cursor).toBe('page-2')
      // So may its rows, which the settled page may not contain.
      const retainedRow = screen.getByRole('button', { name: /^First page\./u })
      expect(retainedRow).toHaveAttribute('aria-disabled', 'true')
      await user.click(retainedRow)
      expect(router.state.location.search).toEqual({ lens: 'all', cursor: 'page-2' })
      fireEvent.pointerEnter(retainedRow)
      retainedRow.focus()
      await new Promise((resolve) => setTimeout(resolve, 100))
      expect(http.getCaseDetail).not.toHaveBeenCalled()
      await act(async () =>
        reads
          .get('page-2')
          ?.resolve(
            page('Second page', { page: 2, previousCursor: 'page-1', nextCursor: 'page-3' }),
          ),
      )
      expect(await screen.findByRole('button', { name: /^Second page\./u })).toBeVisible()
      expect(screen.queryByRole('button', { name: /^First page\./u })).toBeNull()
      expect(list).not.toHaveAttribute('aria-busy')
      expect(next).not.toHaveAttribute('aria-disabled')
      expect(announced).toHaveTextContent('Library loaded')
    })

    it('keeps the retained rows grouped as their own lens until the newer lens settles', async () => {
      let settle: (view: LibraryView) => void = () => undefined
      const getLibrary = vi.fn<ReviewHttp['getLibrary']>(async (search) =>
        search.lens === 'all'
          ? page('Grouped work')
          : new Promise<LibraryView>((resolve) => (settle = resolve)),
      )
      const { router } = renderRoute('/library?lens=all', { ...createHttp(), getLibrary })
      await screen.findByRole('button', { name: /^Grouped work\./u })
      const groups = () =>
        [...document.querySelectorAll('.library-provider-group h3')].map((h) => h.textContent)
      const shown = groups()
      expect(shown).toEqual(['Every lookup finished'])
      await act(async () =>
        router.navigate({ to: '/library', search: { lens: 'no_attention_needed' } }),
      )
      expect(document.querySelector('.library-work-list')).toHaveAttribute('aria-busy', 'true')
      expect(groups()).toEqual(shown)
      await act(async () => settle({ ...page('Clear work'), lens: 'no_attention_needed' }))
      await screen.findByRole('button', { name: /^Clear work\./u })
      expect(groups()).toEqual([])
    })

    it('lets no late Library navigation pull the owner back once another route is loading', async () => {
      const { getLibrary } = deferredLibrary(page('First page', { nextCursor: 'page-2' }))
      const { router } = renderRoute('/library?lens=all', { ...createHttp(), getLibrary })
      const next = await screen.findByRole('button', { name: 'Next →' })
      await act(async () => {
        const leaving = router.navigate({ to: '/settings', search: { group: 'connection' } })
        // Library is still painted while the Settings route loads.
        fireEvent.click(next)
        await leaving
      })
      expect(router.state.location.pathname).toBe('/settings')
      expect(router.state.location.search).toEqual({ group: 'connection' })
    })

    it('never lets an older page response replace a newer page or the typed draft', async () => {
      const user = userEvent.setup()
      const { reads, getLibrary } = deferredLibrary(page('First page', { nextCursor: 'page-2' }))
      const { router } = renderRoute('/library?lens=all', { ...createHttp(), getLibrary })
      await screen.findByRole('button', { name: /^First page\./u })
      await act(async () =>
        router.navigate({ to: '/library', search: { lens: 'all', cursor: 'page-2' } }),
      )
      await act(async () =>
        router.navigate({ to: '/library', search: { lens: 'all', cursor: 'page-3' } }),
      )
      await act(async () => reads.get('page-3')?.resolve(page('Third page', { page: 3 })))
      expect(await screen.findByRole('button', { name: /^Third page\./u })).toBeVisible()
      await act(async () => reads.get('page-2')?.resolve(page('Second page', { page: 2 })))
      expect(screen.queryByRole('button', { name: /^Second page\./u })).toBeNull()
      expect(screen.getByRole('button', { name: /^Third page\./u })).toBeVisible()

      await act(async () =>
        router.navigate({ to: '/library', search: { lens: 'all', cursor: 'page-4' } }),
      )
      const box = screen.getByRole('searchbox')
      await user.click(box)
      await user.type(box, 'draft')
      await act(async () => reads.get('page-4')?.resolve(page('Older page', { page: 4 })))
      expect(box).toHaveValue('draft')
      expect(box).toHaveFocus()
      expect(box).toHaveProperty('selectionStart', 5)
      await waitFor(() => expect(router.state.location.search.q).toBe('draft'))
      expect(screen.getByRole('button', { name: /^Older page\./u })).toBeVisible()
      expect(document.querySelector('.library-work-list')).toHaveAttribute('aria-busy', 'true')
      await act(async () => reads.get('q:draft')?.resolve(page('Draft result')))
      expect(await screen.findByRole('button', { name: /^Draft result\./u })).toBeVisible()
      expect(screen.queryByRole('button', { name: /^Older page\./u })).toBeNull()
      expect(box).toHaveValue('draft')
      expect(box).toHaveFocus()
    })

    it('keeps the loaded Attention queue busy in place while a newer search reads', async () => {
      const user = userEvent.setup()
      const item = {
        id: 'case-1',
        destination: 'title' as const,
        title: 'Retained queue work',
        authors: [],
        library: 'Books',
        mediaKind: 'epub' as const,
        notices: [],
        provenance: [],
        workAttentionCount: 1,
      }
      type Page = Awaited<ReturnType<ReviewHttp['getAttention']>>
      let settle: ((value: Page) => void) | undefined
      const http = createHttp()
      http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ q }) =>
        q
          ? new Promise<Page>((resolve) => {
              settle = resolve
            })
          : { total: 1, items: [item], nextCursor: 'later-page' },
      )
      const { router } = renderRoute('/library?lens=all&attention=open', http)
      const row = await screen.findByRole('button', { name: /, Retained queue work$/u })
      await act(async () =>
        router.navigate({ to: '/library', search: { lens: 'all', attention: 'open', q: 'later' } }),
      )
      const rail = screen.getByLabelText('Attention queue')
      await waitFor(() => expect(rail).toHaveAttribute('aria-busy', 'true'))
      // The works read has settled, but the route is not loaded while its rail is retained.
      expect(screen.getByText('Found 1 of 1 work')).not.toHaveAttribute('aria-busy')
      const announced = document.querySelector('.navigation-status')
      expect(announced).toHaveTextContent('Loading Library')
      expect(row).toBeVisible()
      expect(row).toHaveAttribute('aria-disabled', 'true')
      expect(screen.queryByRole('button', { name: 'Load more attention' })).toBeNull()
      await user.click(row)
      expect(router.state.location.search.preview).toBeUndefined()
      await act(async () =>
        settle?.({ total: 1, items: [{ ...item, id: 'case-2', title: 'Later queue work' }] }),
      )
      expect(await screen.findByRole('button', { name: /, Later queue work$/u })).toBeVisible()
      expect(screen.queryByRole('button', { name: /, Retained queue work$/u })).toBeNull()
      expect(rail).not.toHaveAttribute('aria-busy')
      expect(announced).toHaveTextContent('Library loaded')
    })

    it('prefetches the adjacent page, other lenses and a work on intent as background reads', async () => {
      const user = userEvent.setup()
      const second = { ...work, id: 'case-2', reviewCaseId: 'case-2', title: 'Second work' }
      const http = createHttp()
      http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(async (search) =>
        search.cursor
          ? page('Prefetched page', { page: 2, previousCursor: 'page-1' })
          : { ...library, nextCursor: 'page-2', works: [work, second] },
      )
      const { router } = renderRoute('/library?lens=all', http)
      const next = await screen.findByRole('button', { name: 'Next →' })
      const href = router.state.location.href
      const reads = (match: Partial<LibrarySearch>) =>
        vi
          .mocked(http.getLibrary)
          .mock.calls.filter(([search]) =>
            Object.entries(match).every(
              ([key, value]) => search[key as keyof LibrarySearch] === value,
            ),
          )

      await user.hover(next)
      await waitFor(() => expect(reads({ cursor: 'page-2' })).toHaveLength(1))
      expect(reads({ cursor: 'page-2' })[0]?.[2]).toBe('background')
      await user.unhover(next)
      await user.hover(next)
      await new Promise((resolve) => setTimeout(resolve, 100))
      expect(reads({ cursor: 'page-2' })).toHaveLength(1)

      act(() => screen.getByRole('link', { name: 'Needs you' }).focus())
      await waitFor(() => expect(reads({ lens: 'needs_attention' })).toHaveLength(1))
      expect(reads({ lens: 'needs_attention' })[0]?.[2]).toBe('background')

      await user.hover(screen.getByRole('button', { name: /^Second work\./u }))
      await waitFor(() =>
        expect(http.getCaseDetail).toHaveBeenCalledWith(
          'case-2',
          expect.any(AbortSignal),
          'background',
        ),
      )
      expect(router.state.location.href).toBe(href)

      await user.click(next)
      expect(await screen.findByRole('button', { name: /^Prefetched page\./u })).toBeVisible()
      expect(reads({ cursor: 'page-2' })).toHaveLength(1)
    })
  })

  it('filters progressively while typing, resets on clear, and keeps the lens and selection', async () => {
    const user = userEvent.setup()
    const { router } = renderRoute('/library?lens=needs_attention&preview=case-1&cursor=page-2')

    // Wait for the route to finish arriving before taking the keyboard. The
    // arrival re-renders the panel, and a box grabbed before that is a
    // detached node every keystroke goes into and nothing comes out of --
    // which passes whenever the machine is quick and fails whenever the rest
    // of the suite is competing for it.
    await waitFor(() => expect(document.querySelector('[data-route-focus]')).toHaveFocus())
    const box = screen.getByLabelText('Search title, author, identifier, library, or format')
    await user.type(box, 'clock')
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'needs_attention',
        preview: 'case-1',
        q: 'clock',
      }),
    )
    await user.click(screen.getByRole('button', { name: 'Clear search text' }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'needs_attention', preview: 'case-1' }),
    )
    expect(box).toHaveValue('')
  })

  it.each([
    [1, '1 field needs you'],
    [2, '2 fields need you'],
  ] as const)(
    'agrees the work-card attention noun and verb for %i field(s)',
    async (attentionCount, copy) => {
      const firstWork = library.works[0]
      if (!firstWork) throw new Error('library fixture requires one work')
      const http: ReviewHttp = {
        ...createHttp(),
        getLibrary: vi.fn(async () => ({ ...library, works: [{ ...firstWork, attentionCount }] })),
      }
      renderRoute('/library?lens=all', http)

      expect(await screen.findByText(copy)).toBeVisible()
    },
  )

  it.each([
    [0, null],
    [1, '1 field pinned'],
    [3, '3 fields pinned'],
  ] as const)('counts %i pinned field(s) on the work’s row (#1346)', async (pinnedCount, copy) => {
    const firstWork = library.works[0]
    if (!firstWork) throw new Error('library fixture requires one work')
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => ({ ...library, works: [{ ...firstWork, pinnedCount }] })),
    }
    renderRoute('/library?lens=all', http)
    const row = await screen.findByRole('button', { name: /^A Book\./u })
    const status = row.querySelector('.library-work-status')
    if (copy === null) {
      // The library and format line is in the name, where the row shows it.
      expect(row).toHaveAccessibleName(
        'A Book. Author details unavailable. Books · Ebook (EPUB). 1 field needs you',
      )
      expect(row.querySelector('.library-work-origin')).toHaveTextContent('Books · Ebook (EPUB)')
      expect(row).not.toHaveTextContent('pinned')
      expect(status?.querySelectorAll('.status-pill')).toHaveLength(1)
      return
    }
    // A neutral pill after the status, and the same words in the row's name.
    const pills = [...(status?.querySelectorAll('.status-pill') ?? [])]
    expect(pills.map((pill) => pill.textContent)).toEqual(['1 field needs you', copy])
    expect(pills[1]).toHaveClass('is-neutral')
    expect(row).toHaveAccessibleName(
      `A Book. Author details unavailable. Books · Ebook (EPUB). 1 field needs you. ${copy}`,
    )
  })

  it('says Pinned on the tab of a field whose pin is in force (#1346)', async () => {
    const title = detail.fields[0]
    if (!title) throw new Error('detail fixture requires a title field')
    const settled = { ...title, needsAttention: false, navigationRole: 'resolved' as const }
    const pinOf = (state: 'in_force' | 'waiting' | 'changed') => ({
      state,
      value: {
        destination: 'title' as const,
        state: 'value' as const,
        value: 'Old title',
        formatted: null,
      },
    })
    const control = { pin: 'available' as const, unpin: true }
    const decided = {
      actor: 'owner',
      application: 'apply' as const,
      application_reason: null,
      decision_id: 'decision-1',
      destination: 'authors' as const,
      occurred_at: 1,
      outcome: 'accept' as const,
      proposal_id: title.proposalId,
      review_case_id: 'case-1',
      selected_value: { kind: 'text' as const, value: 'New title' },
      target_fingerprint: title.targetFingerprint,
    }
    const fields = [
      // A pin in force reads Pinned, over the answer or hold beneath it.
      { ...settled, pin: pinOf('in_force'), pinControl: control, manualHold: true },
      // A waiting pin stays Decided until the library shows its value.
      {
        ...settled,
        destination: 'authors' as const,
        humanDecision: decided,
        pin: pinOf('waiting'),
        pinControl: control,
      },
      // A changed pin asks again, with or without a value to choose.
      {
        ...title,
        destination: 'series' as const,
        decisionActions: [],
        pin: pinOf('changed'),
        pinControl: control,
      },
    ]
    renderRoute('/library?lens=all&preview=case-1', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({ ...detail, fields })),
    })
    const rail = await screen.findByRole('navigation', { name: 'Review fields' })
    expect(
      within(rail)
        .getAllByRole('button')
        .map((tab) => [tab.querySelector('strong')?.textContent, tab.querySelector('span')]),
    ).toEqual([
      [
        'Title',
        expect.objectContaining({ textContent: 'Pinned', className: 'field-status is-pinned' }),
      ],
      ['Authors', expect.objectContaining({ textContent: 'Decided' })],
      ['Series', expect.objectContaining({ textContent: 'Needs you' })],
    ])
    expect(within(rail).getByRole('button', { name: /Title/u })).toHaveAccessibleName(
      'Title Pinned',
    )
  })

  it('shows bounded provider absence once at the selected-work comparison boundary', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        comparisonNotices: [
          'Provider limitation: Open Library — Provider returned no matching metadata.',
        ],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    const condition = await screen.findByRole('complementary', {
      name: 'Source notice',
    })
    expect(condition).toHaveTextContent('Open Library')
    expect(condition).toHaveTextContent('Provider returned no matching metadata.')
    expect(within(condition).getAllByText(/Provider limitation/u)).toHaveLength(1)
  })

  it('keeps Variant M field, automatic, evidence, and apply context in the responsive Library workspace', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const automaticField = {
      ...titleField,
      destination: 'series' as const,
      currentValue: 'Atlas Cycle (2.5)',
      currentRaw: { name: 'Atlas Cycle', sequence: '2.5' },
      proposedValues: [],
      proposalId: 'proposal-series',
      targetFingerprint: 'fingerprint-series',
      classificationReason:
        'Automatic handling recorded this field; you may inspect or override it.',
      needsAttention: false,
      automaticDecision: {
        candidate_id: null,
        decision_id: 'automatic-series',
        destination: 'series' as const,
        occurred_at: 1,
        outcome: 'keep_current' as const,
        proposal_id: 'proposal-series',
        review_case_id: 'case-1',
        selected_value: null,
        target_fingerprint: 'fingerprint-series',
      },
      notices: ['Series already agrees with the deterministic policy.'],
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          {
            ...titleField,
            effectCapability: 'allowed',
            notices: ['competing_evidence'],
            choiceContexts: [
              {
                alternativeId: null,
                selection: 'current',
                rationale: '',
                recommendation: 'no_recommendation',
                recommendationReason: '',
                limitations: [],
                evidence: [
                  {
                    source: 'Audiobookshelf record',
                    language: null,
                    observation: 'Title: Old title',
                    role: 'local_presence',
                  },
                ],
              },
              {
                alternativeId: 'alternative-title-1',
                selection: 'proposed',
                rationale: 'This retained alternative is eligible for owner selection.',
                recommendation: 'no_recommendation',
                recommendationReason: '',
                limitations: [],
                evidence: [
                  {
                    source: 'Open Library',
                    language: null,
                    observation: 'Title: New title',
                    role: 'external_corroboration',
                  },
                ],
              },
              {
                alternativeId: 'alternative-title-preserves-target',
                selection: 'proposed',
                rationale: 'This retained alternative preserves the local value.',
                recommendation: 'no_recommendation',
                recommendationReason: '',
                limitations: [],
                evidence: [
                  {
                    source: 'Preserved catalogue record',
                    language: null,
                    observation: 'Title: Old title',
                    role: 'external_corroboration',
                  },
                ],
              },
            ] as const,
          },
          automaticField,
        ],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    expect(
      await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
    ).toBeVisible()
    // A field that is merely eligible has no external-library card (#1519).
    expect(screen.queryByLabelText('Writing to your library')).toBeNull()
    expect(screen.queryByText('Eligible for a library update')).toBeNull()
    const evidenceButtons = screen.getAllByRole('button', { name: /Evidence for/u })
    const currentEvidence = evidenceButtons[0]
    const proposedEvidence = evidenceButtons[1]
    if (!currentEvidence || !proposedEvidence)
      throw new Error('choice evidence controls are missing')
    expect(currentEvidence).toHaveAccessibleName('Evidence for Current value: Old title')
    expect(proposedEvidence).toHaveAccessibleName('Evidence for proposed value: New title')
    await user.click(currentEvidence)
    // The open control reads "Hide evidence" and is named for it (WCAG 2.5.3).
    expect(
      screen.getByRole('button', { name: 'Hide evidence for Current value: Old title' }),
    ).toHaveAttribute('aria-expanded', 'true')
    expect(
      screen.getByRole('button', { name: 'Hide evidence for Current value: Old title' }),
    ).toHaveTextContent('Hide evidence')
    expect(await screen.findByText('Audiobookshelf record')).toBeVisible()
    // The panel carries the name of the control that opened it (#1894).
    expect(
      screen.getByRole('region', { name: 'Evidence for Current value: Old title' }),
    ).toHaveTextContent('Audiobookshelf record')
    expect(screen.getByText(wholeText('Title: Old title'))).toBeVisible()
    expect(screen.getByText('Already in the library')).toBeVisible()
    expect(screen.queryByText('No recommendation retained')).toBeNull()
    expect(screen.queryByText('Source ledger')).not.toBeInTheDocument()
    await user.click(proposedEvidence)
    expect(await screen.findByText('Open Library')).toBeVisible()
    expect(screen.getByText(wholeText('Title: New title'))).toBeVisible()
    expect(screen.getByText('Confirms this value')).toBeVisible()
    expect(screen.queryByText('Preserved catalogue record')).not.toBeInTheDocument()
    expect(
      screen.getAllByText(/^The sources disagree\. Choose the value yourself\.?$/u).length,
    ).toBeGreaterThan(0)
    expect(screen.queryByText('Different source tag lists.')).toBeNull()
    const fieldRail = screen.getByRole('navigation', { name: 'Review fields' })
    expect(within(fieldRail).getByRole('button', { name: /Series.*Automatic/u })).toBeVisible()
  })

  it.each(
    [
      { sources: ['Hardcover'], current: null, human: false, explained: true },
      { sources: ['Hardcover', 'Open Library'], current: [], human: false, explained: true },
      { sources: [], current: null, human: false, explained: false },
      { sources: ['Hardcover'], current: ['Owner series'], human: false, explained: false },
      { sources: ['Hardcover'], current: null, human: true, explained: false },
    ].flatMap((scenario) =>
      [false, true].flatMap((editable) =>
        ['2', null].map((sequence) => ({ ...scenario, editable, sequence })),
      ),
    ),
  )(
    'explains only the recorded automatic empty-series fill: %j',
    async ({ sources, current, human, explained, editable, sequence }) => {
      const titleField = detail.fields[0]
      if (!titleField) throw new Error('workspace fixture requires a title field')
      const candidate = { kind: 'series' as const, value: [{ name: 'New series', sequence }] }
      const series = {
        ...titleField,
        automaticDecision: {
          candidate_id: 'alternative-series-1',
          decision_id: 'automatic-series',
          destination: 'series' as const,
          occurred_at: 1,
          outcome: 'candidate' as const,
          proposal_id: 'proposal-series',
          review_case_id: 'case-1',
          selected_value: candidate,
          target_fingerprint: 'fingerprint-series',
        },
        choiceContexts: [
          {
            alternativeId: null,
            selection: 'current' as const,
            rationale: 'Current series evidence.',
            recommendation: 'no_recommendation' as const,
            recommendationReason: 'Current series evidence.',
            limitations: [],
            evidence: [
              {
                source: 'Current source',
                language: null,
                observation: 'Old series',
                role: 'local_presence',
              },
            ],
          },
          {
            alternativeId: 'alternative-series-1',
            selection: 'proposed' as const,
            rationale: 'Selected automatic series evidence.',
            recommendation: 'recommended' as const,
            recommendationReason: 'Selected automatic series evidence.',
            limitations: [],
            evidence: [
              {
                source: 'Candidate source',
                language: null,
                observation: 'New series',
                role: 'external_corroboration',
              },
            ],
          },
        ] as const,
        automaticSelectionSources: sources,
        humanDecision: human
          ? {
              actor: 'owner',
              application: 'recorded_only' as const,
              application_reason: null,
              decision_id: 'human-series',
              destination: 'series' as const,
              occurred_at: 2,
              outcome: 'accept' as const,
              proposal_id: 'proposal-series',
              review_case_id: 'case-1',
              selected_value: candidate,
              target_fingerprint: 'fingerprint-series',
            }
          : null,
        currentValue: current?.length ? 'Owner series' : '',
        currentRaw: current,
        decisionActions: editable ? ['keep_current' as const, 'accept' as const] : [],
        editable,
        destination: 'series' as const,
        needsAttention: false,
        navigationRole: 'resolved' as const,
        proposedValues: [candidate],
        proposalId: 'proposal-series',
        targetFingerprint: 'fingerprint-series',
      }
      renderRoute('/library?lens=all&preview=case-1&field=series', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [series],
        })),
      })

      expect(await screen.findByRole('heading', { name: 'Series' })).toBeVisible()
      if (!editable) expect(screen.getByText('Chosen value')).toBeVisible()
      expect(screen.getAllByText(/New series/u).length).toBeGreaterThan(0)
      if (explained) {
        expect(
          screen.getByText(
            `Chosen from ${sources.join(' and ')} to fill the empty Series field. ${sequence === null ? 'No source gave a series number.' : 'Nothing else confirms the series number.'}`,
          ),
        ).toBeVisible()
      } else {
        expect(screen.queryByText(/to fill the empty Series field/u)).toBeNull()
      }
      if (!editable) expect(screen.queryByText('Current value')).toBeNull()
      await userEvent.setup().click(
        screen.getByRole('button', {
          name: editable ? /Evidence for proposed value: New series/u : 'Evidence',
        }),
      )
      expect(await screen.findByText('Candidate source')).toBeVisible()
      expect(screen.queryByText('Current source')).toBeNull()
      if (!editable) expect(screen.queryByRole('button', { name: /Choose /u })).toBeNull()
      if (!editable) expect(screen.queryByRole('radio')).toBeNull()
    },
  )

  it.each([
    ['m4b', true],
    ['m4a', true],
    ['mp3', true],
    ['epub', true],
    ['unknown', true],
    ['m4b', false],
  ] as const)(
    'uses neutral description alternatives only for a validated audiobook selection (%s, %s)',
    async (mediaKind, selected) => {
      const base = detail.fields[0]
      if (!base) throw new Error('workspace fixture requires a field')
      const candidate = { kind: 'text' as const, value: 'A safe regional synopsis.' }
      const field = {
        ...base,
        destination: 'description' as const,
        humanDecision: null,
        notices: ['competing_evidence'],
        currentRaw: null,
        currentValue: '',
        automaticDecision: selected
          ? {
              candidate_id: 'description-1',
              decision_id: 'automatic-description',
              destination: 'description' as const,
              occurred_at: 1,
              outcome: 'candidate' as const,
              proposal_id: base.proposalId,
              review_case_id: 'case-1',
              selected_value: candidate,
              target_fingerprint: base.targetFingerprint,
            }
          : null,
        proposedValues: [
          candidate,
          { kind: 'text' as const, value: 'Another regional description.' },
        ],
      }
      renderRoute('/library?lens=all&preview=case-1&field=description', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          target: { ...detail.target, mediaKind },
          fields: [field],
        })),
      })
      const neutral = selected && ['m4b', 'm4a', 'mp3'].includes(mediaKind)
      // The field's one condition is the line under the question (#1519).
      expect(
        await screen.findByText(
          neutral
            ? 'Different source descriptions.'
            : 'The sources disagree. Choose the value yourself.',
        ),
      ).toBeVisible()
      expect(
        screen.queryByText(
          neutral
            ? /^The sources disagree\. Choose the value yourself\.?$/u
            : /^Different source descriptions\.?$/u,
        ),
      ).toBeNull()
    },
  )

  it('does not infer a quality check when only one of two descriptions is applicable', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const candidate = {
      kind: 'text' as const,
      value: 'One short but otherwise valid description.',
    }
    const lowerAuthorityCandidate = {
      kind: 'text' as const,
      value:
        'A different complete description with enough bounded plain text to satisfy the automatic quality floor.',
    }
    const description = {
      ...titleField,
      automaticSelectionSources: ['Hardcover'],
      automaticDecision: {
        candidate_id: 'alternative-description-1',
        decision_id: 'automatic-description',
        destination: 'description' as const,
        occurred_at: 1,
        outcome: 'candidate' as const,
        proposal_id: 'proposal-description',
        review_case_id: 'case-1',
        selected_value: candidate,
        target_fingerprint: 'fingerprint-description',
      },
      choiceContexts: [
        {
          alternativeId: 'alternative-description-1',
          selection: 'proposed' as const,
          rationale: 'Selected automatic description evidence.',
          recommendation: 'recommended' as const,
          recommendationReason: 'Selected automatic description evidence.',
          limitations: [],
          evidence: [
            {
              source: 'Hardcover',
              language: null,
              observation: candidate.value,
              role: 'external_corroboration' as const,
            },
            {
              source: 'Google Books',
              language: null,
              observation: 'Retained but not decisive evidence.',
              role: 'external_corroboration' as const,
            },
          ],
        },
      ],
      currentValue: '',
      currentRaw: '',
      decisionActions: [],
      editable: false,
      destination: 'description' as const,
      needsAttention: false,
      navigationRole: 'resolved' as const,
      proposedValues: [candidate, lowerAuthorityCandidate],
      proposalId: 'proposal-description',
      targetFingerprint: 'fingerprint-description',
    }
    renderRoute('/library?lens=all&preview=case-1&field=description', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [description],
      })),
    })

    expect(
      await screen.findByText('Chosen automatically from Hardcover, which matched this book.'),
    ).toBeVisible()
    expect(screen.queryByText(/description quality checks/u)).toBeNull()
  })

  it('does not claim the multi-description quality floor for a single candidate', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const candidate = {
      kind: 'text' as const,
      value: 'One short but otherwise valid description.',
    }
    const description = {
      ...titleField,
      automaticDecision: {
        candidate_id: 'alternative-description-1',
        decision_id: 'automatic-description',
        destination: 'description' as const,
        occurred_at: 1,
        outcome: 'candidate' as const,
        proposal_id: 'proposal-description',
        review_case_id: 'case-1',
        selected_value: candidate,
        target_fingerprint: 'fingerprint-description',
      },
      automaticSelectionSources: ['Hardcover'],
      currentValue: '',
      currentRaw: '',
      decisionActions: [],
      editable: false,
      destination: 'description' as const,
      needsAttention: false,
      navigationRole: 'resolved' as const,
      proposedValues: [candidate],
      proposalId: 'proposal-description',
      targetFingerprint: 'fingerprint-description',
    }
    renderRoute('/library?lens=all&preview=case-1&field=description', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [description],
      })),
    })

    expect((await screen.findAllByText('Automatic')).at(-1)).toBeVisible()
    expect(screen.queryByText(/which matched this book/u)).toBeNull()
  })

  it('shows the provider-consensus title winner and matched pattern beside its selected value', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const candidate = titleField.proposedValues[0]
    if (!candidate) throw new Error('workspace fixture requires a proposed title')
    const title = {
      ...titleField,
      automaticDecision: {
        candidate_id: 'alternative-title-1',
        decision_id: 'automatic-title',
        destination: 'title' as const,
        occurred_at: 1,
        outcome: 'candidate' as const,
        proposal_id: titleField.proposalId,
        review_case_id: 'case-1',
        selected_value: candidate,
        target_fingerprint: titleField.targetFingerprint,
      },
      classification: 'automatic_recorded' as const,
      classificationCause: 'automatic_decided' as const,
      decisionActions: [],
      editable: false,
      needsAttention: false,
      navigationRole: 'resolved' as const,
      notices: ['provider_consensus_title_bracket_source_tag'],
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [title],
      })),
    })

    const notice = await screen.findByRole('complementary', {
      name: 'Notice',
    })
    expect(notice).toHaveTextContent(
      'Independent sources agree once the tag in square brackets is removed',
    )
    const canvas = notice.closest<HTMLElement>('.decision-canvas')
    if (!canvas) throw new Error('provider-consensus notice is outside its selected field')
    expect(within(canvas).getByText('New title')).toBeVisible()
  })

  it('states the decoration rule that tidied the title to its plain form', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const candidate = titleField.proposedValues[0]
    if (!candidate) throw new Error('workspace fixture requires a proposed title')
    const title = {
      ...titleField,
      automaticDecision: {
        candidate_id: 'alternative-title-1',
        decision_id: 'automatic-title',
        destination: 'title' as const,
        occurred_at: 1,
        outcome: 'candidate' as const,
        proposal_id: titleField.proposalId,
        review_case_id: 'case-1',
        selected_value: candidate,
        target_fingerprint: titleField.targetFingerprint,
      },
      classification: 'automatic_recorded' as const,
      classificationCause: 'automatic_decided' as const,
      decisionActions: [],
      editable: false,
      needsAttention: false,
      navigationRole: 'resolved' as const,
      notices: ['decoration_tidy_bracket_source_tag'],
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [title],
      })),
    })

    const notice = await screen.findByRole('complementary', {
      name: 'Notice',
    })
    expect(notice).toHaveTextContent(
      'Sources agree once the tag in square brackets is removed. The current title is tidied to match',
    )
  })

  it('states the decoration rule that kept an equivalent title unchanged', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const title = {
      ...titleField,
      automaticDecision: {
        candidate_id: null,
        decision_id: 'automatic-title-keep',
        destination: 'title' as const,
        occurred_at: 1,
        outcome: 'keep_current' as const,
        proposal_id: titleField.proposalId,
        review_case_id: 'case-1',
        selected_value: null,
        target_fingerprint: titleField.targetFingerprint,
      },
      classification: 'automatic_recorded' as const,
      classificationCause: 'automatic_decided' as const,
      decisionActions: [],
      editable: false,
      needsAttention: false,
      navigationRole: 'resolved' as const,
      notices: ['decoration_equivalent_subtitle_segment'],
      // The server drops the target-preserving alternative, so nothing is
      // offered, and the condition still says why the title is kept (#2012).
      proposedValues: [],
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [title],
      })),
    })

    const notice = await screen.findByRole('complementary', {
      name: 'Notice',
    })
    expect(notice).toHaveTextContent(
      'Sources agree once the part after the colon is removed. The current title is kept',
    )
  })

  it('states the segment guard that withheld an automatic subtitle fill', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const subtitle = {
      ...titleField,
      destination: 'subtitle' as const,
      proposalId: 'proposal-subtitle',
      targetFingerprint: 'fingerprint-subtitle',
      notices: ['subtitle_segment_provider_dissent', 'subtitle_segment_decorated_consensus'],
    }
    renderRoute('/library?lens=all&preview=case-1&field=subtitle', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [subtitle],
      })),
    })

    // The first condition is the line under the question; the box keeps the
    // rest and never says it again (#1519).
    expect(
      await screen.findByText(
        'Another source gives a different subtitle. Choose the subtitle yourself.',
      ),
    ).toBeVisible()
    const notice = screen.getByRole('complementary', { name: 'Notice' })
    expect(notice).not.toHaveTextContent('Another source gives a different subtitle')
    expect(notice).toHaveTextContent(
      'The part after the colon reads as part of the title: no source has it, or at least as many sources include it as leave it out',
    )
  })

  it.each([null, 'keep_current', 'reject'] as const)(
    'states the provider-chosen contributor display only without an owner outcome: %s',
    async (outcome) => {
      const base = detail.fields[0]
      if (!base) throw new Error('workspace fixture requires a field')
      const candidate = { kind: 'list' as const, value: ['Ada Example'] }
      const authors = {
        ...base,
        automaticDecision: {
          candidate_id: 'alternative-authors-1',
          decision_id: 'automatic-authors',
          destination: 'authors' as const,
          occurred_at: 1,
          outcome: 'candidate' as const,
          proposal_id: base.proposalId,
          review_case_id: 'case-1',
          selected_value: candidate,
          target_fingerprint: base.targetFingerprint,
        },
        currentValue: 'Example, Ada',
        destination: 'authors' as const,
        humanDecision:
          outcome === null
            ? null
            : {
                actor: 'owner',
                application: 'apply' as const,
                application_reason: null,
                decision_id: 'owner-authors',
                destination: 'authors' as const,
                occurred_at: 2,
                outcome,
                proposal_id: base.proposalId,
                review_case_id: 'case-1',
                selected_value: null,
                target_fingerprint: base.targetFingerprint,
              },
        decisionActions: [],
        editable: false,
        needsAttention: false,
        navigationRole: 'resolved' as const,
        notices: ['provider_consensus_contributor_display'],
        proposedValues: [candidate],
      }
      renderRoute('/library?lens=all&preview=case-1&field=authors', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [authors],
        })),
      })

      const recorded = await screen.findByRole('region', { name: 'Authors recorded outcome' })
      if (outcome === null) {
        expect(recorded).toHaveTextContent(
          'Sources write the names as Ada Example. The library has Example, Ada.',
        )
        expect(recorded).toHaveTextContent('Chosen value')
      } else {
        expect(recorded).not.toHaveTextContent('Sources write the names as')
        expect(recorded.querySelector('dd')).toHaveTextContent('Example, Ada')
      }
    },
  )

  it.each([
    { ownerTags: [], mediaKind: 'm4b' as const },
    { ownerTags: ['Owner tag'], mediaKind: 'm4b' as const },
    { ownerTags: ['Owner tag'], mediaKind: 'm4a' as const },
    { ownerTags: ['Owner tag'], mediaKind: 'mp3' as const },
    { ownerTags: ['Owner tag'], mediaKind: 'epub' as const },
    { ownerTags: ['Owner tag'], mediaKind: 'unknown' as const },
    { ownerTags: ['Owner tag'], mediaKind: 'audio' as const },
  ] as const)(
    'shows combined tags only for $mediaKind with $ownerTags',
    async ({ ownerTags, mediaKind }) => {
      const base = detail.fields[0]
      if (!base) throw new Error('workspace fixture requires a field')
      const sourceLists = [
        ['First', 'Shared'],
        ['Shared', 'Second'],
      ]
      const field = {
        ...base,
        destination: 'tags' as const,
        notices: ['competing_evidence'],
        currentValue: ownerTags.join(', ') || 'Not set',
        currentRaw: ownerTags,
        automaticDecision: {
          candidate_id: 'derived-tags',
          decision_id: 'automatic-tags',
          destination: 'tags' as const,
          occurred_at: 1,
          outcome: 'candidate' as const,
          proposal_id: base.proposalId,
          review_case_id: 'case-1',
          selected_value: {
            kind: 'list' as const,
            value: [...ownerTags, 'First', 'Shared', 'Second'],
          },
          target_fingerprint: base.targetFingerprint,
        },
        humanDecision: null,
        decisionActions: ['keep_current', 'accept'] as const,
        editable: true,
        needsAttention: false,
        navigationRole: 'resolved' as const,
        proposedValues: sourceLists.map((value) => ({ kind: 'list' as const, value })),
        choiceContexts: sourceLists.map((value, index) => ({
          alternativeId: `source-tags-${String(index)}`,
          evidence: value.map((tag) => ({
            language: null,
            observation: `Metadata: ${tag}`,
            role: 'external_corroboration' as const,
            source: `Source record ${String(index + 1)}`,
          })),
          limitations: [],
          rationale: 'Complete source tag list.',
          recommendation: 'no_recommendation' as const,
          recommendationReason: 'Source alternative retained.',
          selection: 'proposed' as const,
        })),
      }
      renderRoute('/library?lens=all&preview=case-1&field=tags', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          target: { ...detail.target, mediaKind },
          fields: [field],
        })),
      })
      await screen.findByRole('region', { name: 'Tags recorded choices' })
      expect(
        screen.getByRole('radio', { name: 'Choose proposed value: First · Shared' }),
      ).toBeVisible()
      expect(
        screen.getByRole('radio', { name: 'Choose proposed value: Shared · Second' }),
      ).toBeVisible()
      if (['epub', 'unknown', 'audio'].includes(mediaKind)) {
        expect(screen.queryByRole('region', { name: 'Tags recorded outcome' })).toBeNull()
        expect(screen.getByText('The sources disagree. Choose the value yourself.')).toBeVisible()
        expect(screen.queryByText('Different source tag lists.')).toBeNull()
        expect(
          screen.queryByText('Automatic combined the sources’ tags and kept the existing ones.'),
        ).toBeNull()
        return
      }
      const recorded = await screen.findByRole('region', { name: 'Tags recorded outcome' })
      expect(recorded).toHaveTextContent('First · Shared · Second')
      if (ownerTags.length) expect(recorded).toHaveTextContent('Owner tag')
      expect(recorded).toHaveTextContent('Automatic combined the sources’ tags')
      expect(screen.getByText('Different source tag lists.')).toBeVisible()
      expect(screen.queryByText('The sources disagree. Choose the value yourself.')).toBeNull()
      await userEvent.click(within(recorded).getByRole('button', { name: 'Evidence' }))
      expect(recorded).toHaveTextContent('Source record 1')
      expect(recorded).toHaveTextContent('Source record 2')
      expect(recorded).toHaveTextContent('Metadata: First')
      expect(recorded).toHaveTextContent('Metadata: Second')
    },
  )

  it.each([
    { selected: ['Ghost Stories', 'Literature & Fiction'], stated: true },
    { selected: ['Horror'], stated: false },
  ])(
    'states the genres Automatic chose when no card offers them ($stated)',
    async ({ selected, stated }) => {
      const base = detail.fields[0]
      if (!base) throw new Error('workspace fixture requires a field')
      const field = {
        ...base,
        destination: 'genres' as const,
        notices: [],
        currentValue: 'Not set',
        currentRaw: null,
        automaticDecision: {
          candidate_id: 'source-named-genres',
          decision_id: 'automatic-genres',
          destination: 'genres' as const,
          occurred_at: 1,
          outcome: 'candidate' as const,
          proposal_id: base.proposalId,
          review_case_id: 'case-1',
          selected_value: { kind: 'list' as const, value: selected },
          target_fingerprint: base.targetFingerprint,
        },
        humanDecision: null,
        decisionActions: ['keep_current', 'accept'] as const,
        editable: true,
        needsAttention: false,
        navigationRole: 'resolved' as const,
        proposedValues: [{ kind: 'list' as const, value: ['Horror'] }],
        choiceContexts: [
          {
            alternativeId: 'listed-genres',
            evidence: [
              {
                language: null,
                observation: 'Genre: Ghost Stories',
                role: 'external_corroboration' as const,
                source: 'Hardcover',
              },
            ],
            limitations: [],
            rationale: 'Hardcover',
            recommendation: 'no_recommendation' as const,
            recommendationReason: '',
            selection: 'proposed' as const,
          },
        ],
      }
      renderRoute('/library?lens=all&preview=case-1&field=genres', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [field],
        })),
      })
      const choices = await screen.findByRole('region', { name: 'Genres recorded choices' })
      const card = within(choices).getByRole('radio', { name: /Horror$/ })
      if (!stated) {
        expect(card).toBeChecked()
        expect(screen.queryByRole('region', { name: 'Genres recorded outcome' })).toBeNull()
        return
      }
      const recorded = within(choices).getByRole('region', { name: 'Genres recorded outcome' })
      expect(recorded).toHaveTextContent('Automatic')
      expect(recorded).toHaveTextContent('Ghost Stories · Literature & Fiction')
      // The card's evidence reads its own value, so it stays with the card.
      expect(within(recorded).queryByRole('button', { name: 'Evidence' })).toBeNull()
      expect(card).not.toBeChecked()
    },
  )

  it.each([
    { automaticWithheldReason: null, automaticWithheldCondition: null },
    {
      automaticWithheldReason:
        'Another source gave a value that is not offered here. Choose whether to use this one.',
      // The server names the condition its reason states (#1802).
      automaticWithheldCondition: 'competing_evidence' as const,
    },
  ])(
    'names an unoffered dissent once when one candidate fills an empty field ($automaticWithheldReason)',
    async ({ automaticWithheldReason, automaticWithheldCondition }) => {
      const base = detail.fields[0]
      if (!base) throw new Error('workspace fixture requires a field')
      const field = {
        ...base,
        destination: 'description' as const,
        notices: ['competing_evidence'],
        currentValue: 'Not set in Audiobookshelf',
        currentRaw: null,
        automaticDecision: null,
        automaticWithheldReason,
        automaticWithheldCondition,
        humanDecision: null,
        decisionActions: ['keep_current', 'accept'] as const,
        editable: true,
        needsAttention: true,
        navigationRole: 'attention' as const,
        proposedValues: [{ kind: 'text' as const, value: 'A voyage reveals a hidden city.' }],
        choiceContexts: [
          {
            alternativeId: 'source-description',
            evidence: [
              {
                language: null,
                observation: 'Description: A voyage reveals a hidden city.',
                role: 'external_corroboration' as const,
                source: 'Source record 1',
              },
            ],
            limitations: [],
            rationale: 'Source description.',
            recommendation: 'no_recommendation' as const,
            recommendationReason: 'Source alternative retained.',
            selection: 'proposed' as const,
          },
        ],
      }
      renderRoute('/library?lens=all&preview=case-1&field=description', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          target: { ...detail.target, mediaKind: 'epub' },
          fields: [field],
        })),
      })
      expect(
        (
          await screen.findAllByText(
            /^Another source gave a value that is not offered here\. Choose whether to use this one\.?$/u,
          )
        ).length,
      ).toBe(1)
      expect(
        screen.queryByText(/^The sources disagree\. Choose the value yourself\.?$/u),
      ).toBeNull()
    },
  )

  it('keeps the provider-consensus contributor statement visible while revisiting choices', async () => {
    const base = detail.fields[0]
    if (!base) throw new Error('workspace fixture requires a field')
    const candidate = { kind: 'list' as const, value: ['Ada Example'] }
    const authors = {
      ...base,
      automaticDecision: {
        candidate_id: 'alternative-authors-1',
        decision_id: 'automatic-authors',
        destination: 'authors' as const,
        occurred_at: 1,
        outcome: 'candidate' as const,
        proposal_id: base.proposalId,
        review_case_id: 'case-1',
        selected_value: candidate,
        target_fingerprint: base.targetFingerprint,
      },
      currentValue: 'Example, Ada',
      destination: 'authors' as const,
      decisionActions: ['keep_current', 'accept'] as const,
      editable: true,
      needsAttention: false,
      navigationRole: 'resolved' as const,
      notices: ['provider_consensus_contributor_display'],
      proposedValues: [candidate],
    }
    renderRoute('/library?lens=all&preview=case-1&field=authors', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [authors],
      })),
    })
    expect(
      await screen.findByText(
        wholeText('Sources write the names as Ada Example. The library has Example, Ada.'),
      ),
    ).toBeVisible()
    expect(screen.getByRole('radio', { name: /Choose current value/u })).toBeVisible()
  })

  it('explains the deterministic identity evidence for a recorded ISBN outcome', async () => {
    const base = detail.fields[0]
    if (!base) throw new Error('workspace fixture requires a field')
    const candidate = { kind: 'text' as const, value: '9780306406157' }
    const isbn = {
      ...base,
      automaticDecision: {
        candidate_id: 'alternative-isbn-1',
        decision_id: 'automatic-isbn',
        destination: 'isbn' as const,
        occurred_at: 1,
        outcome: 'candidate' as const,
        proposal_id: base.proposalId,
        review_case_id: 'case-1',
        selected_value: candidate,
        target_fingerprint: base.targetFingerprint,
      },
      destination: 'isbn' as const,
      decisionActions: [],
      editable: false,
      needsAttention: false,
      navigationRole: 'resolved' as const,
      notices: ['verified_manifestation_isbn'],
      proposedValues: [candidate],
    }
    renderRoute('/library?lens=all&preview=case-1&field=isbn', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [isbn],
      })),
    })

    const recorded = await screen.findByRole('region', { name: 'ISBN recorded outcome' })
    expect(recorded).toHaveTextContent('This file’s own identifiers confirm this ISBN.')
    expect(recorded).toHaveTextContent('Chosen value')
  })

  it('does not present automatic ISBN authority beside an owner-final override', async () => {
    const base = detail.fields[0]
    if (!base) throw new Error('workspace fixture requires a field')
    const automaticValue = { kind: 'text' as const, value: '9780306406157' }
    const ownerValue = { kind: 'text' as const, value: '9780000000002' }
    const isbn = {
      ...base,
      automaticDecision: {
        candidate_id: 'alternative-isbn-1',
        decision_id: 'automatic-isbn',
        destination: 'isbn' as const,
        occurred_at: 1,
        outcome: 'candidate' as const,
        proposal_id: base.proposalId,
        review_case_id: 'case-1',
        selected_value: automaticValue,
        target_fingerprint: base.targetFingerprint,
      },
      destination: 'isbn' as const,
      decisionActions: [],
      editable: false,
      humanDecision: {
        actor: 'owner',
        application: 'apply' as const,
        application_reason: null,
        decision_id: 'decision-isbn',
        destination: 'isbn' as const,
        occurred_at: 2,
        outcome: 'accept' as const,
        proposal_id: base.proposalId,
        review_case_id: 'case-1',
        selected_value: ownerValue,
        target_fingerprint: base.targetFingerprint,
      },
      needsAttention: false,
      navigationRole: 'resolved' as const,
      notices: ['verified_manifestation_isbn'],
      proposedValues: [automaticValue, ownerValue],
    }
    renderRoute('/library?lens=all&preview=case-1&field=isbn', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [isbn],
      })),
    })

    const recorded = await screen.findByRole('region', { name: 'ISBN recorded outcome' })
    expect(recorded).toHaveTextContent('Chosen value')
    expect(recorded).toHaveTextContent('9780000000002')
    expect(recorded).not.toHaveTextContent('This file’s own identifiers confirm this ISBN.')
  })

  // The selected card names who chose, as the field's tab does (#1765 L2).
  it.each(['automatic', 'owner'] as const)(
    'names the chooser on the selected card when %s chose it',
    async (chooser) => {
      const base = detail.fields[0]
      if (!base) throw new Error('workspace fixture requires a field')
      const value = base.proposedValues[0]
      if (!value) throw new Error('workspace fixture requires a proposed title')
      const field = {
        ...base,
        automaticDecision: {
          candidate_id: 'alternative-title-1',
          decision_id: 'automatic-title',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'candidate' as const,
          proposal_id: base.proposalId,
          review_case_id: 'case-1',
          selected_value: value,
          target_fingerprint: base.targetFingerprint,
        },
        classification:
          chooser === 'automatic' ? ('automatic_recorded' as const) : ('human_recorded' as const),
        decisionActions: ['keep_current', 'accept'] as const,
        editable: true,
        humanDecision:
          chooser === 'owner'
            ? {
                actor: 'owner',
                application: 'apply' as const,
                application_reason: null,
                decision_id: 'decision-title',
                destination: 'title' as const,
                occurred_at: 2,
                outcome: 'accept' as const,
                proposal_id: base.proposalId,
                review_case_id: 'case-1',
                selected_value: value,
                target_fingerprint: base.targetFingerprint,
              }
            : null,
        needsAttention: false,
        navigationRole: 'resolved' as const,
      }
      renderRoute('/library?lens=all&preview=case-1&field=title', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [field],
        })),
      })

      const card = await screen.findByRole('radio', { name: 'Choose proposed value: New title' })
      expect(card).toHaveAttribute('aria-checked', 'true')
      const badge = card.querySelector('.choice-chosen')
      expect(badge).toHaveTextContent(
        chooser === 'automatic' ? /^Chosen automatically$/u : /^Your choice$/u,
      )
      // A screen reader hears who chose it too, not only that it is checked.
      expect(card).toHaveAccessibleDescription(
        chooser === 'automatic' ? 'Chosen automatically' : 'Your choice',
      )
      expect(
        screen
          .getByRole('radio', { name: /Choose current value/u })
          .querySelector('.choice-chosen'),
      ).toBeNull()
    },
  )

  it.each([
    { outcome: 'keep_current' as const, currentValue: 'Unavailable', currentRaw: null },
    { outcome: 'reject' as const, currentValue: 'Unavailable', currentRaw: null },
    { outcome: 'keep_current' as const, currentValue: 'Old title', currentRaw: 'Old title' },
    { outcome: 'reject' as const, currentValue: 'Old title', currentRaw: 'Old title' },
  ])(
    'keeps the nullable owner outcome final when automatic authority remains in history: %j',
    async ({ outcome, currentValue, currentRaw }) => {
      const base = detail.fields[0]
      if (!base) throw new Error('owner-final fixture requires a field')
      const field = {
        ...base,
        automaticDecision: {
          candidate_id: 'alternative-title-1',
          decision_id: 'automatic-title',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'candidate' as const,
          proposal_id: base.proposalId,
          review_case_id: 'case-1',
          selected_value: base.proposedValues[0] ?? null,
          target_fingerprint: base.targetFingerprint,
        },
        decisionActions: [],
        editable: false,
        currentValue,
        currentRaw,
        humanDecision: {
          actor: 'owner',
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-title',
          destination: 'title' as const,
          occurred_at: 2,
          outcome,
          proposal_id: base.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: base.targetFingerprint,
        },
        needsAttention: false,
        navigationRole: 'resolved' as const,
      }
      renderRoute('/library?lens=all&preview=case-1&field=title', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [field],
        })),
      })

      const recorded = await screen.findByRole('region', { name: 'Title recorded outcome' })
      expect(recorded).toHaveTextContent(
        outcome === 'keep_current' ? 'Current value kept' : 'Change declined',
      )
      expect(recorded.querySelector('dd')).toHaveTextContent(currentValue)
      expect(recorded).not.toHaveTextContent('New title')
      expect(recorded).not.toHaveTextContent('Automatic')
      const automaticCount = screen.getByText('Automatic', { selector: 'dt' }).closest('div')
      expect(automaticCount).toHaveTextContent('0')
    },
  )

  it('keeps empty series in completion and revisited choices after an automatic candidate is overridden', async () => {
    const user = userEvent.setup()
    const base = detail.fields[0]
    if (!base) throw new Error('owner override fixture requires a field')
    const candidate = {
      kind: 'series' as const,
      value: [{ name: 'Reading Order', sequence: null }],
    }
    const series = {
      ...base,
      destination: 'series' as const,
      currentRaw: null,
      currentValue: 'Unavailable',
      automaticSelectionSources: ['Hardcover'],
      proposedValues: [candidate],
      decisionActions: ['keep_current' as const, 'accept' as const],
      classification: 'automatic_recorded' as const,
      classificationCause: 'automatic_decided' as const,
      needsAttention: false,
      navigationRole: 'resolved' as const,
      editable: true,
      automaticDecision: {
        candidate_id: 'alternative-series-1',
        decision_id: 'automatic-series',
        destination: 'series' as const,
        occurred_at: 1,
        outcome: 'candidate' as const,
        proposal_id: base.proposalId,
        review_case_id: 'case-1',
        selected_value: candidate,
        target_fingerprint: base.targetFingerprint,
      },
    }
    const owner = {
      actor: 'owner',
      application: 'apply' as const,
      application_reason: null,
      decision_id: 'owner-series',
      destination: 'series' as const,
      occurred_at: 2,
      outcome: 'keep_current' as const,
      proposal_id: base.proposalId,
      review_case_id: 'case-1',
      selected_value: null,
      target_fingerprint: base.targetFingerprint,
    }
    let current: CaseDetailView = { ...detail, fields: [series] }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      recordDecision: vi.fn(async () => {
        current = { ...detail, fields: [{ ...series, humanDecision: owner }] }
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          ...owner,
          schema_version: 'human-decision-ack-v2' as const,
          invalidation_sequences: [],
        }
      }),
    }
    renderRoute('/library?lens=all&preview=case-1&field=series', http)
    expect(await screen.findByText(/No source gave a series number/u)).toBeVisible()
    await user.click(screen.getByRole('radio', { name: 'Choose current value: Unavailable' }))
    await screen.findByRole('heading', { name: 'Review complete' })
    const completed = screen.getByRole('button', { name: /Series · Current value kept/u })
    expect(completed).toHaveTextContent('Unavailable')
    expect(completed).not.toHaveTextContent('Reading Order')
    await user.click(completed)
    expect(
      screen.getByRole('radio', { name: 'Choose current value: Unavailable' }),
    ).toHaveAttribute('aria-checked', 'true')
    expect(screen.queryByText(/No source gave a series number/u)).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Back to completion' }))
    expect(screen.getByRole('button', { name: /Series · Current value kept/u })).toHaveTextContent(
      'Unavailable',
    )
  })

  it('opens a long description without recording a choice', async () => {
    const user = userEvent.setup()
    const description =
      'A complete retained paragraph.\r\n\r\nEscaped <text> & a long word: '.repeat(8) +
      'unbroken'.repeat(50)
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('description fixture requires a field')
    const field = { ...titleField, destination: 'description' as const, currentValue: description }
    const http = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [field],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=description', http)

    const disclosure = await screen.findByText('Read full description')
    await user.click(disclosure)
    expect(screen.getAllByText((_, node) => node?.textContent === description)).toHaveLength(1)
    disclosure.focus()
    await user.keyboard('{Enter}')
    expect(http.recordDecision).not.toHaveBeenCalled()

    const fullValue = screen.getByRole('radio', { name: 'Choose current description' })
    await user.click(fullValue)
    await waitFor(() => expect(http.recordDecision).toHaveBeenCalledOnce())
  })

  // jsdom never matches :focus-visible, so a test says which focus is the
  // keyboard's; only that focus reveals a cover card (#1290).
  const keyboardFocus = (card: HTMLElement) => {
    const matches = card.matches.bind(card)
    vi.spyOn(card, 'matches').mockImplementation(
      (selector) => selector === ':focus-visible' || matches(selector),
    )
  }
  // jsdom 31 matches :focus-visible on every focus, so pointer focus is stubbed
  // the same way keyboard focus is.
  const pointerFocus = (card: HTMLElement) => {
    const matches = card.matches.bind(card)
    const spy = vi
      .spyOn(card, 'matches')
      .mockImplementation((selector) => selector !== ':focus-visible' && matches(selector))
    card.focus()
    spy.mockRestore()
  }
  // Six retained covers with complete visual checks, shared by the cover
  // check and one-tap tests.
  const coverChecks = () => {
    const base = detail.fields[0]
    if (!base) throw new Error('cover fixture requires a field')
    const reference = (index: number) => `cover_transport_ref_${String(index).repeat(64)}`
    const observation = (index: number) => ({
      candidateReference: reference(index),
      composition: 'minimal' as const,
      coverTextLanguage: 'english' as const,
      explicitImagery: 'absent' as const,
      formatBranding: 'absent' as const,
      medium: 'illustrated' as const,
      overlayMarking: 'absent' as const,
      placeholder: 'absent' as const,
      previewSha256: String(index).repeat(64),
      previewVariant: 'cover-preview-v1',
      promotionalText: 'absent' as const,
      reproduction: 'clean' as const,
      seriesStyling: 'standalone' as const,
      thumbnailLegibility: 'legible' as const,
      tieInBranding: 'absent' as const,
    })
    const candidate = (index: number, incumbent = false) => ({
      artifactId: `cover_${String(index).repeat(64)}`,
      candidateKind: 'candidate' as const,
      deterministicCitations: [`citation-${String(index)}`],
      deterministicRank: incumbent ? null : index - 1,
      deterministicRankKey: [1, 0, -960000, -800, -1200, index, reference(index)],
      height: 1200,
      identity: { outcome: 'verified_work_match' },
      incumbent,
      matchState: 'same_book' as const,
      observation: observation(index),
      originalSha256: String(index).repeat(64),
      ordinal: index,
      previewSha256: String(index).repeat(64),
      reference: reference(index),
      selectable: !incumbent,
      manualEligible: !incumbent,
      sourceKinds: [incumbent ? ('abs' as const) : ('open_library' as const)],
      state: incumbent ? ('excluded' as const) : ('acceptable' as const),
      width: 800,
    })
    const consideration = {
      id: `cover_consideration_${'c'.repeat(64)}`,
      choiceContexts: [
        {
          alternativeId: null,
          selection: 'current',
          evidence: [],
          limitations: [],
          rationale: 'Keep the local cover.',
          recommendation: 'no_recommendation',
          recommendationReason: '',
        },
        {
          alternativeId: reference(2),
          selection: 'proposed',
          evidence: [
            {
              source: 'Bound provider candidate',
              role: 'external_corroboration',
              language: null,
              observation: 'Confirmed selectable cover evidence.',
            },
          ],
          limitations: [],
          rationale: 'Selectable retained cover.',
          recommendation: 'no_recommendation',
          recommendationReason: '',
        },
        {
          alternativeId: reference(3),
          selection: 'proposed',
          evidence: [],
          limitations: [],
          rationale: 'Selectable retained cover.',
          recommendation: 'recommended',
          recommendationReason: 'Advisory context recommends this candidate.',
        },
        {
          alternativeId: reference(4),
          selection: 'proposed',
          evidence: [],
          limitations: [],
          rationale: 'Selectable retained cover.',
          recommendation: 'no_recommendation',
          recommendationReason: '',
        },
        {
          alternativeId: reference(5),
          selection: 'proposed',
          evidence: [
            {
              source: 'Unconfirmed provider candidate',
              role: 'external_corroboration',
              language: null,
              observation: 'Retained evidence without a confirmed target match.',
            },
          ],
          limitations: ['insufficient_identity_evidence'],
          rationale: 'This retained candidate requires explicit owner confirmation.',
          recommendation: 'no_recommendation',
          recommendationReason: '',
        },
      ],
      current: true,
      candidates: [
        candidate(1, true),
        candidate(2),
        candidate(3),
        candidate(4),
        {
          ...candidate(5),
          deterministicRank: null,
          deterministicRankKey: null,
          matchState: 'match_not_confirmed' as const,
          selectable: false,
          manualEligible: true,
          identity: { outcome: 'unknown', reasons: ['insufficient_identity_evidence'] },
          observation: {
            ...observation(5),
            composition: 'dense' as const,
            formatBranding: 'audiobook' as const,
            medium: 'photographic' as const,
          },
        },
        {
          ...candidate(6),
          deterministicRank: null,
          deterministicRankKey: null,
          matchState: 'match_not_confirmed' as const,
          selectable: false,
          manualEligible: false,
          contradiction: 'book' as const,
          identity: { outcome: 'conflict', reasons: ['unrelated_identifier'] },
          observation: {
            ...observation(6),
            composition: 'dense' as const,
            formatBranding: 'text_edition' as const,
            medium: 'photographic' as const,
            overlayMarking: 'present' as const,
            promotionalText: 'present' as const,
            reproduction: 'degraded' as const,
          },
        },
      ],
      incumbent: { reference: reference(1), state: 'available' as const },
      omissions: [{ reason: 'source_unavailable', reference: 'retained-unavailable-source' }],
      policy: {
        recommended_candidate_reference: reference(3),
        acceptable_candidate_references: [reference(2), reference(3), reference(4)],
        status: 'abstained',
        reasons: ['observations_ambiguous'],
      },
      policyPreferences: {
        avoidPromotionalText: true,
        avoidTieInBranding: false,
        preferMinimalComposition: false,
      },
      policyReference: `cover_policy_${'3'.repeat(64)}`,
      providerFetching: true,
      ready: false,
      reviewerAccessRevision: null,
      reviewerEngine: null,
      reviewerModel: null,
      reviewerStatus: 'completed',
      reviewerUnavailableReason: null,
      targetFingerprint: 'fingerprint-cover',
    } as const
    const coverField = {
      ...base,
      destination: 'cover' as const,
      decisionActions: [],
      editable: false,
      needsAttention: false,
      currentValue: `cover_${'1'.repeat(64)}`,
      currentRaw: `cover_${'1'.repeat(64)}`,
      proposalId: 'proposal-cover',
      targetFingerprint: 'fingerprint-cover',
      proposedValues: [{ kind: 'cover', value: `cover_${'2'.repeat(64)}` }],
      coverConsideration: consideration,
    }
    return { consideration, coverField }
  }
  // With no reviewer asked (no AI model, or an audiobook) the comparison is a
  // manual one, in plain words; a reviewer that was asked and could not
  // answer still says so (#2320).
  it.each([
    ['no reviewer was asked', 'unavailable', null, null, 'Manual cover comparison'],
    [
      'a connected reviewer could not answer',
      'unavailable',
      'openrouter',
      null,
      'Cover review is unavailable.',
    ],
    ['a reviewer failed', 'failed', null, null, 'Cover review is unavailable.'],
    [
      'a refused reviewer profile',
      'unavailable',
      null,
      'profile contract requires process_limit=32',
      'Cover review is unavailable.',
    ],
    ['a completed review', 'completed', 'anthropic', null, 'Cover review complete'],
  ] as const)(
    'labels the cover comparison when %s',
    async (_case, reviewerStatus, reviewerEngine, reviewerUnavailableReason, label) => {
      const { consideration, coverField } = coverChecks()
      renderRoute('/library?lens=all&preview=case-1&field=cover', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [
            {
              ...coverField,
              coverConsideration: {
                ...consideration,
                providerFetching: false,
                ready: true,
                reviewerStatus,
                reviewerEngine,
                reviewerUnavailableReason,
              },
            },
          ],
        })),
      })
      const comparison = await screen.findByLabelText('Choose a cover')
      expect(within(comparison).getByText(label, { exact: true })).toBeVisible()
      // A manual comparison is plain text, not the notice box (#2320).
      if (label === 'Manual cover comparison')
        expect(within(comparison).getByText(label, { exact: true })).not.toHaveClass(
          'reviewer-unavailable-detail',
        )
      else
        expect(within(comparison).getByText(label, { exact: true })).toHaveClass(
          'reviewer-unavailable-detail',
        )
      for (const other of [
        'Manual cover comparison',
        'Cover review is unavailable.',
        'Cover review complete',
      ].filter((text) => text !== label))
        expect(within(comparison).queryByText(other, { exact: true })).toBeNull()
    },
  )

  // An audiobook's covers are never reviewed visually, so no retry is offered
  // even with a cover reviewer connected; an ebook's is (#2320).
  it.each([
    ['epub', true],
    ['m4b', false],
  ] as const)('offers Retry cover review on a %s cover: %s', async (mediaKind, offered) => {
    const { consideration, coverField } = coverChecks()
    const http = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        target: { ...detail.target, mediaKind },
        fields: [
          {
            ...coverField,
            coverConsideration: {
              ...consideration,
              providerFetching: false,
              ready: true,
              reviewerStatus: 'unavailable',
              reviewerEngine: null,
              reviewerUnavailableReason: null,
            },
          },
        ],
      })),
      getReviewerLabAccess: vi.fn<ReviewHttp['getReviewerLabAccess']>(async () => ({
        ...(labsWire.body as ReviewerLabAccessView),
        revision: 9,
        keys_configured: { anthropic: true, openai: false, openrouter: false },
        mappings: {
          cover_observation: { engine: 'anthropic', family: 'claude_sonnet' },
          description_rewrite: null,
          cover_taste_build: null,
          cover_taste_judge: null,
        },
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)
    const comparison = await screen.findByLabelText('Choose a cover')
    expect(within(comparison).getByText('Manual cover comparison', { exact: true })).toBeVisible()
    await waitFor(() => expect(http.getReviewerLabAccess).toHaveBeenCalled())
    if (offered)
      expect(await screen.findByRole('button', { name: 'Retry cover review' })).toBeVisible()
    else expect(screen.queryByRole('button', { name: 'Retry cover review' })).toBeNull()
  })

  // Retry is offered only where the owner's retry would go out now: not while
  // the monthly limit is reached or the cover model lists no price; and a
  // spending or pause line stands without "Cover review is unavailable."
  // above it (ADR-0120, #2278).
  it.each([
    [
      'the limit reached',
      { code: 'spending_limit', reached_at: 1_798_400_000, unpriced: false },
      false,
    ],
    ['a model with no price', { code: 'spending_limit', reached_at: null, unpriced: true }, false],
    ['questions held', { code: 'spending_held', reached_at: null, unpriced: false }, true],
  ] as const)('offers Retry cover review with %s: %s', async (_state, view, offered) => {
    const { consideration, coverField } = coverChecks()
    const http = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        target: { ...detail.target, mediaKind: 'epub' },
        fields: [
          {
            ...coverField,
            coverConsideration: {
              ...consideration,
              providerFetching: false,
              ready: true,
              reviewerStatus: 'unavailable',
              reviewerEngine: 'anthropic',
              reviewerUnavailableReason: null,
              reviewerFailureCode: view.code,
            },
          },
        ],
      })),
      getReviewerSpending: vi.fn(async () => ({
        ...noLimitSpending,
        revision: 1,
        limit: 30,
        left: 70_000_000,
        unpriced_tasks: view.unpriced ? (['cover_observation'] as const) : [],
        reached:
          view.reached_at === null
            ? null
            : { at: view.reached_at, too_large: null, resumes_at: 1_798_761_600, left_out: 3 },
      })),
      getReviewerLabAccess: vi.fn<ReviewHttp['getReviewerLabAccess']>(async () => ({
        ...(labsWire.body as ReviewerLabAccessView),
        revision: 9,
        keys_configured: { anthropic: true, openai: false, openrouter: false },
        mappings: {
          cover_observation: { engine: 'anthropic', family: 'claude_sonnet' },
          description_rewrite: null,
          cover_taste_build: null,
          cover_taste_judge: null,
        },
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)
    const comparison = await screen.findByLabelText('Choose a cover')
    await waitFor(() => expect(http.getReviewerSpending).toHaveBeenCalled())
    await waitFor(() => expect(http.getReviewerLabAccess).toHaveBeenCalled())
    expect(within(comparison).queryByText('Cover review is unavailable.')).toBeNull()
    if (offered)
      expect(await screen.findByRole('button', { name: 'Retry cover review' })).toBeVisible()
    else {
      await waitFor(() =>
        expect(within(comparison).getByText(/monthly limit|lists no price/u)).toBeVisible(),
      )
      expect(screen.queryByRole('button', { name: 'Retry cover review' })).toBeNull()
    }
  })

  // A cover the owner took over from Automatic shows the existing Resume
  // panel once Automatic would switch it again, after the covers, so the
  // cards do not move (#1372 PR 5, K9).
  it('shows Resume automatic handling for a held cover after its choices', async () => {
    const { consideration, coverField } = coverChecks()
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          {
            ...coverField,
            manualHold: true,
            coverConsideration: { ...consideration, providerFetching: false, ready: true },
          },
        ],
      })),
    })
    const comparison = await screen.findByLabelText('Choose a cover')
    const resume = await screen.findByRole('button', { name: 'Resume automatic handling' })
    expect(
      comparison.compareDocumentPosition(resume) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
    expect(comparison).not.toContainElement(resume)
  })

  // A cover asked again after an upgrade shows the earlier choice's picture
  // on its reason line, one line tall, and the sentence alone when the
  // server names no picture (#2154, Q2 B).
  it.each([
    ['/api/v1/covers/earlier-choice?case=case-1', true],
    [null, false],
  ] as const)('shows the earlier cover choice %s beside its sentence', async (url, shown) => {
    const { consideration, coverField } = coverChecks()
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          {
            ...coverField,
            classification: 'needs_attention' as const,
            classificationCause: 'asked_again' as const,
            needsAttention: true,
            editable: true,
            decisionActions: ['keep_current', 'accept'] as const,
            coverConsideration: { ...consideration, providerFetching: false, ready: true },
            askedAgain: {
              reason: 'question_changed' as const,
              earlier: {
                outcome: 'accept' as const,
                value: { kind: 'cover', value: `cover_${'2'.repeat(64)}` },
                occurred_at: 11,
              },
              picture_url: url,
            },
          },
        ],
      })),
    })
    const question = await screen.findByRole('heading', {
      name: 'Which cover should this work use?',
    })
    const header = question.closest('header')
    expect(header).not.toBeNull()
    const reasons = header?.querySelectorAll('p') ?? []
    expect(reasons).toHaveLength(1)
    const line = reasons[0] as HTMLElement
    expect(line).toHaveTextContent(/^The cover choices changed since you chose one on .+\.$/u)
    const picture = within(line).queryByRole('img')
    if (shown) {
      expect(picture).toHaveAttribute('src', url)
      expect(picture).toHaveClass('asked-again-picture')
      expect(picture?.getAttribute('alt')).toMatch(/^The cover you chose on .+[^.]$/u)
      // The alt names the same day as the sentence.
      const day = /chose one on (.+)\.$/u.exec(line.textContent)?.[1] ?? ''
      expect(day).not.toBe('')
      expect(picture).toHaveAttribute('alt', `The cover you chose on ${day}`)
    } else {
      expect(picture).toBeNull()
      expect(within(line).queryByRole('presentation')).toBeNull()
    }
  })

  // A picture that fails to load is left out, so the line shows its sentence
  // with no broken image (#2154).
  it('leaves out an earlier cover choice picture that fails to load', async () => {
    const { consideration, coverField } = coverChecks()
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          {
            ...coverField,
            classification: 'needs_attention' as const,
            classificationCause: 'asked_again' as const,
            needsAttention: true,
            editable: true,
            decisionActions: ['keep_current', 'accept'] as const,
            coverConsideration: { ...consideration, providerFetching: false, ready: true },
            askedAgain: {
              reason: 'question_changed' as const,
              earlier: {
                outcome: 'accept' as const,
                value: { kind: 'cover', value: `cover_${'2'.repeat(64)}` },
                occurred_at: 11,
              },
              picture_url: '/api/v1/covers/earlier-choice?case=case-1',
            },
          },
        ],
      })),
    })
    const question = await screen.findByRole('heading', {
      name: 'Which cover should this work use?',
    })
    const line = question.closest('header')?.querySelector('p') as HTMLElement
    const picture = within(line).getByRole('img')
    fireEvent.error(picture)
    expect(within(line).queryByRole('img')).toBeNull()
    expect(line.querySelector('img')).toBeNull()
    expect(line).toHaveTextContent(/^The cover choices changed since you chose one on .+\.$/u)
  })

  it.each(['epub', 'm4b'] as const)('retains %s cover checks', async (mediaKind) => {
    const user = userEvent.setup()
    const { consideration, coverField } = coverChecks()
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        target: { ...detail.target, mediaKind },
        fields: [coverField],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)

    const comparison = await screen.findByLabelText('Choose a cover')
    expect(
      within(comparison).getByText(
        'Covers found so far are shown. You can choose when the search finishes.',
      ),
    ).toBeVisible()
    expect(comparison.querySelector(':scope > header > small')).toHaveTextContent(
      'Covers found so far are shown.',
    )
    expect(within(comparison).queryByText(/Recommended/u)).not.toBeInTheDocument()
    expect(comparison.querySelectorAll('.library-cover-card:disabled')).toHaveLength(6)
    expect(screen.queryByText(/1 remaining/u)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Cover Needs you' })).not.toBeInTheDocument()
    expect(http.recordDecision).not.toHaveBeenCalled()
    const cleanChecks = within(comparison).getByLabelText('Cover review of Current cover')
    expect(within(cleanChecks).getByText('No issues flagged')).toBeVisible()
    await user.click(within(cleanChecks).getByText('Cover review details'))
    const defectHeading = within(cleanChecks).getByText('Defect checks')
    const preferenceHeading = within(cleanChecks).getByText('Style and advisory notes')
    expect(
      defectHeading.compareDocumentPosition(preferenceHeading) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
    expect(within(cleanChecks).getByText('Small-preview title')).toBeVisible()
    const singleFlagChecks = within(comparison).getByLabelText(
      'Cover review of Open Library cover, 800 × 1200 px (4)',
    )
    const singleFlagSummary = singleFlagChecks.querySelector<HTMLElement>('.cover-defect-summary')
    if (!singleFlagSummary) throw new Error('single-flag cover summary is missing')
    if (mediaKind === 'epub') {
      expect(within(singleFlagSummary).getByText('1 issue flagged')).toBeVisible()
      expect(within(singleFlagSummary).getByText('Audiobook branding')).toBeVisible()
    } else {
      expect(within(singleFlagSummary).getByText('No issues flagged')).toBeVisible()
      expect(within(singleFlagSummary).queryByText('Audiobook branding')).toBeNull()
    }
    const flaggedChecks = within(comparison).getByLabelText(
      'Cover review of Open Library cover, 800 × 1200 px (5)',
    )
    const flaggedSummary = flaggedChecks.querySelector<HTMLElement>('.cover-defect-summary')
    if (!flaggedSummary) throw new Error('flagged cover summary is missing')
    expect(
      within(flaggedSummary).getByText(
        mediaKind === 'epub' ? '2 issues flagged' : '3 issues flagged',
      ),
    ).toBeVisible()
    expect(within(flaggedSummary).getByText('Overlay or marking')).toBeVisible()
    expect(within(flaggedSummary).getByText('Overlay or marking')).toHaveClass(
      'status-pill',
      'is-danger',
    )
    expect(within(flaggedSummary).getByText('Degraded reproduction')).toBeVisible()
    if (mediaKind === 'epub') {
      expect(within(flaggedSummary).queryByText('Text-edition branding')).not.toBeInTheDocument()
    } else {
      expect(within(flaggedSummary).getByText('Text-edition branding')).toBeVisible()
    }
    await user.click(within(flaggedChecks).getByText('Cover review details'))
    const observationDetails = flaggedChecks.querySelector('details')
    if (!observationDetails) throw new Error('cover observation details are missing')
    expect(within(observationDetails).getByText('Text-edition branding')).toBeVisible()
    await user.click(within(comparison).getByText('Show why'))
    expect(within(comparison).getByText('The source was unavailable')).toBeVisible()
    expect(
      comparison.querySelectorAll('.cover-choice.is-unconfirmed .library-cover-card:disabled'),
    ).toHaveLength(2)
    expect(comparison.querySelector('.library-cover-pinned')).not.toBeNull()
    // The pinned card says Current cover, so its column has no heading (#1765).
    expect(within(comparison).queryByText('Current reference')).toBeNull()
    expect(
      comparison.querySelector('.library-cover-pinned > aside')?.firstElementChild,
    ).toHaveClass('cover-choice')
    expect(within(comparison).getByText('Other covers')).toBeVisible()
    // The gallery counts covers, not choices: two of these five cannot be chosen (#1790).
    expect(within(comparison).getByText('5 covers')).toBeVisible()
    expect(comparison.querySelectorAll('.library-cover-gallery .library-cover-card')).toHaveLength(
      5,
    )

    cleanup()
    const recordDecision = vi.fn<ReviewHttp['recordDecision']>(() => new Promise(() => undefined))
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      recordDecision,
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        target: { ...detail.target, mediaKind },
        fields: [
          {
            ...coverField,
            decisionActions: ['keep_current', 'accept'] as const,
            editable: true,
            needsAttention: true,
            coverConsideration: { ...consideration, providerFetching: false, ready: true },
          },
        ],
      })),
    })
    const mixedComparison = await screen.findByLabelText('Choose a cover')
    // The card itself says the match is not confirmed before any tap.
    expect(
      within(mixedComparison).getByRole('radio', {
        name: /^Choose Open Library cover, 800 × 1200 px \(4\)/u,
      }),
    ).toHaveTextContent('Match not confirmed')
    const pinnedTrack = mixedComparison.querySelector<HTMLElement>('.library-cover-pinned')
    const currentCard = within(mixedComparison).getByRole('radio', {
      name: 'Keep current cover',
    })
    const forwardCard = within(mixedComparison).getByRole('radio', {
      name: /Open Library cover, 800 × 1200 px \(3\)/u,
    })
    const forwardChoice = forwardCard.closest<HTMLElement>('.cover-choice')
    const currentChoice = currentCard.closest<HTMLElement>('.cover-choice')
    if (!pinnedTrack || !forwardChoice || !currentChoice) {
      throw new Error('expanded cover track is missing')
    }
    Object.defineProperty(pinnedTrack, 'scrollLeft', {
      configurable: true,
      value: 0,
      writable: true,
    })
    vi.spyOn(pinnedTrack, 'getBoundingClientRect').mockReturnValue({
      left: 0,
      right: 250,
      width: 250,
    } as DOMRect)
    vi.spyOn(forwardChoice, 'getBoundingClientRect').mockReturnValue({
      left: 310,
      right: 500,
      width: 190,
    } as DOMRect)
    // Focus from a pointer arrives on mousedown and must not move the card
    // from under the press; only keyboard focus reveals it (#1290).
    pointerFocus(forwardCard)
    expect(pinnedTrack.scrollLeft).toBe(0)
    forwardCard.blur()
    keyboardFocus(forwardCard)
    keyboardFocus(currentCard)
    forwardCard.focus()
    expect(pinnedTrack.scrollLeft).toBe(310)
    vi.spyOn(currentChoice, 'getBoundingClientRect').mockReturnValue({
      left: -120,
      right: 70,
      width: 190,
    } as DOMRect)
    currentCard.focus()
    expect(pinnedTrack.scrollLeft).toBe(190)

    await user.click(
      within(mixedComparison).getByRole('button', {
        name: 'Evidence for Open Library cover, 800 × 1200 px (4)',
      }),
    )
    // Open, a cover card's control is named for what it now reads (WCAG 2.5.3).
    expect(
      within(mixedComparison).getByRole('button', {
        name: 'Hide evidence for Open Library cover, 800 × 1200 px (4)',
      }),
    ).toHaveAttribute('aria-expanded', 'true')
    const ineligibleEvidence = within(mixedComparison).getByLabelText(
      'Open Library cover, 800 × 1200 px (4) evidence',
    )
    await user.click(ineligibleEvidence)
    fireEvent.keyDown(ineligibleEvidence, { key: 'Enter' })
    fireEvent.keyDown(ineligibleEvidence, { key: ' ' })
    expect(recordDecision).not.toHaveBeenCalled()

    await user.click(
      within(mixedComparison).getByRole('button', {
        name: 'Evidence for Open Library cover, 800 × 1200 px (1)',
      }),
    )
    await user.click(
      within(mixedComparison).getByLabelText('Open Library cover, 800 × 1200 px (1) evidence'),
    )
    expect(recordDecision).not.toHaveBeenCalled()
    // One tap records; there is no dialog to confirm or cancel (#1290).
    const firstAlternative = within(mixedComparison).getByRole('radio', {
      name: /^Choose Open Library cover, 800 × 1200 px \(1\)/u,
    })
    await user.click(firstAlternative)
    expect(recordDecision).toHaveBeenCalledOnce()
    expect(recordDecision.mock.calls[0]?.[1]).toEqual(
      expect.objectContaining({
        outcome: 'accept',
        selectedValue: { kind: 'cover', value: `cover_${'2'.repeat(64)}` },
        coverConfirmation: { expected_selection_id: null, confirm_unverified_match: false },
      }),
    )
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(firstAlternative).toHaveTextContent('Recording…')

    cleanup()
    const revision = vi.fn<ReviewHttp['recordDecision']>(() => new Promise(() => undefined))
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      recordDecision: revision,
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          {
            ...coverField,
            editable: true,
            needsAttention: false,
            decisionActions: ['keep_current', 'accept'] as const,
            currentCoverSelectionId: `cover_selection_${'a'.repeat(64)}`,
            currentCoverSelectionArtifactId: `cover_${'2'.repeat(64)}`,
            coverConsideration: { ...consideration, providerFetching: false, ready: true },
          },
        ],
      })),
    })
    await user.click(
      await screen.findByRole('radio', { name: 'Choose Open Library cover, 800 × 1200 px (4)' }),
    )
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(revision).toHaveBeenCalledOnce()
    expect(revision.mock.calls[0]?.[1].coverConfirmation).toEqual({
      expected_selection_id: `cover_selection_${'a'.repeat(64)}`,
      confirm_unverified_match: true,
    })

    cleanup()
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          {
            ...coverField,
            classificationReason: 'Your choice is being written and cannot be changed yet.',
            humanDecision: {
              actor: 'owner' as const,
              application: 'apply' as const,
              application_reason: null,
              decision_id: 'recorded-cover',
              destination: 'cover' as const,
              occurred_at: 1,
              outcome: 'accept' as const,
              proposal_id: coverField.proposalId,
              review_case_id: 'case-1',
              target_fingerprint: coverField.targetFingerprint,
              selected_value: { kind: 'cover', value: `cover_${'2'.repeat(64)}` },
            },
            coverConsideration: { ...consideration, providerFetching: false, ready: true },
          },
        ],
      })),
    })
    expect(
      await screen.findByText('Your choice is being written and cannot be changed yet.'),
    ).toBeVisible()
    expect(
      screen.getByLabelText('Choose a cover').querySelectorAll('.library-cover-card:disabled'),
    ).toHaveLength(6)

    // Once its write is checked, nothing is in flight: the cover stays closed
    // here, and the line says so (#2611).
    cleanup()
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          {
            ...coverField,
            classificationReason: 'Your choice was written and checked. It cannot be changed here.',
            humanDecision: {
              actor: 'owner' as const,
              application: 'apply' as const,
              application_reason: null,
              decision_id: 'recorded-cover',
              destination: 'cover' as const,
              occurred_at: 1,
              outcome: 'accept' as const,
              proposal_id: coverField.proposalId,
              review_case_id: 'case-1',
              target_fingerprint: coverField.targetFingerprint,
              selected_value: { kind: 'cover', value: `cover_${'2'.repeat(64)}` },
            },
            coverConsideration: { ...consideration, providerFetching: false, ready: true },
          },
        ],
      })),
    })
    expect(
      await screen.findByText('Your choice was written and checked. It cannot be changed here.'),
    ).toBeVisible()
    expect(screen.queryByText('Your choice is being written and cannot be changed yet.')).toBeNull()

    cleanup()
    const recommended = {
      ...consideration,
      providerFetching: false,
      ready: true,
      policy: {
        ...consideration.policy,
        status: 'recommended' as const,
      },
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        target: { ...detail.target, mediaKind },
        fields: [{ ...coverField, coverConsideration: recommended }],
      })),
    })
    const recommendedComparison = await screen.findByLabelText('Choose a cover')
    expect(within(recommendedComparison).getByText('Recommended cover ready')).toBeVisible()
    // The recommended card carries its reason, so the header has no caption (#1765).
    expect(recommendedComparison.querySelector(':scope > header > small')).toBeNull()
    // A proposed cover card is named by its sources, never "Alternative N" (#1519).
    const recommendedCard = within(recommendedComparison).getByRole('radio', {
      name: 'Choose Open Library cover, 800 × 1200 px (2)',
    })
    expect(recommendedCard.querySelector('small')).toHaveTextContent(/^Recommended$/u)
    // A screen reader hears the mark, the title and the reason the card shows (#1837).
    expect(recommendedCard).toHaveAccessibleDescription(
      `Recommended ${recommendedCard.querySelector('strong')?.textContent ?? ''} ${recommendedCard.querySelector('.choice-recommendation')?.textContent ?? ''}`,
    )
    expect(recommendedCard.querySelector('.choice-recommendation')).not.toBeNull()
    expect(within(recommendedComparison).queryByText(/Alternative \d cover/u)).toBeNull()

    // The measured rules' stage says why nothing is recommended (#1363).
    for (const [outcome, explanation] of [
      ['keep', 'The current cover has no fault, so it is kept.'],
      ['hold', 'The title names a different book from most covers. Check the title first.'],
    ] as const) {
      cleanup()
      const ownerReady = {
        ...consideration,
        providerFetching: false,
        ready: true,
        policy: {
          ...consideration.policy,
          recommended_candidate_reference: null,
          status: 'abstained' as const,
          reasons: [outcome === 'keep' ? 'current_cover_kept' : 'title_names_other_work'],
        },
        stage: {
          language: null,
          outcome,
          reason: outcome === 'keep' ? null : ('title_names_other_work' as const),
        },
      }
      renderRoute('/library?lens=all&preview=case-1&field=cover', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          target: { ...detail.target, mediaKind },
          fields: [{ ...coverField, coverConsideration: ownerReady }],
        })),
      })
      const ownerReadyComparison = await screen.findByLabelText('Choose a cover')
      expect(within(ownerReadyComparison).getByText('Cover choices ready')).toBeVisible()
      expect(within(ownerReadyComparison).getByText(explanation)).toBeVisible()
      expect(within(ownerReadyComparison).queryByText(/· Recommended/u)).not.toBeInTheDocument()
    }

    // A current cover whose own source names another book is held with its
    // own pill alone, and its card says it contradicts the book (#1866); a
    // read that settled nothing says so, not "no fault"; once the owner has
    // chosen, the stage says nothing (#1362).
    const stageReady = {
      ...consideration,
      providerFetching: false,
      ready: true,
      policy: {
        ...consideration.policy,
        recommended_candidate_reference: null,
        status: 'abstained' as const,
        reasons: ['current_cover_kept'],
      },
      stage: { language: null, outcome: 'keep' as const, reason: null },
    }
    for (const [field, pill, sentence] of [
      [
        {
          ...coverField,
          coverConsideration: {
            ...stageReady,
            policy: { ...stageReady.policy, reasons: ['current_contradicted'] },
            stage: {
              language: null,
              outcome: 'hold' as const,
              reason: 'current_contradicted' as const,
            },
          },
        },
        "Cover's source names another book",
        null,
      ],
      [
        {
          ...coverField,
          coverConsideration: {
            ...stageReady,
            incumbent: { reference: null, state: 'unavailable' as const },
          },
        },
        null,
        'Audiobookshelf did not return the current cover, so Mechanical Librarian keeps it until the next scan.',
      ],
      [
        {
          ...coverField,
          humanDecision: {
            actor: 'owner' as const,
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'recorded-cover',
            destination: 'cover' as const,
            occurred_at: 1,
            outcome: 'keep_current' as const,
            proposal_id: coverField.proposalId,
            review_case_id: 'case-1',
            target_fingerprint: coverField.targetFingerprint,
            selected_value: null,
          },
          coverConsideration: stageReady,
        },
        null,
        null,
      ],
    ] as const) {
      cleanup()
      renderRoute('/library?lens=all&preview=case-1&field=cover', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          target: { ...detail.target, mediaKind },
          fields: [field],
        })),
      })
      const comparison = await screen.findByLabelText('Choose a cover')
      if (pill !== null) expect(within(comparison).getByText(pill)).toBeVisible()
      const caption = comparison.querySelector(':scope > header > small')
      if (sentence === null) expect(caption).toBeNull()
      else expect(caption).toHaveTextContent(sentence)
      expect(comparison).not.toHaveTextContent(
        'A source of the current cover names a different book.',
      )
      // The held current card names the contradiction, with no line saying
      // it cannot be chosen (#1866).
      const currentCard = comparison.querySelector<HTMLElement>('.library-cover-card.is-current')
      if (pill !== null) {
        expect(currentCard?.querySelector('strong')).toHaveTextContent(/^Contradicts this book$/u)
        expect(currentCard?.querySelector('.choice-recommendation')).toBeNull()
      } else if (currentCard?.querySelector('strong'))
        expect(currentCard.querySelector('strong')).not.toHaveTextContent('Contradicts this book')
      expect(
        within(comparison).queryByText('The current cover has no fault, so it is kept.'),
      ).not.toBeInTheDocument()
    }

    // A kept cover with a fault shows the fault's pill and no caption: "no
    // fault" would contradict the pill (#1363).
    cleanup()
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        target: { ...detail.target, mediaKind },
        fields: [
          {
            ...coverField,
            coverConsideration: {
              ...consideration,
              providerFetching: false,
              ready: true,
              policy: {
                ...consideration.policy,
                recommended_candidate_reference: null,
                status: 'abstained' as const,
                reasons: ['below_floor'],
              },
              stage: { language: null, outcome: 'keep' as const, reason: 'below_floor' as const },
            },
          },
        ],
      })),
    })
    const keptWithFault = await screen.findByLabelText('Choose a cover')
    expect(within(keptWithFault).getByText('Cover choices ready')).toBeVisible()
    expect(within(keptWithFault).getByText('Under 300 px')).toBeVisible()
    expect(keptWithFault.querySelector(':scope > header > small')).toBeNull()
    expect(
      within(keptWithFault).queryByText('The current cover has no fault, so it is kept.'),
    ).not.toBeInTheDocument()

    // Over a populated cover the stage's choice is a suggestion: "Switch
    // suggested" with its fault's pill alone, and no settings line on its
    // card (#1363 M2, M3).
    cleanup()
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        target: { ...detail.target, mediaKind },
        fields: [
          {
            ...coverField,
            coverConsideration: {
              ...recommended,
              choiceContexts: recommended.choiceContexts.map((context) =>
                context.alternativeId === recommended.policy.recommended_candidate_reference
                  ? {
                      ...context,
                      recommendation: 'recommended' as const,
                      recommendationReason: 'Your cover settings choose this cover.',
                    }
                  : context,
              ),
              stage: {
                language: null,
                outcome: 'suggest' as const,
                reason: 'below_floor' as const,
              },
            },
          },
        ],
      })),
    })
    const suggested = await screen.findByLabelText('Choose a cover')
    expect(within(suggested).getByText('Switch suggested')).toBeVisible()
    expect(within(suggested).queryByText('Recommended cover ready')).not.toBeInTheDocument()
    expect(within(suggested).getByText('Under 300 px')).toBeVisible()
    expect(suggested.querySelector(':scope > header > small')).toBeNull()
    expect(within(suggested).queryByText(/^Suggested because/u)).not.toBeInTheDocument()
    expect(
      within(suggested).queryByText('Your cover settings choose this cover.'),
    ).not.toBeInTheDocument()
    const suggestedCard = within(suggested).getByRole('radio', {
      name: 'Choose Open Library cover, 800 × 1200 px (2)',
    })
    expect(suggestedCard.querySelector('small')).toHaveTextContent(/^Suggested$/u)
    // A suggestion has no reason line, so its mark is what says which card it is (#1837).
    expect(suggestedCard).toHaveAccessibleDescription(
      `Suggested ${suggestedCard.querySelector('strong')?.textContent ?? ''}`,
    )

    // Once the owner keeps the current cover, the suggestion is no longer
    // pending: the field is headed as any answered comparison, keeps its
    // fault's pill, and the suggested card still says what it is (#1866).
    cleanup()
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        target: { ...detail.target, mediaKind },
        fields: [
          {
            ...coverField,
            humanDecision: {
              actor: 'owner' as const,
              application: 'apply' as const,
              application_reason: null,
              decision_id: 'kept-cover',
              destination: 'cover' as const,
              occurred_at: 1,
              outcome: 'keep_current' as const,
              proposal_id: coverField.proposalId,
              review_case_id: 'case-1',
              target_fingerprint: coverField.targetFingerprint,
              selected_value: null,
            },
            coverConsideration: {
              ...recommended,
              stage: {
                language: null,
                outcome: 'suggest' as const,
                reason: 'below_floor' as const,
              },
            },
          },
        ],
      })),
    })
    const answered = await screen.findByLabelText('Choose a cover')
    expect(answered.querySelector(':scope > header > strong')).toHaveTextContent(
      /^Cover choices ready$/u,
    )
    expect(within(answered).queryByText('Switch suggested')).not.toBeInTheDocument()
    expect(within(answered).getByText('Under 300 px')).toBeVisible()
    expect(
      within(answered)
        .getByRole('radio', { name: 'Choose Open Library cover, 800 × 1200 px (2)' })
        .querySelector('small'),
    ).toHaveTextContent(/^Suggested$/u)
  })

  describe('cover choices (#1290)', () => {
    type CoverConsideration = NonNullable<CaseDetailView['fields'][number]['coverConsideration']>
    const coverHttp = (
      change: (consideration: CoverConsideration) => Partial<CoverConsideration> = () => ({}),
    ) => {
      const { consideration, coverField } = coverChecks()
      return {
        ...createHttp(),
        recordDecision: vi.fn<ReviewHttp['recordDecision']>(() => new Promise(() => undefined)),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [
            {
              ...coverField,
              decisionActions: ['keep_current', 'accept'] as const,
              editable: true,
              needsAttention: true,
              coverConsideration: {
                ...consideration,
                providerFetching: false,
                ready: true,
                ...change(consideration),
              },
            },
          ],
        })),
      }
    }

    it("shows every cover's pixel size and every source", async () => {
      renderRoute(
        '/library?lens=all&preview=case-1&field=cover',
        coverHttp((consideration) => ({
          candidates: consideration.candidates.map((candidate, index) =>
            index === 2
              ? {
                  ...candidate,
                  width: 305,
                  height: 480,
                  sourceKinds: ['hardcover', 'open_library'] as const,
                }
              : candidate,
          ),
        })),
      )
      const group = await screen.findByRole('radiogroup', {
        name: 'Which cover should this work use?',
      })
      const cards = within(group).getAllByRole('radio')
      expect(cards).toHaveLength(6)
      for (const card of cards) {
        // The size and the sources are stated even where a rationale exists.
        expect(card.querySelector('.cover-dimensions')?.textContent).toMatch(/^\d+ × \d+ px$/u)
        expect(card.querySelector('.cover-sources')?.textContent).not.toBe('')
        const image = within(card).getByRole('img')
        expect(image).toHaveAttribute('loading', 'lazy')
        expect(image).toHaveAttribute('decoding', 'async')
      }
      const merged = within(group).getByRole('radio', {
        name: 'Choose Hardcover and Open Library cover',
      })
      expect(merged.querySelector('.cover-dimensions')).toHaveTextContent('305 × 480 px')
      expect(merged.querySelector('.cover-sources')).toHaveTextContent('Hardcover · Open Library')
      expect(within(merged).getByText('Selectable retained cover.')).toBeVisible()
      expect(
        within(group)
          .getByRole('radio', { name: 'Keep current cover' })
          .querySelector('.cover-dimensions'),
      ).toHaveTextContent('800 × 1200 px')
    })

    it('shows a kept original that does not decode as Image unavailable and puts it back (#1362)', async () => {
      const user = userEvent.setup()
      const http = coverHttp((consideration) => {
        const last = consideration.candidates.at(-1)
        if (last === undefined) throw new Error('fixture')
        return {
          candidates: [
            ...consideration.candidates,
            {
              ...last,
              artifactId: `cover_${'9'.repeat(64)}`,
              candidateKind: 'retained' as const,
              deterministicRank: null,
              deterministicRankKey: null,
              height: null,
              identity: null,
              incumbent: false,
              manualEligible: true,
              matchState: 'match_not_confirmed' as const,
              observation: null,
              ordinal: consideration.candidates.length,
              originalSha256: '9'.repeat(64),
              previewSha256: null,
              reference: `cover_ref_${'9'.repeat(64)}`,
              selectable: true,
              sourceKinds: ['retained'] as const,
              state: 'available' as const,
              width: null,
            },
          ],
          // The server names no omission for the retained original (#1362).
          omissions: [],
        }
      })
      renderRoute('/library?lens=all&preview=case-1&field=cover', http)
      const group = await screen.findByRole('radiogroup', {
        name: 'Which cover should this work use?',
      })
      const card = within(group).getByRole('radio', { name: 'Choose Replaced cover' })
      // The same "Image unavailable" as a preview that fails to load, and no
      // image is ever requested for it, nor a size stated.
      expect(within(card).getByRole('img', { name: 'Cover unavailable' })).toHaveTextContent(
        'Image unavailable',
      )
      expect(card.querySelector('img')).toBeNull()
      expect(card.querySelector('.cover-dimensions')).toBeNull()
      expect(document.querySelector('.library-cover-excluded')).toBeNull()
      expect(
        [...document.querySelectorAll('img')].some((image) =>
          image.getAttribute('src')?.endsWith(encodeURIComponent(`cover_ref_${'9'.repeat(64)}`)),
        ),
      ).toBe(false)
      await user.click(card)
      await waitFor(() => expect(http.recordDecision).toHaveBeenCalledOnce())
      expect(http.recordDecision.mock.calls[0]?.[1]).toMatchObject({
        outcome: 'accept',
        selectedValue: { kind: 'cover', value: `cover_${'9'.repeat(64)}` },
      })
    })

    it('counts merged duplicate images apart from unavailable candidates', async () => {
      renderRoute(
        '/library?lens=all&preview=case-1&field=cover',
        coverHttp(() => ({
          omissions: [
            { reason: 'duplicate_preview', reference: 'merged-a', retained_reference: 'kept' },
            { reason: 'duplicate_preview', reference: 'merged-b', retained_reference: 'kept' },
            { reason: 'source_unavailable', reference: 'retained-unavailable-source' },
          ],
        })),
      )
      const comparison = await screen.findByRole('region', { name: 'Choose a cover' })
      expect(
        within(comparison).getByText(
          '2 duplicate images merged. Each card names every source that offered it.',
        ),
      ).toBeVisible()
      const unavailable = comparison.querySelector('.library-cover-excluded')
      expect(unavailable?.querySelector('summary')).toHaveTextContent('1 cover not shown')
      expect(unavailable?.querySelectorAll('p')).toHaveLength(1)
      cleanup()
      renderRoute(
        '/library?lens=all&preview=case-1&field=cover',
        coverHttp(() => ({
          omissions: [
            { reason: 'duplicate_preview', reference: 'merged', retained_reference: 'kept' },
          ],
        })),
      )
      expect(
        await screen.findByText(
          '1 duplicate image merged. Each card names every source that offered it.',
        ),
      ).toBeVisible()
      expect(document.querySelector('.library-cover-excluded')).toBeNull()
    })

    it('names a larger copy once, on its own card (#1363 M9)', async () => {
      // The EPUB copy of the current picture is shown as its own card, so the
      // current card does not name the EPUB and nothing reads as merged.
      renderRoute(
        '/library?lens=all&preview=case-1&field=cover',
        coverHttp((consideration) => {
          const current = consideration.candidates.find((candidate) => candidate.incumbent)
          const larger = consideration.candidates.find((candidate) => !candidate.incumbent)
          if (current === undefined || larger === undefined) throw new Error('fixture')
          return {
            candidates: consideration.candidates.map((candidate) =>
              candidate === current
                ? { ...candidate, sourceKinds: ['abs', 'epub'] as const }
                : candidate === larger
                  ? {
                      ...candidate,
                      candidateKind: 'larger_copy' as const,
                      sourceKinds: ['epub'] as const,
                    }
                  : candidate,
            ),
            omissions: [
              {
                reason: 'duplicate_preview',
                reference: larger.reference,
                retained_reference: current.reference,
              },
            ],
          }
        }),
      )
      const group = await screen.findByRole('radiogroup', {
        name: 'Which cover should this work use?',
      })
      expect(
        within(group)
          .getByRole('radio', { name: 'Keep current cover' })
          .querySelector('.cover-sources'),
      ).toHaveTextContent(/^Audiobookshelf$/u)
      expect(document.querySelector('.cover-merged')).toBeNull()
    })

    it('still names a current cover duplicate beside a larger copy', async () => {
      renderRoute(
        '/library?lens=all&preview=case-1&field=cover',
        coverHttp((consideration) => {
          const current = consideration.candidates.find((candidate) => candidate.incumbent)
          const larger = consideration.candidates.find((candidate) => !candidate.incumbent)
          if (current === undefined || larger === undefined) throw new Error('fixture')
          return {
            candidates: consideration.candidates.map((candidate) =>
              candidate === current
                ? { ...candidate, sourceKinds: ['abs', 'epub', 'hardcover'] as const }
                : candidate === larger
                  ? {
                      ...candidate,
                      candidateKind: 'larger_copy' as const,
                      sourceKinds: ['epub'] as const,
                    }
                  : candidate,
            ),
            omissions: [
              {
                reason: 'duplicate_preview',
                reference: larger.reference,
                retained_reference: current.reference,
              },
              {
                reason: 'duplicate_preview',
                reference: 'hardcover-copy',
                retained_reference: current.reference,
              },
            ],
          }
        }),
      )
      const group = await screen.findByRole('radiogroup', {
        name: 'Which cover should this work use?',
      })
      expect(
        within(group)
          .getByRole('radio', { name: 'Keep current cover' })
          .querySelector('.cover-sources'),
      ).toHaveTextContent('Audiobookshelf · EPUB file · Hardcover')
      expect(
        screen.getByText('1 duplicate image merged. Each card names every source that offered it.'),
      ).toBeVisible()
    })

    it('never counts an admission truncation as a cover not shown', async () => {
      // A truncation row stands for covers never fetched, not an image (#1778).
      renderRoute(
        '/library?lens=all&preview=case-1&field=cover',
        coverHttp(() => ({
          omissions: [
            { reason: 'source_truncated', reference: 'truncated-provider-limit' },
            { reason: 'source_truncated', reference: 'truncated-same-art' },
            { reason: 'source_unavailable', reference: 'retained-unavailable-source' },
          ],
        })),
      )
      const comparison = await screen.findByRole('region', { name: 'Choose a cover' })
      const unavailable = comparison.querySelector('.library-cover-excluded')
      expect(unavailable?.querySelector('summary')).toHaveTextContent('1 cover not shown')
      expect(unavailable?.querySelectorAll('p')).toHaveLength(1)
      expect(within(comparison).queryByText('The image arrived incomplete')).toBeNull()
      cleanup()
      renderRoute(
        '/library?lens=all&preview=case-1&field=cover',
        coverHttp(() => ({
          omissions: [{ reason: 'source_truncated', reference: 'truncated-provider-limit' }],
        })),
      )
      await screen.findByRole('region', { name: 'Choose a cover' })
      expect(document.querySelector('.library-cover-excluded')).toBeNull()
    })

    it('records a cover in one tap with confirm_unverified_match for an unconfirmed match', async () => {
      const user = userEvent.setup()
      const http = coverHttp()
      renderRoute('/library?lens=all&preview=case-1&field=cover', http)
      const group = await screen.findByRole('radiogroup', {
        name: 'Which cover should this work use?',
      })
      const radios = within(group).getAllByRole('radio')
      expect(radios.map((radio) => radio.getAttribute('aria-posinset'))).toEqual(
        radios.map((_, index) => String(index + 1)),
      )
      expect(radios.map((radio) => radio.tabIndex).filter((index) => index === 0)).toHaveLength(1)
      // Arrows move between covers and record nothing.
      const current = within(group).getByRole('radio', { name: 'Keep current cover' })
      await waitFor(() => expect(document.querySelector('[data-route-focus]')).toHaveFocus())
      current.focus()
      await user.keyboard('{ArrowRight}')
      expect(
        within(group).getByRole('radio', { name: 'Choose Open Library cover, 800 × 1200 px (1)' }),
      ).toHaveFocus()
      expect(http.recordDecision).not.toHaveBeenCalled()
      // The card states the unconfirmed match before the tap; the tap itself
      // is the explicit choice.
      const unconfirmed = within(group).getByRole('radio', {
        name: 'Choose Open Library cover, 800 × 1200 px (4)',
      })
      expect(unconfirmed).toHaveTextContent('Match not confirmed')
      await user.click(unconfirmed)
      expect(screen.queryByRole('dialog')).toBeNull()
      expect(http.recordDecision).toHaveBeenCalledOnce()
      expect(http.recordDecision.mock.calls[0]?.[1]).toEqual(
        expect.objectContaining({
          destination: 'cover',
          outcome: 'accept',
          selectedValue: { kind: 'cover', value: `cover_${'5'.repeat(64)}` },
          coverConfirmation: { expected_selection_id: null, confirm_unverified_match: true },
        }),
      )
      expect(screen.queryByText(/^Selecting an outcome records/u)).toBeNull()
    })

    it('names a cover from the matched book without confirming its recording (#1642)', async () => {
      const user = userEvent.setup()
      const matched = `cover_transport_ref_${'5'.repeat(64)}`
      const http = coverHttp((consideration) => ({
        candidates: consideration.candidates.map((candidate) =>
          candidate.reference === matched
            ? { ...candidate, matchReason: 'matched_book' as const }
            : candidate,
        ),
      }))
      renderRoute('/library?lens=all&preview=case-1&field=cover', http)
      const group = await screen.findByRole('radiogroup', {
        name: 'Which cover should this work use?',
      })
      const card = within(group).getByRole('radio', {
        name: 'Choose Open Library cover, 800 × 1200 px (4)',
      })
      expect(card).toHaveTextContent('Same book · recording not confirmed')
      expect(card).toHaveTextContent('From the matched book, not a confirmed recording.')
      expect(card).not.toHaveTextContent('Match not confirmed')
      expect(card).not.toHaveTextContent('No source confirms this cover belongs')
      // A cover that contradicts the book says so instead (#1790).
      const contradicting = within(group).getByRole('radio', {
        name: 'Choose Open Library cover, 800 × 1200 px (5)',
      })
      expect(contradicting).toHaveTextContent('Contradicts this book')
      expect(contradicting).not.toHaveTextContent('Match not confirmed')
      expect(contradicting.querySelector('.choice-recommendation')).toHaveTextContent(
        'A source says it belongs to a different book, so you cannot choose it.',
      )
      // The matched-book card keeps its reason, the control for the line above.
      expect(card.querySelector('.choice-recommendation')).toHaveTextContent(
        'From the matched book, not a confirmed recording.',
      )
      // The match stays unverified, so the tap still confirms it.
      await user.click(card)
      expect(http.recordDecision.mock.calls[0]?.[1]).toEqual(
        expect.objectContaining({
          outcome: 'accept',
          coverConfirmation: { expected_selection_id: null, confirm_unverified_match: true },
        }),
      )
    })

    it.each([
      [[], null],
      [['creator_initials_folded'], "An author's initials are written differently in this source."],
    ] as const)(
      'names a cover matched by title and author, chosen only by the owner (#1355) %#',
      async (reasons, line) => {
        const user = userEvent.setup()
        const matched = `cover_transport_ref_${'5'.repeat(64)}`
        const http = coverHttp((consideration) => ({
          candidates: consideration.candidates.map((candidate) =>
            candidate.reference === matched
              ? {
                  ...candidate,
                  matchReason: 'title_and_author' as const,
                  identity: { ...candidate.identity, reasons: [...reasons] },
                }
              : candidate,
          ),
        }))
        renderRoute('/library?lens=all&preview=case-1&field=cover', http)
        const group = await screen.findByRole('radiogroup', {
          name: 'Which cover should this work use?',
        })
        const card = within(group).getByRole('radio', {
          name: 'Choose Open Library cover, 800 × 1200 px (4)',
        })
        expect(card).toHaveTextContent('Same title and author')
        expect(card).not.toHaveTextContent('Match not confirmed')
        expect(card).not.toHaveTextContent('Same book')
        if (line === null) expect(card.querySelector('.choice-recommendation')).toBeNull()
        else expect(card.querySelector('.choice-recommendation')).toHaveTextContent(line)
        // Nothing is recommended for it; the owner's tap confirms the match.
        await user.click(card)
        expect(http.recordDecision.mock.calls[0]?.[1]).toEqual(
          expect.objectContaining({
            outcome: 'accept',
            coverConfirmation: { expected_selection_id: null, confirm_unverified_match: true },
          }),
        )
      },
    )
  })

  describe('a cover that contradicts the book (#1790)', () => {
    const unconfirmed = (reference: string, overrides: Record<string, unknown> = {}) =>
      coverCandidate({
        artifact_id: `artifact-${reference}`,
        reference,
        deterministic_rank: null,
        deterministic_rank_key: null,
        match_state: 'match_not_confirmed',
        selectable: false,
        state: 'excluded',
        ...overrides,
        identity: coverIdentity({
          candidate_reference: reference,
          preview_reference: `cover-preview-${reference}`,
          outcome: 'unknown',
          reasons: ['insufficient_identity_evidence'],
          ...(overrides.identity as Record<string, unknown> | undefined),
        }),
      })
    const proposed = (reference: string, overrides: Record<string, unknown> = {}) =>
      choiceContext({ alternative_id: reference, selection: 'proposed', ...overrides })
    // The mapper builds the consideration, so the card reads what the server
    // sends: a recommended confirmed cover, an unconfirmed one, one from the
    // matched book and the contradicting one.
    const contradictionHttp = (identity: Record<string, unknown>, matchReason: string | null) => {
      const { coverField } = coverChecks()
      const consideration = mapCoverConsideration(
        coverConsideration({
          candidates: [
            coverCandidate({ state: 'recommended' }),
            unconfirmed('candidate-2', { ordinal: 1 }),
            unconfirmed('candidate-3', { ordinal: 2, match_reason: 'matched_book' }),
            unconfirmed('candidate-4', {
              ordinal: 3,
              identity,
              manual_eligible: false,
              match_reason: matchReason,
            }),
          ],
          choice_contexts: [
            choiceContext(),
            proposed('candidate-1', {
              recommendation: 'recommended',
              recommendation_reason: 'The clearest cover for this book.',
            }),
            proposed('candidate-2'),
            proposed('candidate-3'),
          ],
          policy: coverPolicyReport({
            recommended_candidate_reference: 'candidate-1',
            status: 'recommended',
          }),
          ready: true,
        }) as Parameters<typeof mapCoverConsideration>[0],
      )
      return {
        ...createHttp(),
        recordDecision: vi.fn<ReviewHttp['recordDecision']>(() => new Promise(() => undefined)),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [
            {
              ...coverField,
              decisionActions: ['keep_current', 'accept'] as const,
              editable: true,
              needsAttention: true,
              coverConsideration: consideration,
            },
          ],
        })),
      }
    }
    const book = 'A source says it belongs to a different book, so you cannot choose it.'
    const edition = 'A source says it belongs to a different edition, so you cannot choose it.'
    const creator = 'A source names a different author or contributor, so you cannot choose it.'

    it.each([
      ['a different book', 'conflict', 'unrelated_identifier', null, book],
      ['a different work', 'conflict', 'edition_work_contradiction', null, book],
      ['a different edition', 'conflict', 'manifestation_publication_incompatible', null, edition],
      [
        'a different creator',
        'unknown',
        'retained_creator_or_contributor_disagreement',
        null,
        creator,
      ],
      [
        'a different creator on a matched-book cover',
        'unknown',
        'retained_creator_or_contributor_disagreement',
        'matched_book',
        creator,
      ],
    ])('says why it cannot be chosen: %s', async (_name, outcome, reason, matchReason, line) => {
      const user = userEvent.setup()
      const http = contradictionHttp({ outcome, reasons: [reason] }, matchReason)
      renderRoute('/library?lens=all&preview=case-1&field=cover', http)
      const group = await screen.findByRole('radiogroup', {
        name: 'Which cover should this work use?',
      })
      const cards = within(group).getAllByRole('radio')
      expect(cards).toHaveLength(4)
      const [recommended, unconfirmedCard, matched, contradicting] = cards
      if (!recommended || !unconfirmedCard || !matched || !contradicting)
        throw new Error('the cover fixture has four cards')
      expect(contradicting.querySelector('strong')).toHaveTextContent(/^Contradicts this book$/u)
      expect(contradicting.querySelector('.choice-recommendation')).toHaveTextContent(
        new RegExp(`^${line}$`, 'u'),
      )
      expect(contradicting).not.toHaveTextContent('Match not confirmed')
      expect(contradicting).not.toHaveTextContent('Same book')
      expect(contradicting).not.toHaveTextContent('recording not confirmed')
      expect(contradicting).toBeDisabled()
      await user.click(contradicting)
      expect(http.recordDecision).not.toHaveBeenCalled()
      // The covers you can choose keep their own words.
      expect(unconfirmedCard.querySelector('strong')).toHaveTextContent(/^Match not confirmed$/u)
      expect(unconfirmedCard.querySelector('.choice-recommendation')).toBeNull()
      expect(unconfirmedCard).toBeEnabled()
      expect(matched.querySelector('strong')).toHaveTextContent(
        /^Same book · recording not confirmed$/u,
      )
      expect(matched.querySelector('.choice-recommendation')).toHaveTextContent(
        /^From the matched book, not a confirmed recording\.$/u,
      )
      expect(recommended.querySelector('strong')).toHaveTextContent(/^Same book$/u)
      expect(recommended.querySelector('.choice-recommendation')).toHaveTextContent(
        /^The clearest cover for this book\.$/u,
      )
    })
  })

  it.each([
    ['memory_bytes mismatch', 'profile contract requires memory_bytes=1073741824', 'unavailable'],
    ['process_limit mismatch', 'profile contract requires process_limit=32', 'unavailable'],
    ['reviewer failure', null, 'failed'],
    ['data policy refusal', null, 'failed', 'data_policy_refused'],
    ['image limit refusal', null, 'failed', 'image_limit_exceeded'],
    ['reviewer timeout', null, 'failed', 'timed_out'],
    ['reviewer refusal', null, 'failed', 'request_refused'],
    // Not sent while its service was out of credit (#2279).
    ['reviewer out of credit', null, 'unavailable', 'quota_exhausted'],
    ['reviewer at its spending limit', null, 'unavailable', 'spend_limit_reached'],
    // Not sent at the cover daily limit (#2773).
    ['cover daily limit', null, 'unavailable', 'daily_limit'],
    // Not sent while its service was paused for unconfirmed charges (ADR-0120).
    ['reviewer paused for unconfirmed charges', null, 'unavailable', 'unconfirmed_charges'],
  ] as const)(
    'keeps manual cover decisions usable for a %s',
    async (_state, reviewerUnavailableReason, reviewerStatus, reviewerFailureCode?) => {
      const user = userEvent.setup()
      const base = detail.fields[0]
      if (!base) throw new Error('cover fixture requires a field')
      const consideration = {
        id: `cover_consideration_${'u'.repeat(64)}`,
        choiceContexts: [
          {
            alternativeId: null,
            selection: 'current',
            evidence: [
              {
                source: 'Audiobookshelf record',
                role: 'local_presence',
                language: null,
                observation: 'Your current cover.',
              },
            ],
            limitations: ['Its image could not be previewed.'],
            rationale: 'Keep the retained local cover.',
            recommendation: 'no_recommendation',
            recommendationReason: '',
          },
          {
            alternativeId: `cover_transport_ref_${'a'.repeat(64)}`,
            selection: 'proposed',
            evidence: [],
            limitations: [],
            rationale: 'Selectable retained cover.',
            recommendation: 'no_recommendation',
            recommendationReason: '',
          },
        ],
        current: true,
        candidates: [
          {
            artifactId: `cover_${'a'.repeat(64)}`,
            candidateKind: 'candidate' as const,
            deterministicCitations: ['citation-a'],
            deterministicRank: 1,
            deterministicRankKey: [
              1,
              0,
              -960000,
              -800,
              -1200,
              1,
              `cover_transport_ref_${'a'.repeat(64)}`,
            ],
            height: 1200,
            identity: { outcome: 'verified_work_match' },
            incumbent: false,
            matchState: 'same_book' as const,
            observation: null,
            originalSha256: 'a'.repeat(64),
            ordinal: 1,
            previewSha256: 'a'.repeat(64),
            reference: `cover_transport_ref_${'a'.repeat(64)}`,
            selectable: true,
            manualEligible: true,
            sourceKinds: ['open_library' as const],
            state: 'acceptable',
            width: 800,
          },
        ],
        incumbent: {
          reference: `cover_transport_ref_${'b'.repeat(64)}`,
          state: 'unavailable' as const,
        },
        omissions: [],
        policy: null,
        policyPreferences: {
          avoidPromotionalText: false,
          avoidTieInBranding: false,
          preferMinimalComposition: false,
        },
        policyReference: `cover_policy_${'u'.repeat(64)}`,
        providerFetching: false,
        ready: true,
        reviewerAccessRevision: null,
        // A question held back by a paused service still names the service
        // that was to be asked (#2279).
        reviewerEngine:
          reviewerStatus === 'unavailable' && reviewerFailureCode ? 'openrouter' : null,
        reviewerModel: null,
        reviewerStatus,
        reviewerUnavailableReason,
        ...(reviewerFailureCode ? { reviewerFailureCode } : {}),
        targetFingerprint: 'fingerprint-cover',
      } as const
      const coverField = {
        ...base,
        destination: 'cover' as const,
        proposedValues: [{ kind: 'cover', value: `cover_${'a'.repeat(64)}` }],
        coverConsideration: consideration,
      }
      renderRoute('/library?lens=all&preview=case-1&field=cover', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [coverField],
        })),
      })

      const currentCover = await screen.findByRole('radio', {
        name: 'Keep current cover',
      })
      expect(currentCover).toBeVisible()
      expect(currentCover.closest('.library-cover-layout')?.firstElementChild).toBe(
        currentCover.closest('.cover-choice'),
      )
      // The review did not run, so the header says so once and no card repeats it (#1765).
      expect(screen.queryByText('No result for this cover')).toBeNull()
      expect(screen.queryByText('No issues flagged')).not.toBeInTheDocument()
      if (reviewerUnavailableReason === null) {
        expect(screen.queryByRole('button', { name: 'Retry cover review' })).toBeNull()
        expect(screen.queryByText(/Generate a new profile, replace the configured one/u)).toBeNull()
        const failureCopy = {
          data_policy_refused:
            /Change your privacy settings on OpenRouter, or choose another model in Settings → Reviewer\./u,
          image_limit_exceeded: /Choose another vision model in Settings → Reviewer\./u,
          timed_out: /Retry, or choose a faster model in Settings → Reviewer\./u,
          request_refused:
            /^The reviewer’s service refused the request\. Retry later, or choose another model in Settings → Reviewer\.$/u,
          quota_exhausted:
            /^The reviewer’s service is out of credit\. This comparison is asked for again once the service has credit\.$/u,
          spend_limit_reached:
            /^The reviewer’s service reached the spending limit set on your account\. This comparison is asked for again once the limit is raised or resets\.$/u,
          daily_limit:
            /^Mechanical Librarian reached its daily limit of cover comparisons\. This comparison is asked for again when the limit resets\.$/u,
          unconfirmed_charges:
            /^Mechanical Librarian paused OpenRouter, which did not confirm what its answers cost\. This comparison waits until the service is asked again\.$/u,
        } as const
        if (reviewerFailureCode) {
          // The remedy sits directly under the unavailable line it explains;
          // a pause line stands alone (ADR-0120).
          const detail =
            reviewerFailureCode === 'unconfirmed_charges'
              ? screen.getByText(failureCopy[reviewerFailureCode]).closest('p')
              : screen.getByText('Cover review is unavailable.').nextElementSibling
          if (reviewerFailureCode === 'unconfirmed_charges')
            expect(screen.queryByText('Cover review is unavailable.')).toBeNull()
          expect(detail).toHaveClass('reviewer-unavailable-detail')
          expect(detail).toHaveTextContent(failureCopy[reviewerFailureCode])
          // Its Settings → Reviewer path links to that section (#1765);
          // a pause for credit or a daily limit names none, as it retries by
          // itself.
          if (
            reviewerFailureCode === 'quota_exhausted' ||
            reviewerFailureCode === 'spend_limit_reached' ||
            reviewerFailureCode === 'daily_limit' ||
            reviewerFailureCode === 'unconfirmed_charges'
          )
            expect(within(detail as HTMLElement).queryByRole('link')).toBeNull()
          else
            expect(
              within(detail as HTMLElement).getByRole('link', { name: 'Settings → Reviewer' }),
            ).toHaveAttribute('href', '/settings?group=reviewer')
        } else expect(screen.queryByText(/The reviewer|No provider for this model/u)).toBeNull()
      } else {
        expect(
          screen.getByText(
            reviewerUnavailableReason === 'profile contract requires memory_bytes=1073741824'
              ? /must set memory_bytes to 1073741824/u
              : /must set process_limit to 32/u,
          ),
        ).toBeVisible()
        expect(screen.getByText(/Generate a new profile, replace the configured one/u)).toHaveClass(
          'reviewer-unavailable-detail',
        )
      }
      const evidence = screen.getByRole('button', { name: 'Evidence for Current cover' })
      await user.click(evidence)
      expect(
        screen.getByRole('button', { name: 'Hide evidence for Current cover' }),
      ).toHaveAttribute('aria-expanded', 'true')
      expect(
        screen.getByRole('button', { name: 'Hide evidence for Current cover' }),
      ).toHaveTextContent('Hide evidence')
      expect(screen.getByText('Already in the library')).toBeVisible()
      expect(screen.getByText('Its image could not be previewed.')).toBeVisible()
      expect(screen.getByRole('radio', { name: 'Keep current cover' })).toHaveAttribute(
        'aria-checked',
        'false',
      )
      // The figures beside the question are gone; the choices themselves remain.
      expect(screen.queryByText('Choices')).toBeNull()
      expect(screen.queryByText('Queue position')).toBeNull()
      expect(
        within(screen.getByRole('region', { name: 'Choose a cover' })).getAllByRole('radio'),
      ).toHaveLength(2)
      const compactTrack = currentCover.closest<HTMLElement>('.library-cover-layout')
      const alternativeCover = screen.getByRole('radio', { name: /Open Library cover/u })
      const alternativeChoice = alternativeCover.closest<HTMLElement>('.cover-choice')
      const compactCurrentChoice = currentCover.closest<HTMLElement>('.cover-choice')
      if (!compactTrack || !alternativeChoice || !compactCurrentChoice) {
        throw new Error('compact cover track is missing')
      }
      Object.defineProperty(compactTrack, 'scrollLeft', {
        configurable: true,
        value: 0,
        writable: true,
      })
      vi.spyOn(compactTrack, 'getBoundingClientRect').mockReturnValue({
        left: 0,
        right: 250,
        width: 250,
      } as DOMRect)
      vi.spyOn(alternativeChoice, 'getBoundingClientRect').mockReturnValue({
        left: 280,
        right: 450,
        width: 170,
      } as DOMRect)
      keyboardFocus(alternativeCover)
      keyboardFocus(currentCover)
      alternativeCover.focus()
      expect(compactTrack.scrollLeft).toBe(280)
      vi.spyOn(compactCurrentChoice, 'getBoundingClientRect').mockReturnValue({
        left: -80,
        right: 90,
        width: 170,
      } as DOMRect)
      currentCover.focus()
      expect(compactTrack.scrollLeft).toBe(200)

      cleanup()
      const acceptOnlyHttp = {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [{ ...coverField, decisionActions: ['accept' as const] }],
        })),
      }
      renderRoute('/library?lens=all&preview=case-1&field=cover', acceptOnlyHttp)
      expect(await screen.findByRole('radio', { name: 'Keep current cover' })).toBeDisabled()
      expect(screen.getByRole('radio', { name: /Open Library cover/u })).toBeEnabled()
      await user.click(screen.getByRole('button', { name: /Evidence for Current cover/u }))
      expect(screen.queryByRole('radio', { name: 'Choose Current cover' })).not.toBeInTheDocument()
      expect(acceptOnlyHttp.recordDecision).not.toHaveBeenCalled()
      if (reviewerStatus === 'failed') {
        for (const capability of [
          'configured',
          'null',
          'unconfigured',
          'changed-engine',
          'lab',
          'lab-without-key',
        ] as const) {
          cleanup()
          const access: ReviewerAccessView = {
            schema_version: 'reviewer-access-view-v8',
            taste_mapping: null,
            taste_metadata: null,
            taste_daily_requests: 8,
            taste_recommendations: ['anthropic/claude-sonnet-5.5'],
            judge_mapping: null,
            judge_metadata: null,
            judge_daily_requests: 5_000,
            cover_daily_requests: 5_000,
            description_daily_requests: 5_000,
            judge_recommendations: ['openai/gpt-6-luna'],
            cover_metadata: null,
            cost_evidence: {
              models: [],
            },
            revision: 9,
            mapping:
              capability === 'null' || capability.startsWith('lab')
                ? null
                : { engine: 'openrouter', model: 'synthetic/model' },
            description_mapping: null,
            description_metadata: null,
            description: null,
            openrouter_key_configured: capability === 'configured',
            openrouter: {
              engine: 'openrouter',
              state: capability === 'configured' ? 'configured' : 'unconfigured',
              reason: null,
              model: capability === 'configured' ? 'synthetic/model' : null,
              tier: null,
            },
            recommendations: [],
            candidates: [],
            free_tier_caveat: '',
            data_use_caveat: '',
          }
          const capabilityHttp = {
            ...createHttp(),
            getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
              ...detail,
              fields: [coverField],
            })),
            getReviewerAccess: vi.fn(async () => access),
            // A lab cover reviewer counts while its key is saved (ADR-0109).
            getReviewerLabAccess: vi.fn<ReviewHttp['getReviewerLabAccess']>(async () => ({
              ...(labsWire.body as ReviewerLabAccessView),
              revision: 9,
              keys_configured: {
                anthropic: capability === 'lab',
                openai: false,
                openrouter: false,
              },
              mappings: {
                cover_observation: capability.startsWith('lab')
                  ? { engine: 'anthropic', family: 'claude_sonnet' }
                  : null,
                description_rewrite: null,
                cover_taste_build: null,
                cover_taste_judge: null,
              },
            })),
            retryCoverConsideration: vi.fn<ReviewHttp['retryCoverConsideration']>(async () => {
              throw new ApiError(409, 'stale_cover')
            }),
          }
          renderRoute('/library?lens=all&preview=case-1&field=cover', capabilityHttp)
          await screen.findByRole('radio', { name: /Open Library cover/u })
          await waitFor(() => expect(capabilityHttp.getReviewerAccess).toHaveBeenCalledOnce())
          if (capability === 'configured' || capability === 'lab') {
            await user.click(await screen.findByRole('button', { name: 'Retry cover review' }))
            expect(await screen.findByText(/The cover review could not be retried/u)).toBeVisible()
            expect(capabilityHttp.retryCoverConsideration).toHaveBeenCalledOnce()
          } else {
            expect(screen.queryByRole('button', { name: 'Retry cover review' })).toBeNull()
            expect(capabilityHttp.retryCoverConsideration).not.toHaveBeenCalled()
          }
          expect(capabilityHttp.recordDecision).not.toHaveBeenCalled()
        }
      }
    },
  )

  // A current cover Mechanical Librarian could not read is still the owner's
  // to keep: a transient read, a 404 and refused bytes each record the keep
  // and show it as their choice (#1865).
  it.each([
    ['a transient read', { outcome: 'keep' as const, reason: null }, []],
    [
      'a missing image',
      { outcome: 'suggest' as const, reason: 'unreadable' as const },
      [{ reason: 'source_absent' }],
    ],
    [
      'refused bytes',
      { outcome: 'suggest' as const, reason: 'unreadable' as const },
      [{ reason: 'source_decode_failed', original_digest: 'd'.repeat(64) }],
    ],
  ])('records a keep of an unread current cover after %s', async (_case, stage, omissions) => {
    const user = userEvent.setup()
    const base = detail.fields[0]
    if (!base) throw new Error('cover fixture requires a field')
    const reference = `cover_transport_ref_${'a'.repeat(64)}`
    const coverField = {
      ...base,
      destination: 'cover' as const,
      proposalId: 'proposal-cover',
      targetFingerprint: 'fingerprint-cover',
      proposedValues: [{ kind: 'cover' as const, value: `cover_${'a'.repeat(64)}` }],
      coverConsideration: {
        id: `cover_consideration_${'k'.repeat(64)}`,
        choiceContexts: [],
        current: true,
        candidates: [
          {
            artifactId: `cover_${'a'.repeat(64)}`,
            candidateKind: 'candidate' as const,
            deterministicCitations: ['citation-a'],
            deterministicRank: 1,
            deterministicRankKey: [1, 0, -960000, -800, -1200, 1, reference],
            height: 1200,
            identity: { outcome: 'verified_work_match' },
            incumbent: false,
            matchState: 'same_book' as const,
            observation: null,
            originalSha256: 'a'.repeat(64),
            ordinal: 1,
            previewSha256: 'a'.repeat(64),
            reference,
            selectable: true,
            manualEligible: true,
            sourceKinds: ['open_library' as const],
            state: 'acceptable' as const,
            width: 800,
          },
        ],
        incumbent: { reference: null, state: 'unavailable' as const },
        omissions,
        policy: null,
        stage: { language: null, ...stage },
        policyPreferences: {
          avoidPromotionalText: false,
          avoidTieInBranding: false,
          preferMinimalComposition: false,
        },
        policyReference: `cover_policy_${'k'.repeat(64)}`,
        providerFetching: false,
        ready: true,
        reviewerAccessRevision: null,
        reviewerEngine: null,
        reviewerModel: null,
        reviewerStatus: 'unavailable' as const,
        reviewerUnavailableReason: null,
        targetFingerprint: 'fingerprint-cover',
      },
    }
    const decision = {
      actor: 'owner' as const,
      application: 'apply' as const,
      application_reason: null,
      decision_id: 'decision-cover',
      destination: 'cover' as const,
      occurred_at: 1,
      outcome: 'keep_current' as const,
      proposal_id: coverField.proposalId,
      review_case_id: 'case-1',
      selected_value: null,
      target_fingerprint: coverField.targetFingerprint,
    }
    let current: CaseDetailView = { ...detail, fields: [coverField] }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      recordDecision: vi.fn<ReviewHttp['recordDecision']>(async () => {
        current = {
          ...detail,
          fields: [{ ...coverField, needsAttention: false, humanDecision: decision }],
        }
        return {
          ...decision,
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
        }
      }),
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)

    const keep = await screen.findByRole('radio', { name: 'Keep current cover' })
    expect(keep).toBeEnabled()
    await user.click(keep)
    await waitFor(() => expect(http.recordDecision).toHaveBeenCalledOnce())
    expect(vi.mocked(http.recordDecision).mock.calls[0]?.[1]).toMatchObject({
      destination: 'cover',
      outcome: 'keep_current',
      selectedValue: null,
    })
    // The recorded keep is the field's decision; opened again, the card
    // shows it as the owner's choice.
    expect(await screen.findByText(/Current value kept/u)).toBeVisible()
    cleanup()
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)
    const kept = await screen.findByRole('radio', { name: 'Keep current cover' })
    expect(kept).toHaveTextContent('Your choice')
    expect(kept).toHaveAttribute('aria-checked', 'true')
  })

  it('closes cached cover evidence after client-side A to B to A work navigation', async () => {
    const user = userEvent.setup()
    const baseField = detail.fields[0]
    const baseWork = library.works[0]
    if (!baseField || !baseWork) throw new Error('cover reset fixture requires a work and field')
    const cover = (id: string): CaseDetailView => ({
      ...detail,
      id,
      fields: [
        {
          ...baseField,
          destination: 'cover' as const,
          proposedValues: [{ kind: 'cover', value: 'cover-alt' }],
          coverConsideration: {
            id: `consideration-${id}`,
            current: true,
            candidates: [
              {
                artifactId: 'cover-current',
                candidateKind: 'candidate' as const,
                deterministicCitations: ['citation-current'],
                deterministicRank: null,
                deterministicRankKey: [1, 0, -10000, -100, -100, 0, 'current'],
                height: 100,
                identity: { outcome: 'verified_work_match' },
                incumbent: true,
                matchState: 'same_book',
                observation: null,
                originalSha256: 'a'.repeat(64),
                ordinal: 0,
                previewSha256: 'b'.repeat(64),
                reference: 'current',
                selectable: false,
                manualEligible: false,
                sourceKinds: [],
                state: 'available',
                width: 100,
              },
              {
                artifactId: 'cover-alt',
                candidateKind: 'candidate' as const,
                deterministicCitations: ['citation-alternative'],
                deterministicRank: 1,
                deterministicRankKey: [1, 0, -10000, -100, -100, 1, 'alternative'],
                height: 100,
                identity: { outcome: 'verified_work_match' },
                incumbent: false,
                matchState: 'same_book',
                observation: null,
                originalSha256: 'c'.repeat(64),
                ordinal: 1,
                previewSha256: 'd'.repeat(64),
                reference: 'alternative',
                selectable: true,
                manualEligible: true,
                sourceKinds: [],
                state: 'available',
                width: 100,
              },
            ],
            choiceContexts: [
              {
                alternativeId: null,
                selection: 'current',
                evidence: [
                  {
                    source: 'Audiobookshelf record',
                    role: 'local_presence',
                    language: null,
                    observation: 'Local cover retained.',
                  },
                ],
                limitations: [],
                rationale: 'Current cover.',
                recommendation: 'no_recommendation',
                recommendationReason: 'No recommendation.',
              },
              {
                alternativeId: 'alternative',
                selection: 'proposed',
                evidence: [],
                limitations: [],
                rationale: 'Alternative cover.',
                recommendation: 'no_recommendation',
                recommendationReason: 'No recommendation.',
              },
            ],
            incumbent: { reference: 'current', state: 'available' },
            omissions: [],
            policy: {
              status: 'abstained',
              recommended_candidate_reference: null,
              acceptable_candidate_references: [],
            },
            policyPreferences: {
              avoidPromotionalText: false,
              avoidTieInBranding: false,
              preferMinimalComposition: false,
            },
            policyReference: 'policy',
            providerFetching: false,
            ready: true,
            reviewerAccessRevision: null,
            reviewerEngine: null,
            reviewerModel: null,
            reviewerStatus: 'completed',
            reviewerUnavailableReason: null,
            targetFingerprint: 'fingerprint',
          },
        },
      ],
    })
    const twoWorks: LibraryView = {
      ...library,
      works: [
        { ...baseWork, title: 'Work A' },
        { ...baseWork, id: 'case-2', reviewCaseId: 'case-2', title: 'Work B' },
      ],
    }
    const http = {
      ...createHttp(),
      getLibrary: vi.fn(async () => twoWorks),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) => cover(id)),
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)
    const evidence = await screen.findByRole('button', { name: 'Evidence for Current cover' })
    await user.click(evidence)
    expect(screen.getByLabelText('Current cover evidence')).toBeVisible()
    await user.click(screen.getByRole('button', { name: /^Work B\./u }))
    await screen.findByRole('button', { name: 'Evidence for Current cover' })
    expect(screen.queryByLabelText('Current cover evidence')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /^Work A\./u }))
    await screen.findByRole('button', { name: 'Evidence for Current cover' })
    expect(screen.queryByLabelText('Current cover evidence')).not.toBeInTheDocument()
    expect(http.recordDecision).not.toHaveBeenCalled()
  })

  it('prepares a missing cover comparison inside the Library workflow', async () => {
    const user = userEvent.setup()
    const base = detail.fields[0]
    if (!base) throw new Error('cover fixture requires a field')
    const consideration = {
      id: `cover_consideration_${'p'.repeat(64)}`,
      current: true,
      choiceContexts: [
        {
          alternativeId: null,
          selection: 'current',
          evidence: [],
          limitations: [],
          rationale: 'Keep the local cover.',
          recommendation: 'no_recommendation',
          recommendationReason: '',
        },
        {
          alternativeId: `cover_transport_ref_${'a'.repeat(64)}`,
          selection: 'proposed',
          evidence: [],
          limitations: [],
          rationale: 'Selectable retained cover.',
          recommendation: 'no_recommendation',
          recommendationReason: '',
        },
      ],
      candidates: [
        {
          artifactId: `cover_${'a'.repeat(64)}`,
          candidateKind: 'candidate' as const,
          deterministicCitations: ['citation-a'],
          deterministicRank: 1,
          deterministicRankKey: [
            1,
            0,
            -960000,
            -800,
            -1200,
            1,
            `cover_transport_ref_${'a'.repeat(64)}`,
          ],
          height: 1200,
          identity: { outcome: 'verified_work_match' },
          incumbent: false,
          matchState: 'same_book' as const,
          observation: null,
          originalSha256: 'a'.repeat(64),
          ordinal: 1,
          previewSha256: 'a'.repeat(64),
          reference: `cover_transport_ref_${'a'.repeat(64)}`,
          selectable: true,
          manualEligible: true,
          sourceKinds: ['open_library' as const],
          state: 'acceptable',
          width: 800,
        },
      ],
      incumbent: {
        reference: `cover_transport_ref_${'b'.repeat(64)}`,
        state: 'unavailable' as const,
      },
      omissions: [],
      policy: null,
      policyPreferences: {
        avoidPromotionalText: false,
        avoidTieInBranding: false,
        preferMinimalComposition: false,
      },
      policyReference: `cover_policy_${'p'.repeat(64)}`,
      providerFetching: false,
      ready: true,
      reviewerAccessRevision: null,
      reviewerEngine: null,
      reviewerModel: null,
      reviewerStatus: 'completed',
      reviewerUnavailableReason: null,
      targetFingerprint: 'fingerprint-cover',
    } as const
    const absent: CaseDetailView['fields'][number] = {
      ...base,
      destination: 'cover' as const,
      proposedValues: [{ kind: 'cover', value: `cover_${'a'.repeat(64)}` }],
      coverConsideration: null,
    }
    const prepared: CaseDetailView['fields'][number] = {
      ...absent,
      coverConsideration: consideration,
    }
    let field: CaseDetailView['fields'][number] = absent
    let preparationAttempts = 0
    const retryCoverConsideration = vi.fn(async () => {
      preparationAttempts += 1
      if (preparationAttempts === 1) throw new Error('temporary preparation failure')
      field = prepared
      return consideration
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [field],
      })),
      retryCoverConsideration,
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)

    const prepare = await screen.findByRole('button', { name: 'Prepare cover comparison' })
    // Before preparation there is no cover to choose among.
    expect(screen.queryByRole('region', { name: 'Choose a cover' })).toBeNull()
    expect(screen.queryAllByRole('radio')).toHaveLength(0)
    await user.click(prepare)
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The cover comparison could not be prepared. Nothing was changed.',
    )
    expect(prepare).toBeEnabled()
    await waitFor(() => expect(http.getAttention).toHaveBeenCalled())
    const libraryReads = vi.mocked(http.getLibrary).mock.calls.length
    const attentionReads = vi.mocked(http.getAttention).mock.calls.length
    await user.click(prepare)
    await waitFor(() => expect(retryCoverConsideration).toHaveBeenCalledTimes(2))
    expect(retryCoverConsideration).toHaveBeenLastCalledWith('case-1')
    expect(await screen.findByLabelText('Choose a cover')).toBeVisible()
    expect(
      within(screen.getByRole('region', { name: 'Choose a cover' })).getAllByRole('radio'),
    ).toHaveLength(2)
    // A prepared comparison can change what the work asks, so Library and
    // Attention counts are read again, as after a decision (#1866).
    await waitFor(() => {
      expect(vi.mocked(http.getLibrary).mock.calls.length).toBeGreaterThan(libraryReads)
      expect(vi.mocked(http.getAttention).mock.calls.length).toBeGreaterThan(attentionReads)
    })
  })

  it('offers to prepare a comparison for a kept cover that asks for nothing', async () => {
    const base = detail.fields[0]
    if (!base) throw new Error('cover fixture requires a field')
    const kept: CaseDetailView['fields'][number] = {
      ...base,
      destination: 'cover' as const,
      proposedValues: [{ kind: 'cover', value: `cover_${'a'.repeat(64)}` }],
      coverConsideration: null,
      classification: 'owner_choosable',
      classificationCause: 'owner_choosable',
      classificationReason:
        'Your current cover is kept, so there is nothing to decide. You can still choose another cover.',
      needsAttention: false,
      decisionActions: [],
      editable: false,
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [kept],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)

    expect(await screen.findByRole('button', { name: 'Prepare cover comparison' })).toBeEnabled()
  })

  const retryableCover = (
    reviewerStatus: 'completed' | 'failed',
  ): NonNullable<CaseDetailView['fields'][number]['coverConsideration']> => ({
    id: `cover_consideration_${'r'.repeat(64)}`,
    current: true,
    choiceContexts: [
      {
        alternativeId: null,
        selection: 'current',
        evidence: [],
        limitations: [],
        rationale: 'Keep the local cover.',
        recommendation: 'no_recommendation',
        recommendationReason: '',
      },
      {
        alternativeId: `cover_transport_ref_${'a'.repeat(64)}`,
        selection: 'proposed',
        evidence: [],
        limitations: [],
        rationale: 'Selectable retained cover.',
        recommendation: 'no_recommendation',
        recommendationReason: '',
      },
    ],
    candidates: [
      {
        artifactId: `cover_${'a'.repeat(64)}`,
        candidateKind: 'candidate' as const,
        deterministicCitations: ['citation-a'],
        deterministicRank: 1,
        deterministicRankKey: [
          1,
          0,
          -960000,
          -800,
          -1200,
          1,
          `cover_transport_ref_${'a'.repeat(64)}`,
        ],
        height: 1200,
        identity: { outcome: 'verified_work_match' },
        incumbent: false,
        matchState: 'same_book',
        observation: null,
        originalSha256: 'a'.repeat(64),
        ordinal: 1,
        previewSha256: 'a'.repeat(64),
        reference: `cover_transport_ref_${'a'.repeat(64)}`,
        selectable: true,
        manualEligible: true,
        sourceKinds: ['open_library'],
        state: 'acceptable',
        width: 800,
      },
    ],
    incumbent: { reference: `cover_transport_ref_${'b'.repeat(64)}`, state: 'unavailable' },
    omissions: [],
    policy: null,
    policyPreferences: {
      avoidPromotionalText: false,
      avoidTieInBranding: false,
      preferMinimalComposition: false,
    },
    policyReference: `cover_policy_${'r'.repeat(64)}`,
    providerFetching: false,
    ready: true,
    reviewerAccessRevision: null,
    reviewerEngine: null,
    reviewerModel: null,
    reviewerStatus,
    reviewerUnavailableReason: null,
    targetFingerprint: 'fingerprint-cover',
  })

  it.each([
    {
      who: 'your choice, with no comparison',
      automatic: false,
      comparison: null,
      reason: 'You decided this field. You can change it once a cover comparison is ready.',
    },
    {
      who: 'your choice, with an earlier comparison',
      automatic: false,
      comparison: 'earlier',
      reason: 'You decided this field. You can change it once a cover comparison is ready.',
    },
    {
      who: 'an automatic change, with no comparison',
      automatic: true,
      comparison: null,
      reason: 'Automatic’s change was written and checked. It cannot be changed here.',
    },
    {
      who: 'an automatic change, with an earlier comparison',
      automatic: true,
      comparison: 'earlier',
      reason: 'Automatic’s change was written and checked. It cannot be changed here.',
    },
  ])('says why a decided cover is closed: $who', async ({ automatic, comparison, reason }) => {
    const base = detail.fields[0]
    if (!base) throw new Error('cover fixture requires a field')
    const decision = {
      destination: 'cover' as const,
      occurred_at: 1,
      proposal_id: base.proposalId,
      review_case_id: 'case-1',
      target_fingerprint: base.targetFingerprint,
      selected_value: { kind: 'cover', value: `cover_${'a'.repeat(64)}` },
    }
    const decided: CaseDetailView['fields'][number] = {
      ...base,
      destination: 'cover' as const,
      proposedValues: [{ kind: 'cover', value: `cover_${'a'.repeat(64)}` }],
      coverConsideration:
        comparison === null ? null : { ...retryableCover('completed'), current: false },
      classification: automatic ? 'automatic_recorded' : 'human_recorded',
      classificationCause: automatic ? 'automatic_decided' : 'human_decided',
      classificationReason: reason,
      needsAttention: false,
      decisionActions: [],
      editable: false,
      humanDecision: automatic
        ? null
        : {
            ...decision,
            actor: 'owner' as const,
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'recorded-cover',
            outcome: 'accept' as const,
          },
      automaticDecision: automatic
        ? {
            ...decision,
            candidate_id: 'cover-candidate',
            decision_id: 'automatic-cover',
            outcome: 'candidate' as const,
            supersedes_decision_id: null,
          }
        : null,
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [decided],
      })),
    })

    expect(await screen.findByText(reason)).toBeVisible()
    expect(screen.queryByText('No cover comparison is ready.')).toBeNull()
  })

  it.each([
    [
      new ApiError(500, 'invalid_error_response'),
      'No answer came back. Check whether the cover review restarted before retrying it.',
    ],
    // An answer the browser cannot read is as unconfirmed as a lost one (#1688).
    [
      new UncertainMutationError({
        operation: 'POST /api/v1/review-cases/{review_case_id}/cover-considerations/retry',
        responseStatus: 200,
        reason: 'required',
        at: '/ready',
      }),
      'No answer came back. Check whether the cover review restarted before retrying it.',
    ],
    [
      new ApiError(503, 'persistence'),
      'No answer came back. Check whether the cover review restarted before retrying it.',
    ],
    [
      new ApiError(409, 'stale_cover'),
      'The cover review could not be retried. Nothing was changed.',
    ],
  ])('reports a cover advisory retry failing with %s', async (failure, copy) => {
    const base = detail.fields[0]
    if (!base) throw new Error('cover fixture requires a field')
    const access: ReviewerAccessView = {
      schema_version: 'reviewer-access-view-v8',
      taste_mapping: null,
      taste_metadata: null,
      taste_daily_requests: 8,
      taste_recommendations: ['anthropic/claude-sonnet-5.5'],
      judge_mapping: null,
      judge_metadata: null,
      judge_daily_requests: 5_000,
      cover_daily_requests: 5_000,
      description_daily_requests: 5_000,
      judge_recommendations: ['openai/gpt-6-luna'],
      cover_metadata: null,
      cost_evidence: { models: [] },
      revision: 9,
      mapping: { engine: 'openrouter', model: 'synthetic/model' },
      description_mapping: null,
      description_metadata: null,
      description: null,
      openrouter_key_configured: true,
      openrouter: {
        engine: 'openrouter',
        state: 'configured',
        reason: null,
        model: 'synthetic/model',
        tier: null,
      },
      recommendations: [],
      candidates: [],
      free_tier_caveat: '',
      data_use_caveat: '',
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          {
            ...base,
            destination: 'cover' as const,
            proposedValues: [{ kind: 'cover', value: `cover_${'a'.repeat(64)}` }],
            coverConsideration: retryableCover('failed'),
          },
        ],
      })),
      getReviewerAccess: vi.fn(async () => access),
      retryCoverConsideration: vi.fn<ReviewHttp['retryCoverConsideration']>(async () => {
        throw failure
      }),
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)
    await userEvent.setup().click(await screen.findByRole('button', { name: 'Retry cover review' }))

    expect(await screen.findByRole('alert')).toHaveTextContent(copy)
    await waitFor(() => expect(vi.mocked(http.getCaseDetail).mock.calls.length).toBeGreaterThan(1))
    // A reload that keeps the consideration keeps the alert on screen.
    expect(screen.getByRole('alert')).toHaveTextContent(copy)
    expect(http.retryCoverConsideration).toHaveBeenCalledOnce()
    expect(http.recordDecision).not.toHaveBeenCalled()
  })

  it.each([
    [
      new ApiError(500, 'invalid_error_response'),
      'No answer came back. Check whether the cover comparison was prepared before preparing it again.',
    ],
    [
      new UncertainMutationError({
        operation: 'POST /api/v1/review-cases/{review_case_id}/cover-considerations/retry',
        responseStatus: 200,
        reason: 'invariant',
        at: 'misaligned_cover_candidates',
      }),
      'No answer came back. Check whether the cover comparison was prepared before preparing it again.',
    ],
    [
      new ApiError(409, 'stale'),
      'The cover comparison could not be prepared. Nothing was changed.',
    ],
  ])('reports preparing a cover comparison failing with %s', async (failure, copy) => {
    const base = detail.fields[0]
    if (!base) throw new Error('cover fixture requires a field')
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          {
            ...base,
            destination: 'cover' as const,
            proposedValues: [{ kind: 'cover', value: `cover_${'a'.repeat(64)}` }],
            coverConsideration: null,
          },
        ],
      })),
      retryCoverConsideration: vi.fn<ReviewHttp['retryCoverConsideration']>(async () => {
        throw failure
      }),
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)
    await userEvent
      .setup()
      .click(await screen.findByRole('button', { name: 'Prepare cover comparison' }))

    expect(await screen.findByRole('alert')).toHaveTextContent(copy)
    await waitFor(() => expect(vi.mocked(http.getCaseDetail).mock.calls.length).toBeGreaterThan(1))
    expect(screen.getByRole('alert')).toHaveTextContent(copy)
    expect(http.retryCoverConsideration).toHaveBeenCalledOnce()
  })

  // A retry-capable reviewer for the #1595 cover alert tests below.
  const retryAccess: ReviewerAccessView = {
    schema_version: 'reviewer-access-view-v8',
    taste_mapping: null,
    taste_metadata: null,
    taste_daily_requests: 8,
    taste_recommendations: ['anthropic/claude-sonnet-5.5'],
    judge_mapping: null,
    judge_metadata: null,
    judge_daily_requests: 5_000,
    cover_daily_requests: 5_000,
    description_daily_requests: 5_000,
    judge_recommendations: ['openai/gpt-6-luna'],
    cover_metadata: null,
    cost_evidence: { models: [] },
    revision: 9,
    mapping: { engine: 'openrouter', model: 'synthetic/model' },
    description_mapping: null,
    description_metadata: null,
    description: null,
    openrouter_key_configured: true,
    openrouter: {
      engine: 'openrouter',
      state: 'configured',
      reason: null,
      model: 'synthetic/model',
      tier: null,
    },
    recommendations: [],
    candidates: [],
    free_tier_caveat: '',
    data_use_caveat: '',
  }
  const reloadedCover = (
    letter: string,
    rationale: string,
    reviewerStatus: 'completed' | 'failed' = 'failed',
  ): NonNullable<CaseDetailView['fields'][number]['coverConsideration']> => {
    const cover = retryableCover(reviewerStatus)
    const [current, proposed] = cover.choiceContexts
    if (!current || !proposed) throw new Error('cover fixture requires two contexts')
    return {
      ...cover,
      id: `cover_consideration_${letter.repeat(64)}`,
      choiceContexts: [current, { ...proposed, rationale }],
    }
  }
  const coverField = (
    coverConsideration: ReturnType<typeof retryableCover> | null,
  ): CaseDetailView['fields'][number] => {
    const base = detail.fields[0]
    if (!base) throw new Error('cover fixture requires a field')
    return {
      ...base,
      destination: 'cover' as const,
      proposedValues: [{ kind: 'cover', value: `cover_${'a'.repeat(64)}` }],
      coverConsideration,
    }
  }

  // A review that did not run is said once in the header; a card says only
  // that a completed review has no result for it (#1765 L8, Q2).
  it.each(['unavailable', 'failed', 'completed'] as const)(
    'shows a card without visual checks only when a %s review completed without it',
    async (reviewerStatus) => {
      renderRoute('/library?lens=all&preview=case-1&field=cover', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [coverField({ ...retryableCover('completed'), reviewerStatus })],
        })),
      })
      const comparison = await screen.findByLabelText('Choose a cover')
      await within(comparison).findByRole('radio', { name: /Open Library cover/u })
      if (reviewerStatus === 'completed') {
        expect(within(comparison).getByText('Cover review complete')).toBeVisible()
        expect(within(comparison).getByText('No result for this cover')).toBeVisible()
      } else {
        // This fixture names no reviewer, so an unavailable review was never
        // asked for and reads as a manual comparison (#2320).
        expect(
          within(comparison).getByText(
            reviewerStatus === 'failed'
              ? 'Cover review is unavailable.'
              : 'Manual cover comparison',
          ),
        ).toBeVisible()
        expect(within(comparison).queryByText('No result for this cover')).toBeNull()
      }
    },
  )

  // The taste judge's suggestion shows in the Works canvas as in Covers (#1372 PR 4b).
  it('shows the suggestion box below the cards in the Works canvas', async () => {
    renderRoute('/library?lens=all&preview=case-1&field=cover', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          {
            ...coverField(retryableCover('completed')),
            coverTasteSuggestion: {
              verdict_id: `taste_verdict_${'a'.repeat(32)}`,
              version: 2,
              version_in_use: 2,
              candidate_reference: `cover_transport_ref_${'a'.repeat(64)}`,
              strength: 'likely',
              rules: [{ number: 1, section: 'drawn_to', text: 'Prefer drawn covers.' }],
            },
          },
        ],
      })),
    })
    const comparison = await screen.findByLabelText('Choose a cover')
    const card = await within(comparison).findByRole('radio', { name: /Open Library cover/u })
    expect(card).toHaveTextContent('Suggested')
    expect(within(comparison).getByText('Switch suggested')).toBeVisible()
    const box = within(comparison).getByRole('complementary', { name: 'Suggested because' })
    expect(card.compareDocumentPosition(box) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(within(box).getByText('Likely')).toBeVisible()
    expect(within(box).getByRole('list', { name: 'What you’re drawn to' })).toBeVisible()
    expect(within(box).getByRole('listitem')).toHaveTextContent('1Prefer drawn covers.')
  })

  it.each([
    [
      'retry',
      new ApiError(500, 'invalid_error_response'),
      'No answer came back. Check whether the cover review restarted before retrying it.',
    ],
    [
      'retry',
      new ApiError(503, 'persistence'),
      'No answer came back. Check whether the cover review restarted before retrying it.',
    ],
    [
      'retry',
      new ApiError(409, 'stale_cover'),
      'The cover review could not be retried. Nothing was changed.',
    ],
    [
      'prepare',
      new ApiError(500, 'invalid_error_response'),
      'No answer came back. Check whether the cover comparison was prepared before preparing it again.',
    ],
  ] as const)(
    'keeps a failed cover %s alert when the reload brings a new consideration (%s)',
    async (action, failure, copy) => {
      let reloaded = false
      const http: ReviewHttp = {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [
            coverField(
              reloaded
                ? reloadedCover('s', 'Reloaded retained cover.', 'completed')
                : action === 'retry'
                  ? reloadedCover('r', 'Selectable retained cover.')
                  : null,
            ),
          ],
        })),
        getReviewerAccess: vi.fn(async () => retryAccess),
        retryCoverConsideration: vi.fn<ReviewHttp['retryCoverConsideration']>(async () => {
          reloaded = true
          throw failure
        }),
      }
      renderRoute('/library?lens=all&preview=case-1&field=cover', http)
      await userEvent.setup().click(
        await screen.findByRole('button', {
          name: action === 'retry' ? 'Retry cover review' : 'Prepare cover comparison',
        }),
      )

      // The reload remounts the comparison with the new consideration.
      expect(await screen.findByText('Reloaded retained cover.')).toBeInTheDocument()
      expect(screen.getByLabelText('Choose a cover')).toBeVisible()
      expect(screen.getAllByRole('alert')).toHaveLength(1)
      expect(screen.getByRole('alert')).toHaveTextContent(copy)
      expect(http.retryCoverConsideration).toHaveBeenCalledOnce()
      expect(http.recordDecision).not.toHaveBeenCalled()
    },
  )

  // A comparison refused for credit, or at the daily limit, is asked again by
  // itself, as its reason says, so it offers no retry; keyboard order runs on
  // past where the control stood. Every other failure keeps it (#2279, #2773).
  it.each([
    ['unavailable', 'quota_exhausted', false],
    ['unavailable', 'daily_limit', false],
    ['unavailable', 'unconfirmed_charges', false],
    ['failed', 'spend_limit_reached', false],
    ['failed', 'timed_out', true],
    ['failed', 'request_refused', true],
  ] as const)(
    'offers a visual review retry for a %s comparison (%s): %s',
    async (reviewerStatus, reviewerFailureCode, offered) => {
      const user = userEvent.setup()
      const http: ReviewHttp = {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [
            coverField({
              ...retryableCover('failed'),
              reviewerEngine: 'openrouter',
              reviewerStatus,
              reviewerFailureCode,
            }),
          ],
        })),
        getReviewerAccess: vi.fn(async () => retryAccess),
      }
      renderRoute('/library?lens=all&preview=case-1&field=cover', http)
      // A pause line says why on its own (ADR-0120).
      expect(
        await screen.findByText(
          reviewerFailureCode === 'unconfirmed_charges'
            ? /did not confirm what its answers cost/u
            : 'Cover review is unavailable.',
        ),
      ).toBeVisible()
      await waitFor(() => expect(http.getReviewerAccess).toHaveBeenCalled())
      const covers = screen.getByRole('link', { name: 'Covers' })
      covers.focus()
      await user.tab()
      if (offered) {
        const retry = await screen.findByRole('button', { name: 'Retry cover review' })
        expect(retry).toHaveFocus()
      } else {
        expect(screen.queryByRole('button', { name: 'Retry cover review' })).toBeNull()
        // Focus moves on into the comparison, not to the page.
        expect(document.activeElement).not.toBe(document.body)
        expect(screen.getByLabelText('Choose a cover')).toContainElement(
          document.activeElement as HTMLElement,
        )
      }
    },
  )

  it('restores a failed cover retry alert after a failed reload recovers', async () => {
    const user = userEvent.setup()
    let detailFails = false
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
        if (detailFails) throw new Error('case detail unavailable')
        return { ...detail, fields: [coverField(retryableCover('failed'))] }
      }),
      getReviewerAccess: vi.fn(async () => retryAccess),
      retryCoverConsideration: vi.fn<ReviewHttp['retryCoverConsideration']>(async () => {
        detailFails = true
        throw new ApiError(500, 'invalid_error_response')
      }),
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)
    await user.click(await screen.findByRole('button', { name: 'Retry cover review' }))

    expect(await screen.findByText(/Selected work could not be loaded\./u)).toBeVisible()
    expect(
      screen.queryByText(/No answer came back. Check whether the cover review restarted/u),
    ).toBeNull()
    detailFails = false
    await user.click(screen.getByRole('button', { name: 'Try again' }))

    expect(await screen.findByRole('button', { name: 'Retry cover review' })).toBeVisible()
    expect(screen.getAllByRole('alert')).toHaveLength(1)
    expect(screen.getByRole('alert')).toHaveTextContent(
      'No answer came back. Check whether the cover review restarted before retrying it.',
    )
    expect(http.retryCoverConsideration).toHaveBeenCalledOnce()
    expect(http.recordDecision).not.toHaveBeenCalled()
  })

  it('clears a failed cover retry alert while the next retry is pending', async () => {
    const user = userEvent.setup()
    let settle: (() => void) | undefined
    const retryCoverConsideration = vi
      .fn<ReviewHttp['retryCoverConsideration']>()
      .mockRejectedValueOnce(new ApiError(500, 'invalid_error_response'))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            settle = () => resolve(retryableCover('failed'))
          }),
      )
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [coverField(retryableCover('failed'))],
      })),
      getReviewerAccess: vi.fn(async () => retryAccess),
      retryCoverConsideration,
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)
    const retry = await screen.findByRole('button', { name: 'Retry cover review' })
    await user.click(retry)
    expect(await screen.findByRole('alert')).toHaveTextContent(
      /No answer came back. Check whether the cover review restarted/u,
    )
    await waitFor(() => expect(vi.mocked(http.getCaseDetail).mock.calls.length).toBeGreaterThan(1))

    await user.click(screen.getByRole('button', { name: 'Retry cover review' }))
    await waitFor(() => expect(retryCoverConsideration).toHaveBeenCalledTimes(2))
    expect(screen.queryByRole('alert')).toBeNull()
    await act(async () => {
      settle?.()
      await Promise.resolve()
    })
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it.each(['before', 'after', 'returned'] as const)(
    'clears a cover retry alert that settles %s the owner moves to another work and back',
    async (settles) => {
      const user = userEvent.setup()
      const baseWork = library.works[0]
      if (!baseWork) throw new Error('cover reset fixture requires a work')
      const twoWorks: LibraryView = {
        ...library,
        works: [
          { ...baseWork, title: 'Work A' },
          { ...baseWork, id: 'case-2', reviewCaseId: 'case-2', title: 'Work B' },
        ],
      }
      let reject: (() => void) | undefined
      const http: ReviewHttp = {
        ...createHttp(),
        getLibrary: vi.fn(async () => twoWorks),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) => ({
          ...detail,
          id,
          fields: [coverField(reloadedCover(id === 'case-1' ? 'r' : 's', `Cover for ${id}.`))],
        })),
        getReviewerAccess: vi.fn(async () => retryAccess),
        retryCoverConsideration: vi.fn<ReviewHttp['retryCoverConsideration']>(
          () =>
            new Promise((_, refuse) => {
              reject = () => refuse(new ApiError(500, 'invalid_error_response'))
            }),
        ),
      }
      renderRoute('/library?lens=all&preview=case-1&field=cover', http)
      await user.click(await screen.findByRole('button', { name: 'Retry cover review' }))
      await waitFor(() => expect(http.retryCoverConsideration).toHaveBeenCalledOnce())
      if (settles === 'before') {
        await act(async () => {
          reject?.()
          await Promise.resolve()
        })
        expect(await screen.findByRole('alert')).toHaveTextContent(
          /No answer came back. Check whether the cover review restarted/u,
        )
      }

      await user.click(screen.getByRole('button', { name: /^Work B\./u }))
      expect(await screen.findByText('Cover for case-2.')).toBeInTheDocument()
      if (settles === 'after')
        await act(async () => {
          reject?.()
          await Promise.resolve()
        })
      expect(screen.queryByRole('alert')).toBeNull()
      await user.click(screen.getByRole('button', { name: /^Work A\./u }))
      expect(await screen.findByText('Cover for case-1.')).toBeInTheDocument()
      expect(await screen.findByRole('button', { name: 'Retry cover review' })).toBeVisible()
      if (settles === 'returned')
        await act(async () => {
          reject?.()
          await Promise.resolve()
        })
      expect(screen.queryByRole('alert')).toBeNull()
      expect(http.retryCoverConsideration).toHaveBeenCalledOnce()
      expect(http.recordDecision).not.toHaveBeenCalled()
    },
  )

  it('offers only preparation for an authenticated historical cover comparison', async () => {
    const base = detail.fields[0]
    if (!base) throw new Error('cover fixture requires a field')
    const historical: CaseDetailView['fields'][number] = {
      ...base,
      destination: 'cover' as const,
      decisionActions: [],
      editable: true,
      needsAttention: true,
      coverConsideration: {
        id: `cover_consideration_${'h'.repeat(64)}`,
        current: false,
        choiceContexts: [],
        candidates: [],
        incumbent: { reference: null, state: 'absent' },
        omissions: [],
        policy: null,
        policyPreferences: {
          avoidPromotionalText: false,
          avoidTieInBranding: false,
          preferMinimalComposition: false,
        },
        policyReference: `cover_policy_${'h'.repeat(64)}`,
        providerFetching: false,
        ready: true,
        reviewerAccessRevision: null,
        reviewerEngine: null,
        reviewerModel: null,
        reviewerStatus: 'completed',
        reviewerUnavailableReason: null,
        targetFingerprint: 'fingerprint-1',
      },
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [historical],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=cover', http)

    expect(await screen.findByRole('button', { name: 'Prepare cover comparison' })).toBeEnabled()
    expect(screen.queryByRole('radio', { name: 'Keep current cover' })).toBeNull()
    expect(screen.queryByLabelText('Choose a cover')).toBeNull()
    expect(http.recordDecision).not.toHaveBeenCalled()
  })

  it('keeps retained per-choice provenance when additional observations fail', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          {
            ...titleField,
            choiceContexts: [
              {
                alternativeId: null,
                selection: 'current',
                rationale: '',
                recommendation: 'no_recommendation',
                recommendationReason: '',
                limitations: [],
                evidence: [
                  {
                    source: 'Audiobookshelf record',
                    language: null,
                    observation: 'Title: retained current value',
                    role: 'local_presence',
                  },
                ],
              },
              {
                alternativeId: 'alternative-title-1',
                selection: 'proposed',
                rationale: 'This retained alternative is eligible for owner selection.',
                recommendation: 'no_recommendation',
                recommendationReason: '',
                limitations: [],
                evidence: [
                  {
                    source: 'Open Library',
                    language: null,
                    observation: 'Title: New title',
                    role: 'external_corroboration',
                  },
                ],
              },
            ] as const,
          },
        ],
      })),
      getEvidence: vi.fn(async () => {
        throw new Error('diagnostic evidence unavailable')
      }),
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    const evidenceButton = (await screen.findAllByRole('button', { name: /Evidence for/u }))[0]
    if (!evidenceButton) throw new Error('current choice evidence control is missing')
    await user.click(evidenceButton)
    expect(screen.getByText('Audiobookshelf record')).toBeVisible()
    expect(screen.getByText(wholeText('Title: retained current value'))).toBeVisible()
    expect(http.getEvidence).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: 'Try again' })).toBeVisible()
    expect(screen.queryByLabelText('Notice')).not.toBeInTheDocument()
  })

  it('keeps frozen field positions after an earlier field is decided', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const authorsField = {
      ...titleField,
      destination: 'authors' as const,
      currentValue: 'Ada Example',
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
    }
    const retainedAttentionContext = {
      ...titleField,
      destination: 'subtitle' as const,
      decisionActions: [],
      editable: false,
      needsAttention: true,
      proposedValues: [],
      proposalId: 'proposal-subtitle',
      targetFingerprint: 'fingerprint-subtitle',
    }
    const contextualField = {
      ...titleField,
      destination: 'publishedYear' as const,
      inventoryRole: 'contextual' as const,
      navigationRole: 'inspect' as const,
      needsAttention: false,
    }
    const initial = {
      ...detail,
      fields: [titleField, retainedAttentionContext, authorsField, contextualField],
    }
    const settled = {
      ...detail,
      fields: [
        authorsField,
        retainedAttentionContext,
        contextualField,
        {
          ...titleField,
          needsAttention: false,
          humanDecision: {
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'decision-title',
            destination: 'title' as const,
            occurred_at: 1,
            outcome: 'keep_current' as const,
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: null,
            target_fingerprint: titleField.targetFingerprint,
          },
        },
      ],
    }
    let current: CaseDetailView = initial
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      recordDecision: vi.fn(async () => {
        current = settled
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-title',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: titleField.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: titleField.targetFingerprint,
        }
      }),
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    expect(await screen.findByRole('button', { name: /Authors.*Needs you/u })).toBeVisible()
    await user.click(screen.getByRole('radio', { name: 'Choose current value: Old title' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /Authors.*Needs you/u })).toHaveAttribute(
        'aria-current',
        'true',
      ),
    )
    // Advancement leaves the next field ready for the keyboard without moving
    // the document to centre the rail cell. The retained attention context in
    // between has no exact action, so it cannot become a phantom next choice.
    expect(screen.getByRole('radio', { name: 'Choose current value: Ada Example' })).toHaveFocus()
    expect(screen.getByRole('button', { name: /Title.*Decided/u })).toBeVisible()
    expect(screen.queryByText('Your choice is recorded.')).toBeNull()
    expect(
      within(screen.getByRole('navigation', { name: 'Review fields' }))
        .getAllByRole('button')
        .map((button) => button.textContent),
    ).toEqual(['Title Decided', 'Subtitle No change', 'Authors Needs you'])
  })

  it('omits an unsupported previous value for a blocked recorded replacement', async () => {
    const user = userEvent.setup()
    const source = detail.fields[0]
    if (!source) throw new Error('workspace fixture requires a title field')
    const title = { ...source, decisionActions: [], needsAttention: false, proposedValues: [] }
    const mistborn = { kind: 'text' as const, value: 'Mistborn' }
    const series = {
      ...source,
      currentValue: 'Not set',
      destination: 'series' as const,
      proposalId: 'proposal-series',
      proposedValues: [mistborn],
      targetFingerprint: 'fingerprint-series',
    }
    const recordedSeries = {
      ...series,
      decisionActions: ['keep_current', 'accept'] as const,
      editable: false,
      needsAttention: false,
      humanDecision: {
        actor: 'owner' as const,
        application: 'apply' as const,
        application_reason: null,
        decision_id: 'decision-series',
        destination: 'series' as const,
        occurred_at: 1,
        outcome: 'accept' as const,
        proposal_id: series.proposalId,
        review_case_id: 'case-1',
        selected_value: mistborn,
        target_fingerprint: series.targetFingerprint,
      },
    }
    let current: CaseDetailView = { ...detail, fields: [title, series] }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      recordDecision: vi.fn(async () => {
        current = { ...detail, fields: [title, recordedSeries] }
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-series',
          destination: 'series' as const,
          occurred_at: 1,
          outcome: 'accept' as const,
          proposal_id: series.proposalId,
          review_case_id: 'case-1',
          selected_value: mistborn,
          target_fingerprint: series.targetFingerprint,
        }
      }),
    }
    renderRoute('/library?lens=all&preview=case-1&field=series', http)

    await user.click(await screen.findByRole('radio', { name: 'Choose proposed value: Mistborn' }))
    await screen.findByRole('heading', { name: 'Review complete' })
    // The preserved title is inspectable, but no decision was recorded for it.
    expect(screen.queryByText(/recorded · work complete/u)).toBeNull()
    expect(screen.getByText('1 field recorded.')).toBeVisible()
    expect(screen.queryByText(/No library data changed/u)).toBeNull()
    const rail = screen.getByRole('navigation', { name: 'Review fields' })
    await user.click(within(rail).getByRole('button', { name: /^Title/u }))
    expect(await screen.findByRole('heading', { name: 'Title' })).toBeVisible()
    expect(screen.getByLabelText('Title current value')).toHaveTextContent('Old title')
    expect(screen.queryByLabelText('Title recorded outcome')).toBeNull()
    expect(screen.queryByText('Your choice is recorded.')).toBeNull()

    await user.click(within(rail).getByRole('button', { name: /^Series/u }))
    expect(await screen.findByLabelText('Series recorded outcome')).toHaveTextContent(
      'Proposed value chosenChosen valueMistborn',
    )
    expect(screen.getByLabelText('Series recorded outcome')).not.toHaveTextContent('Previous value')
    expect(screen.queryByText('Your choice is recorded.')).toBeNull()
  })

  it('advances on the authoritative case before delayed aggregates converge', async () => {
    const user = userEvent.setup()
    const source = detail.fields[0]
    const work = library.works[0]
    if (!source || !work) throw new Error('workspace fixture requires a field and work')
    const series = {
      ...source,
      currentValue: 'Not set',
      destination: 'series' as const,
      proposalId: 'proposal-series',
      proposedValues: [{ kind: 'text' as const, value: 'Mistborn' }],
      targetFingerprint: 'fingerprint-series',
    }
    const recorded = {
      ...series,
      decisionActions: [],
      needsAttention: false,
      humanDecision: {
        actor: 'owner' as const,
        application: 'apply' as const,
        application_reason: null,
        decision_id: 'decision-series',
        destination: 'series' as const,
        occurred_at: 1,
        outcome: 'accept' as const,
        proposal_id: series.proposalId,
        review_case_id: 'case-1',
        selected_value: series.proposedValues[0] ?? null,
        target_fingerprint: series.targetFingerprint,
      },
    }
    const initialLibrary = {
      ...library,
      counts: { all: 1, attention: 1, clear: 0, notMatched: 0, failed: 0, flagged: 0, new: 0 },
    }
    const settledLibrary = {
      ...initialLibrary,
      counts: { all: 1, attention: 0, clear: 1, notMatched: 0, failed: 0, flagged: 0, new: 0 },
      works: [{ ...work, attention: 'no_attention_needed' as const, attentionCount: 0 }],
    }
    let currentDetail: CaseDetailView = { ...detail, fields: [series] }
    let currentLibrary: LibraryView = initialLibrary
    let releaseAggregates: (() => void) | undefined
    const aggregateRefresh = new Promise<void>((resolve) => {
      releaseAggregates = resolve
    })
    const waitForAggregateRefresh = async () => {
      if (currentLibrary === settledLibrary) await aggregateRefresh
    }
    const getAttention = vi.fn<ReviewHttp['getAttention']>(async () => {
      await waitForAggregateRefresh()
      return { total: currentLibrary.counts.attention, items: [] }
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getAttention,
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => currentDetail),
      getLibrary: vi.fn(async () => {
        await waitForAggregateRefresh()
        return currentLibrary
      }),
      recordDecision: vi.fn(async () => {
        currentDetail = { ...detail, fields: [recorded] }
        currentLibrary = settledLibrary
        return {
          confirmation: { status: 'confirmed' as const, case: currentDetail },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-series',
          destination: 'series' as const,
          occurred_at: 1,
          outcome: 'accept' as const,
          proposal_id: series.proposalId,
          review_case_id: 'case-1',
          selected_value: series.proposedValues[0] ?? null,
          target_fingerprint: series.targetFingerprint,
        }
      }),
    }
    renderRoute('/library?lens=all&preview=case-1&field=series', http)

    expect(await screen.findByRole('button', { name: 'Attention 1 work' })).toBeVisible()
    expect(screen.getByRole('button', { name: /A Book.*1 field needs you/u })).toBeVisible()
    await user.click(await screen.findByRole('radio', { name: 'Choose proposed value: Mistborn' }))

    expect(await screen.findByRole('heading', { name: 'Review complete' })).toBeVisible()
    expect(screen.getByText('Needs you', { selector: 'dt' }).nextElementSibling).toHaveTextContent(
      '0',
    )
    expect(screen.getByRole('button', { name: 'Attention 1 work' })).toBeVisible()
    await waitFor(() => expect(http.getLibrary).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(getAttention).toHaveBeenCalledTimes(2))
    await act(async () => {
      releaseAggregates?.()
    })
    expect(await screen.findByRole('button', { name: 'Attention 0 works' })).toBeVisible()
    expect(screen.getByRole('button', { name: /A Book.*Settled/u })).toBeVisible()
    expect(
      screen.getAllByRole('button', { name: /Series.*Proposed value chosen.*Mistborn/u }),
    ).toHaveLength(1)
  })

  it('keeps a recorded decision successful when its next-field navigation rejects', async () => {
    const user = userEvent.setup()
    const title = detail.fields[0]
    if (!title) throw new Error('workspace fixture requires a title field')
    const authors = {
      ...title,
      currentValue: 'Ada Example',
      destination: 'authors' as const,
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
    }
    const recorded = {
      ...title,
      needsAttention: false,
      humanDecision: {
        actor: 'owner' as const,
        application: 'apply' as const,
        application_reason: null,
        decision_id: 'decision-title',
        destination: 'title' as const,
        occurred_at: 1,
        outcome: 'accept' as const,
        proposal_id: title.proposalId,
        review_case_id: 'case-1',
        selected_value: title.proposedValues[0] ?? null,
        target_fingerprint: title.targetFingerprint,
      },
    }
    let current: CaseDetailView = { ...detail, fields: [title, authors] }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      getLibrary: vi.fn(async () => library),
      recordDecision: vi.fn(async () => {
        current = { ...detail, fields: [recorded, authors] }
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-title',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'accept' as const,
          proposal_id: title.proposalId,
          review_case_id: 'case-1',
          selected_value: title.proposedValues[0] ?? null,
          target_fingerprint: title.targetFingerprint,
        }
      }),
    }
    const { router } = renderRoute('/library?lens=all&preview=case-1&field=title', http)
    await screen.findByRole('radio', { name: 'Choose proposed value: New title' })
    vi.spyOn(router, 'navigate').mockRejectedValueOnce(new Error('navigation unavailable'))

    await user.click(screen.getByRole('radio', { name: 'Choose proposed value: New title' }))

    await waitFor(() => expect(http.recordDecision).toHaveBeenCalledOnce())
    await waitFor(() => expect(http.getLibrary).toHaveBeenCalledTimes(2))
    expect(screen.queryByText('Your choice was not recorded. Choose again.')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Try the same choice again' })).toBeNull()
  })

  it('settles aggregate convergence when unmount interrupts a rejected owner advance', async () => {
    const user = userEvent.setup()
    const title = detail.fields[0]
    if (!title) throw new Error('workspace fixture requires a title field')
    const authors = {
      ...title,
      currentValue: 'Ada Example',
      destination: 'authors' as const,
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
    }
    const recorded = {
      ...title,
      needsAttention: false,
      humanDecision: {
        actor: 'owner' as const,
        application: 'apply' as const,
        application_reason: null,
        decision_id: 'decision-title',
        destination: 'title' as const,
        occurred_at: 1,
        outcome: 'accept' as const,
        proposal_id: title.proposalId,
        review_case_id: 'case-1',
        selected_value: title.proposedValues[0] ?? null,
        target_fingerprint: title.targetFingerprint,
      },
    }
    let current: CaseDetailView = { ...detail, fields: [title, authors] }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      recordDecision: vi.fn(async () => {
        current = { ...detail, fields: [recorded, authors] }
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-title',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'accept' as const,
          proposal_id: title.proposalId,
          review_case_id: 'case-1',
          selected_value: title.proposedValues[0] ?? null,
          target_fingerprint: title.targetFingerprint,
        }
      }),
    }
    const { queryClient, router } = renderRoute(
      '/library?lens=all&preview=case-1&field=title',
      http,
    )
    let rejectNavigation: ((reason: Error) => void) | undefined
    const pendingNavigation = new Promise<void>((_resolve, reject) => {
      rejectNavigation = reject
    })
    vi.spyOn(router, 'navigate').mockImplementationOnce(async () => await pendingNavigation)
    const invalidations = vi.spyOn(queryClient, 'invalidateQueries')

    await user.click(await screen.findByRole('radio', { name: 'Choose proposed value: New title' }))
    await waitFor(() => expect(http.recordDecision).toHaveBeenCalledOnce())
    cleanup()
    await act(async () => {
      rejectNavigation?.(new Error('navigation unavailable after unmount'))
    })

    await waitFor(() =>
      expect(invalidations).toHaveBeenCalledWith({ queryKey: ['library'], refetchType: 'none' }),
    )
  })

  it('settles an owner advance when an exact-source route supersedes its held target', async () => {
    const user = userEvent.setup()
    const title = detail.fields[0]
    if (!title) throw new Error('workspace fixture requires a title field')
    const authors = {
      ...title,
      currentValue: 'Ada Example',
      destination: 'authors' as const,
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
    }
    const recorded = {
      ...title,
      needsAttention: false,
      humanDecision: {
        actor: 'owner' as const,
        application: 'apply' as const,
        application_reason: null,
        decision_id: 'decision-title',
        destination: 'title' as const,
        occurred_at: 1,
        outcome: 'accept' as const,
        proposal_id: title.proposalId,
        review_case_id: 'case-1',
        selected_value: title.proposedValues[0] ?? null,
        target_fingerprint: title.targetFingerprint,
      },
    }
    let current: CaseDetailView = { ...detail, fields: [title, authors] }
    let reads = 0
    let releaseRefresh: ((value: CaseDetailView) => void) | undefined
    const refresh = new Promise<CaseDetailView>((resolve) => {
      releaseRefresh = resolve
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
        reads += 1
        return reads === 2 ? refresh : current
      }),
      getLibrary: vi.fn(async () => library),
      recordDecision: vi.fn(async () => {
        current = { ...detail, fields: [recorded, authors] }
        return {
          confirmation: { status: 'confirmed' as const, case: await refresh },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-title',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'accept' as const,
          proposal_id: title.proposalId,
          review_case_id: 'case-1',
          selected_value: title.proposedValues[0] ?? null,
          target_fingerprint: title.targetFingerprint,
        }
      }),
    }
    const { router } = renderRoute('/library?lens=all&preview=case-1&field=title', http)
    const sourceRevision = router.state.location.state.__TSR_key
    let releaseTarget: (() => void) | undefined
    const targetNavigation = new Promise<void>((resolve) => {
      releaseTarget = resolve
    })
    const target = vi.spyOn(router, 'navigate').mockImplementationOnce(async (options) => {
      if (typeof options.search === 'function') options.search(router.state.location.search)
      await targetNavigation
    })
    await user.click(await screen.findByRole('radio', { name: 'Choose proposed value: New title' }))
    await waitFor(() => expect(http.recordDecision).toHaveBeenCalledOnce())
    expect(reads).toBe(1)
    await act(async () => {
      releaseRefresh?.(current)
    })
    await waitFor(() => expect(target).toHaveBeenCalledOnce())
    await act(async () => {
      router.history.push('/library?lens=all&preview=case-1&field=title')
      releaseTarget?.()
    })

    expect(router.state.location.state.__TSR_key).not.toBe(sourceRevision)
    await waitFor(() => expect(http.getLibrary).toHaveBeenCalledTimes(2))
    expect(router.state.location.search).toMatchObject({
      lens: 'all',
      preview: 'case-1',
    })
    expect(screen.queryByText('Your choice was not recorded. Choose again.')).toBeNull()
  })

  it('activates a focused choice once with Enter or Space while recording in place', async () => {
    const user = userEvent.setup()
    const deferred = new Promise<never>(() => undefined)
    const http: ReviewHttp = {
      ...createHttp(),
      recordDecision: vi.fn(() => deferred),
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    const choice = await screen.findByRole('radio', { name: 'Choose proposed value: New title' })
    await waitFor(() => expect(document.querySelector('[data-route-focus]')).toHaveFocus())
    choice.focus()
    expect(choice).toHaveFocus()
    await user.keyboard('{Enter}')
    await user.keyboard(' ')
    await waitFor(() => expect(http.recordDecision).toHaveBeenCalledTimes(1))
    expect(http.recordDecision).toHaveBeenCalledWith(
      'case-1',
      expect.objectContaining({
        destination: 'title' as const,
        outcome: 'accept',
        selectedValue: { kind: 'text', value: 'New title' },
      }),
    )
    expect(choice).toHaveFocus()
    expect(screen.getByRole('heading', { name: 'Which title should this work use?' })).toBeVisible()
  })

  describe('one radio group of choices (#1290)', () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const evidenceFor = (alternativeId: string) => ({
      alternativeId,
      selection: 'proposed' as const,
      rationale: `Retained evidence for ${alternativeId}.`,
      recommendation: 'no_recommendation' as const,
      recommendationReason: '',
      limitations: [],
      evidence: [
        {
          source: 'Hardcover',
          language: null,
          observation: `Observed ${alternativeId}.`,
          role: 'external_corroboration' as const,
        },
      ],
    })
    const title = {
      ...titleField,
      proposedValues: [
        { kind: 'text' as const, value: 'New title' },
        { kind: 'text' as const, value: 'Newer title' },
      ],
      choiceContexts: [evidenceFor('alternative-1'), evidenceFor('alternative-2')],
    }
    const subtitle = {
      ...titleField,
      destination: 'subtitle' as const,
      currentValue: 'Old subtitle',
      currentRaw: 'Old subtitle',
      proposedValues: [{ kind: 'text' as const, value: 'New subtitle' }],
      proposalId: 'proposal-subtitle',
      targetFingerprint: 'fingerprint-subtitle',
    }
    const http = (fields = [title, subtitle]): ReviewHttp => ({
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({ ...detail, fields })),
      recordDecision: vi.fn<ReviewHttp['recordDecision']>(async (caseId, command) =>
        recordedAcknowledgement(
          { ...detail, fields },
          {
            invalidation_sequences: [],
            schema_version: 'human-decision-ack-v2' as const,
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: `decision-${command.destination}`,
            destination: command.destination,
            occurred_at: 1,
            outcome: command.outcome,
            proposal_id: command.proposalId,
            review_case_id: caseId,
            selected_value: command.selectedValue ?? null,
            target_fingerprint: command.targetFingerprint,
          },
        ),
      ),
    })
    const settle = () =>
      act(async () => await new Promise<void>((resolve) => requestAnimationFrame(() => resolve())))

    it('names the choices one radio group by the question, with positions and one Tab stop', async () => {
      renderRoute('/library?lens=all&preview=case-1&field=title', http())
      const group = await screen.findByRole('radiogroup', {
        name: 'Which title should this work use?',
      })
      const radios = within(group).getAllByRole('radio')
      expect(radios.map((radio) => radio.getAttribute('aria-label'))).toEqual([
        'Choose current value: Old title',
        'Choose proposed value: New title',
        'Choose proposed value: Newer title',
      ])
      expect(radios.map((radio) => radio.getAttribute('aria-posinset'))).toEqual(['1', '2', '3'])
      expect(radios.every((radio) => radio.getAttribute('aria-setsize') === '3')).toBe(true)
      expect(radios.map((radio) => radio.tabIndex)).toEqual([0, -1, -1])
      expect(radios.every((radio) => radio.getAttribute('aria-checked') === 'false')).toBe(true)
      expect(within(group).queryByText('Your choice')).toBeNull()
      // The question names the group once; the section around it adds no
      // second name for the same choices.
      expect(screen.queryByRole('region', { name: 'Which title should this work use?' })).toBeNull()
      cleanup()

      const recorded = {
        ...title,
        humanDecision: {
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-title',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'accept' as const,
          proposal_id: title.proposalId,
          review_case_id: 'case-1',
          selected_value: { kind: 'text' as const, value: 'Newer title' },
          target_fingerprint: title.targetFingerprint,
        },
      }
      renderRoute('/library?lens=all&preview=case-1&field=title', http([recorded, subtitle]))
      const revisited = await screen.findByRole('radiogroup', {
        name: 'Which title should this work use?',
      })
      const chosen = within(revisited).getByRole('radio', {
        name: 'Choose proposed value: Newer title',
      })
      expect(chosen).toHaveAttribute('aria-checked', 'true')
      expect(
        within(revisited)
          .getAllByRole('radio')
          .map((radio) => radio.tabIndex),
      ).toEqual([-1, -1, 0])
      expect(within(chosen).getByText('Your choice')).toBeVisible()
      expect(within(revisited).getAllByText('Your choice')).toHaveLength(1)
    })

    it('moves focus between Current and every alternative with arrows, wrapping, without recording', async () => {
      const user = userEvent.setup()
      const routeHttp = http()
      renderRoute('/library?lens=all&preview=case-1&field=title', routeHttp)
      const current = await screen.findByRole('radio', { name: 'Choose current value: Old title' })
      const first = screen.getByRole('radio', { name: 'Choose proposed value: New title' })
      const second = screen.getByRole('radio', { name: 'Choose proposed value: Newer title' })
      await waitFor(() => expect(document.querySelector('[data-route-focus]')).toHaveFocus())
      current.focus()
      await user.keyboard('{ArrowDown}')
      expect(first).toHaveFocus()
      await user.keyboard('{ArrowRight}')
      expect(second).toHaveFocus()
      await user.keyboard('{ArrowDown}')
      expect(current).toHaveFocus()
      await user.keyboard('{ArrowUp}')
      expect(second).toHaveFocus()
      await user.keyboard('{ArrowLeft}')
      expect(first).toHaveFocus()
      expect(routeHttp.recordDecision).not.toHaveBeenCalled()
      expect(
        [current, first, second].every((radio) => radio.getAttribute('aria-checked') === 'false'),
      ).toBe(true)
    })

    it.each([' ', '{Enter}'])(
      "records the focused choice with %j and focuses the next field's choice",
      async (key) => {
        const user = userEvent.setup()
        const routeHttp = http()
        renderRoute('/library?lens=all&preview=case-1&field=title', routeHttp)
        const current = await screen.findByRole('radio', {
          name: 'Choose current value: Old title',
        })
        await waitFor(() => expect(document.querySelector('[data-route-focus]')).toHaveFocus())
        current.focus()
        await user.keyboard('{ArrowUp}')
        await user.keyboard(key)
        await waitFor(() => expect(routeHttp.recordDecision).toHaveBeenCalledTimes(1))
        expect(routeHttp.recordDecision).toHaveBeenCalledWith(
          'case-1',
          expect.objectContaining({
            destination: 'title',
            outcome: 'accept',
            selectedValue: { kind: 'text', value: 'Newer title' },
          }),
        )
        const next = await screen.findByRole('radiogroup', {
          name: 'Which subtitle should this work use?',
        })
        await settle()
        expect(
          within(next).getByRole('radio', { name: 'Choose current value: Old subtitle' }),
        ).toHaveFocus()
        expect(routeHttp.recordDecision).toHaveBeenCalledTimes(1)
      },
    )

    it('keeps Evidence buttons in the Tab order after the group', async () => {
      const user = userEvent.setup()
      renderRoute('/library?lens=all&preview=case-1&field=title', http())
      const current = await screen.findByRole('radio', { name: 'Choose current value: Old title' })
      await waitFor(() => expect(document.querySelector('[data-route-focus]')).toHaveFocus())
      current.focus()
      // The other choices are reached by arrows, not Tab; each Evidence
      // button stays in its own card, in reading order (#1290).
      await user.tab()
      expect(
        screen.getByRole('button', { name: 'Evidence for proposed value: New title' }),
      ).toHaveFocus()
      await user.tab()
      expect(
        screen.getByRole('button', { name: 'Evidence for proposed value: Newer title' }),
      ).toHaveFocus()
      await user.tab({ shift: true })
      await user.tab({ shift: true })
      expect(current).toHaveFocus()
    })
  })

  it('renders a current-only field as readable context without owner controls', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const contextOnly = {
      ...titleField,
      decisionActions: [],
      needsAttention: false,
      proposedValues: [],
    }
    const subtitleContext = {
      ...contextOnly,
      destination: 'subtitle' as const,
      currentValue: 'Unavailable',
      proposalId: 'proposal-subtitle',
      targetFingerprint: 'fingerprint-subtitle',
    }
    const contextualField = {
      ...contextOnly,
      classification: 'unsupported' as const,
      classificationCause: 'nothing_to_decide' as const,
      classificationReason: 'Nothing to decide for this field.',
      destination: 'authors' as const,
      inventoryRole: 'contextual' as const,
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', {
      ...createHttp(),
      getLibrary: vi.fn(async () => ({
        ...library,
        counts: { all: 1, attention: 0, clear: 1, notMatched: 0, failed: 0, flagged: 0, new: 0 },
        works: library.works.map((work) => ({
          ...work,
          workAttentionCount: 0,
          preparationOutcomes: [
            {
              companionIsbn: false,
              anchored: false,
              coverOnly: false,
              providerRequests: 1,
              laneKind: 'work' as const,
              provider: 'synthetic-catalogue',
              reason: 'No eligible alternative was retained.',
              status: 'no_match' as const,
            },
          ],
        })),
      })),
      getAttention: vi.fn(async () => ({ total: 0, items: [] })),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [contextOnly, subtitleContext, contextualField],
      })),
    })

    expect(await screen.findByRole('heading', { name: 'Title' })).toBeVisible()
    expect(screen.getAllByText('No change', { selector: '.field-status' })).toHaveLength(2)
    expect(screen.getByRole('button', { name: 'Attention 0 works' })).toBeVisible()
    expect(
      screen.getByText('No source offered a different value.', { selector: '.decision-context' }),
    ).toBeVisible()
    expect(screen.getByLabelText('Title current value')).toHaveTextContent('Current valueOld title')
    const evidence = screen.getByRole('button', { name: 'Evidence' })
    await user.click(evidence)
    expect(screen.getByText('No source is recorded for this value.')).toBeVisible()
    const hideEvidence = screen.getByRole('button', { name: 'Hide evidence' })
    expect(hideEvidence).toHaveFocus()
    await user.click(hideEvidence)
    expect(screen.getByRole('button', { name: 'Evidence' })).toHaveFocus()
    expect(screen.queryByText('No source is recorded for this value.')).toBeNull()
    expect(screen.queryByText('Which title should this work use?')).toBeNull()
    expect(screen.queryByRole('radio', { name: /Choose current value/u })).toBeNull()
    expect(screen.queryByRole('radio', { name: /Choose proposed value/u })).toBeNull()
    expect(screen.queryByRole('button', { name: /Take no action|Reject/u })).toBeNull()
    expect(screen.queryByText('This field needs your choice.')).toBeNull()
    expect(screen.queryByText(/Which .* should this work use/u)).toBeNull()
    expect(screen.queryByLabelText('Writing to your library')).toBeNull()
    expect(
      screen.queryByText(
        'The decision can still be recorded; no external update capability is configured.',
      ),
    ).toBeNull()
    expect(screen.getByText('Sources')).toBeVisible()
    expect(screen.getByText('1 lookup')).toBeVisible()
    expect(screen.getByText('No change: Authors')).toBeVisible()
    expect(screen.queryByText(/fields? ha(?:s|ve) context/u)).toBeNull()
    await user.click(screen.getByRole('button', { name: /Subtitle.*No change/u }))
    expect(await screen.findByRole('heading', { name: 'Subtitle' })).toBeVisible()
    expect(screen.queryByText('This field needs your choice.')).toBeNull()
    expect(screen.queryByText('Which subtitle should this work use?')).toBeNull()
    expect(screen.getByLabelText('Subtitle current value')).toHaveTextContent(
      'Current valueUnavailable',
    )
    expect(screen.getByText('Sources')).toBeVisible()
  })

  it('says only the field reason under the question, without the generic lines (#1519)', async () => {
    renderRoute('/library?lens=all&preview=case-1&field=title', createHttp())

    // With no withheld reason or condition, the disposition is the reason.
    expect(
      await screen.findByText('A change is proposed. Compare it with the current value.'),
    ).toBeVisible()
    expect(screen.queryByText('This field needs your choice.')).toBeNull()
    expect(screen.queryByText(/Title · /u)).toBeNull()
    expect(screen.queryByText(/Automatic handling abstained/u)).toBeNull()
    expect(screen.queryByText(/^Selecting an outcome records/u)).toBeNull()
    expect(screen.queryByText(/until writes are enabled/u)).toBeNull()
    expect(screen.queryByText('No recommendation retained')).toBeNull()
    expect(screen.queryByText(/^Alternative \d/u)).toBeNull()
  })

  it.each([
    [
      new ApiError(503, 'persistence'),
      'Your choice could not be confirmed. Choose Try the same choice again to send it once more.',
    ],
    [
      new ApiError(500, 'invalid_error_response'),
      'Your choice could not be confirmed. Choose Try the same choice again to send it once more.',
    ],
    [new CsrfRenewedError(), 'Your session was refreshed. Press again.'],
  ])(
    'retries the embedded Library decision after %s with the exact preserved command and idempotency key',
    async (failure, copy) => {
      const user = userEvent.setup()
      const titleField = detail.fields[0]
      if (!titleField) throw new Error('workspace fixture requires a title field')
      const settled: CaseDetailView = {
        ...detail,
        fields: [
          {
            ...titleField,
            needsAttention: false,
            humanDecision: {
              actor: 'owner',
              application: 'apply' as const,
              application_reason: null,
              decision_id: 'decision-retried',
              destination: 'title' as const,
              occurred_at: 1,
              outcome: 'keep_current',
              proposal_id: titleField.proposalId,
              review_case_id: 'case-1',
              selected_value: null,
              target_fingerprint: titleField.targetFingerprint,
            },
          },
        ],
      }
      let current = detail
      let attempts = 0
      const recordDecision = vi.fn<ReviewHttp['recordDecision']>(async () => {
        attempts += 1
        if (attempts === 1) throw failure
        current = settled
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-retried',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: titleField.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: titleField.targetFingerprint,
        }
      })
      const http: ReviewHttp = {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
        recordDecision,
      }
      renderRoute('/library?lens=all&preview=case-1&field=title', http)

      await user.click(
        await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
      )
      expect(await screen.findByRole('alert')).toHaveTextContent(copy)
      expect(
        screen.getByRole('radio', { name: 'Choose current value: Old title' }),
      ).not.toHaveTextContent('Recording…')
      expect(
        screen.getByRole('radio', { name: 'Choose current value: Old title' }),
      ).toHaveAttribute('aria-checked', 'false')
      expect(screen.queryByText('Choice recorded.')).toBeNull()
      expect(document.body.textContent).not.toContain('Recording accept…')
      expect(document.body.textContent).not.toContain('Recording choice…')
      // The failed command leaves the work's attention count and the open field alone.
      expect(
        screen.getByText('Needs you', { selector: 'dt' }).nextElementSibling,
      ).toHaveTextContent(/^1$/u)
      expect(screen.getByRole('button', { name: /Title.*Needs you/u })).toBeVisible()
      expect(screen.getByRole('button', { name: /Title.*Needs you/u })).toHaveAttribute(
        'aria-current',
        'true',
      )
      const retry = screen.getByRole('button', { name: 'Try the same choice again' })
      expect(retry).toHaveFocus()
      const firstCommand = recordDecision.mock.calls[0]?.[1]
      await user.click(retry)

      await waitFor(() => expect(recordDecision).toHaveBeenCalledTimes(2))
      expect(recordDecision.mock.calls[1]?.[1]).toEqual(firstCommand)
      expect(recordDecision.mock.calls[1]?.[1].idempotencyKey).toBe(firstCommand?.idempotencyKey)
      expect(await screen.findByText('Review complete')).toBeVisible()
      expect(
        screen.getByRole('button', { name: /Title.*Current value kept.*Old title/u }),
      ).toBeVisible()
      expect(document.activeElement).toHaveClass('review-complete')
    },
  )

  // An acknowledgement the browser cannot read may follow a committed decision,
  // and a same-key Retry would replay the same answer: the outcome is reported
  // as uncertain and the case reloaded, with no Retry (#1688).
  it.each([
    ['required', '/decision_id'],
    ['invariant', 'invalid_decision_confirmation'],
  ])(
    'reports a decision answered with an unreadable %s acknowledgement as uncertain',
    async (reason, at) => {
      const user = userEvent.setup()
      const recordDecision = vi.fn<ReviewHttp['recordDecision']>(async () => {
        throw new UncertainMutationError({
          operation: 'POST /api/v1/review-cases/{review_case_id}/decisions',
          responseStatus: 200,
          reason,
          at,
        })
      })
      const http: ReviewHttp = {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => detail),
        recordDecision,
      }
      renderRoute('/library?lens=all&preview=case-1&field=title', http)

      await user.click(
        await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
      )
      expect(await screen.findByRole('alert')).toHaveTextContent(
        'No answer came back. Check whether your choice was recorded before choosing again.',
      )
      expect(vi.mocked(http.getCaseDetail).mock.calls.length).toBeGreaterThan(1)
      expect(screen.queryByRole('button', { name: 'Try the same choice again' })).toBeNull()
      expect(screen.queryByText(/The decision could not be confirmed/u)).toBeNull()
      expect(screen.queryByText('Choice recorded.')).toBeNull()
      expect(recordDecision).toHaveBeenCalledOnce()
    },
  )

  describe("a recording's optional choice (#1249)", () => {
    const title = detail.fields[0]
    if (!title) throw new Error('optional choice fixture requires a title field')
    const asin = {
      ...title,
      destination: 'asin' as const,
      classification: 'owner_choosable' as const,
      classificationCause: 'owner_choosable' as const,
      classificationReason:
        'Nothing to decide. You can still keep the current value or choose a proposed one.',
      needsAttention: false,
      navigationRole: 'inspect' as const,
      editable: true,
      currentValue: 'Unavailable',
      currentRaw: null,
      proposedValues: [{ kind: 'text' as const, value: 'B0CW1KL2QD' }],
      proposalId: 'proposal-asin',
    }
    const recording: CaseDetailView = { ...detail, fields: [title, asin] }
    const settle = (field: typeof title, outcome: 'accept' | 'keep_current') => {
      const decision = {
        actor: 'owner',
        application: 'apply' as const,
        application_reason: null,
        decision_id: `decision-${field.destination}`,
        destination: field.destination,
        occurred_at: 1,
        outcome,
        proposal_id: field.proposalId,
        review_case_id: 'case-1',
        selected_value: outcome === 'accept' ? (field.proposedValues[0] ?? null) : null,
        target_fingerprint: field.targetFingerprint,
      }
      const settled: CaseDetailView = {
        ...recording,
        fields: recording.fields.map((value) =>
          value.destination === field.destination
            ? {
                ...value,
                classification: 'human_recorded' as const,
                classificationCause: 'human_decided' as const,
                needsAttention: false,
                navigationRole: 'inspect' as const,
                humanDecision: decision,
              }
            : value,
        ),
      }
      return { decision, settled }
    }

    it("labels each field tab's status in words", async () => {
      const decided = settle(title, 'keep_current').decision
      const fields = [
        title,
        {
          ...title,
          destination: 'authors' as const,
          classification: 'human_recorded' as const,
          classificationCause: 'human_decided' as const,
          needsAttention: false,
          navigationRole: 'inspect' as const,
          humanDecision: { ...decided, destination: 'authors' as const },
        },
        {
          ...title,
          destination: 'series' as const,
          classification: 'automatic_recorded' as const,
          classificationCause: 'automatic_decided' as const,
          decisionActions: [],
          editable: false,
          needsAttention: false,
          navigationRole: 'resolved' as const,
        },
        asin,
        {
          ...title,
          destination: 'subtitle' as const,
          classification: 'context_only' as const,
          decisionActions: [],
          needsAttention: false,
          navigationRole: 'inspect' as const,
          proposedValues: [],
        },
      ]
      renderRoute('/library?lens=all&preview=case-1', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({ ...detail, fields })),
      })
      const rail = await screen.findByRole('navigation', { name: 'Review fields' })
      expect(
        within(rail)
          .getAllByRole('button')
          .map((tab) => [tab.querySelector('strong')?.textContent, tab.querySelector('span')]),
      ).toEqual([
        ['Title', expect.objectContaining({ textContent: 'Needs you' })],
        ['Authors', expect.objectContaining({ textContent: 'Decided' })],
        ['Series', expect.objectContaining({ textContent: 'Automatic' })],
        ['ASIN', expect.objectContaining({ textContent: 'Optional' })],
        ['Subtitle', expect.objectContaining({ textContent: 'No change' })],
      ])
      // The word is the tab's status: visible, part of its name, and no glyph
      // or hidden label says anything else.
      for (const tab of within(rail).getAllByRole('button')) {
        const status = tab.querySelector('span')
        expect(status).toBeVisible()
        expect(status).not.toHaveAttribute('aria-label')
        expect(tab).toHaveAccessibleName(
          `${tab.querySelector('strong')?.textContent ?? ''} ${status?.textContent ?? ''}`,
        )
        expect(tab.textContent).not.toMatch(/[•✓]/u)
      }
    })

    it('is offered without counting it or naming it for review', async () => {
      const user = userEvent.setup()
      const { decision, settled } = settle(asin, 'accept')
      let current = recording
      const recordDecision = vi.fn<ReviewHttp['recordDecision']>(async () => {
        current = settled
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          ...decision,
        }
      })
      renderRoute('/library?lens=all&preview=case-1', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
        recordDecision,
      })

      expect(
        await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
      ).toBeVisible()
      expect(
        screen.getByText('Needs you', { selector: 'dt' }).nextElementSibling,
      ).toHaveTextContent('1')
      expect(screen.getByRole('button', { name: /^Title/u })).toHaveAttribute(
        'aria-current',
        'true',
      )
      const rail = screen.getByRole('button', { name: /^ASIN/u })
      expect(rail).toHaveAccessibleName('ASIN Optional')

      await user.click(rail)
      const choices = await screen.findByRole('region', { name: 'ASIN choices' })
      expect(
        within(choices).getByRole('radio', { name: 'Choose current value: Unavailable' }),
      ).toBeEnabled()
      const accept = within(choices).getByRole('radio', {
        name: 'Choose proposed value: B0CW1KL2QD',
      })
      expect(accept).toBeEnabled()
      expect(screen.queryByText('Queue position')).toBeNull()
      const canvas = document.querySelector('.decision-canvas')
      expect(canvas?.textContent).not.toMatch(/needs (?:your )?(?:review|choice)/iu)
      expect(
        within(canvas as HTMLElement).getByText(
          'Nothing to decide. You can still keep the current value or choose a proposed one.',
        ),
      ).toBeVisible()

      await user.click(accept)
      await waitFor(() => expect(recordDecision).toHaveBeenCalledTimes(1))
      expect(recordDecision.mock.calls[0]?.[1].destination).toBe('asin')
    })

    it('states one reason beside conditions that would ask the owner (#1450)', async () => {
      const user = userEvent.setup()
      const reason =
        'The proposed values only shorten or extend the current one, so there is nothing to decide. You can still keep the current value or choose a proposed one.'
      const description = {
        ...asin,
        destination: 'description' as const,
        classificationReason: reason,
        currentValue: 'A voyage reveals a hidden city. The crew must choose who returns home.',
        proposedValues: [{ kind: 'text' as const, value: 'A voyage reveals a hidden city.' }],
        notices: [
          'competing_evidence',
          'populated_subjective_field',
          'work_alternative_immaterial',
        ],
      }
      renderRoute('/library?lens=all&preview=case-1', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...recording,
          fields: [title, description],
        })),
      })
      await user.click(await screen.findByRole('button', { name: /^Description/u }))
      const canvas = document.querySelector('.decision-canvas')
      if (!(canvas instanceof HTMLElement)) throw new Error('decision canvas missing')
      await waitFor(() => expect(within(canvas).getByText(reason)).toBeVisible())
      expect(within(canvas).queryByRole('complementary', { name: 'Notice' })).toBeNull()
      expect(canvas.textContent).not.toMatch(/choose the value yourself/iu)
      expect(canvas.textContent).not.toContain('so a change needs you')
      expect(canvas.textContent).not.toMatch(/needs (?:your )?(?:review|choice)/iu)
    })

    it('keeps a condition that only explains an optional choice (#1557)', async () => {
      const user = userEvent.setup()
      const reason =
        'The proposed values only shorten or extend the current one, so there is nothing to decide. You can still keep the current value or choose a proposed one.'
      const description = {
        ...asin,
        destination: 'description' as const,
        classificationReason: reason,
        currentValue: 'A voyage reveals a hidden city. The crew must choose who returns home.',
        proposedValues: [{ kind: 'text' as const, value: 'A voyage reveals a hidden city.' }],
        notices: [
          'competing_evidence',
          'populated_subjective_field',
          'insufficient_independent_corroboration',
          'language_display_name',
        ],
        choiceContexts: [
          {
            alternativeId: null,
            selection: 'current' as const,
            rationale: '',
            recommendation: 'no_recommendation' as const,
            recommendationReason: '',
            limitations: [],
            evidence: [],
          },
          {
            alternativeId: 'alternative-short',
            selection: 'proposed' as const,
            rationale: 'Open Library',
            recommendation: 'no_recommendation' as const,
            recommendationReason: '',
            // The server lists the owner's own value as the choice's limitation.
            limitations: ['populated_subjective_field'],
            evidence: [
              {
                source: 'Open Library',
                language: null,
                observation: 'Description: A voyage reveals a hidden city.',
                role: 'external_observation' as const,
              },
            ],
          },
        ],
      }
      renderRoute('/library?lens=all&preview=case-1', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...recording,
          fields: [title, description],
        })),
      })
      await user.click(await screen.findByRole('button', { name: /^Description/u }))
      const canvas = document.querySelector('.decision-canvas')
      if (!(canvas instanceof HTMLElement)) throw new Error('decision canvas missing')
      await waitFor(() => expect(within(canvas).getByText(reason)).toBeVisible())
      const box = within(canvas).getByRole('complementary', { name: 'Notice' })
      expect(box).toHaveTextContent('Not enough independent sources agree on this value')
      // The respelling notice is what explains an optional language choice (#1496).
      expect(box).toHaveTextContent(/Accepting only changes how it is written/u)
      // Its evidence does not ask either (#1557).
      for (const evidence of within(canvas).getAllByRole('button', { name: /Evidence/u })) {
        await user.click(evidence)
      }
      expect(
        await within(canvas).findByText(wholeText('Description: A voyage reveals a hidden city.')),
      ).toBeVisible()
      expect(canvas.textContent).not.toMatch(/choose the value yourself/iu)
      expect(canvas.textContent).not.toContain('so a change needs you')
      expect(canvas.textContent).not.toMatch(/needs (?:your )?(?:review|choice)/iu)
    })

    it("offers an empty ebook's single proposed tag list while tags are off (#1661)", async () => {
      const user = userEvent.setup()
      const reason =
        'Tags are off in your settings, so your tags are left as they are and there is nothing to decide. You can still choose proposed tags.'
      const tags = {
        ...asin,
        destination: 'tags' as const,
        classificationReason: reason,
        currentValue: EMPTY_TARGET_TEXT,
        decisionActions: ['keep_current' as const, 'accept' as const],
        proposedValues: [{ kind: 'list' as const, value: ['Espionage'] }],
        proposalId: 'proposal-tags',
      }
      renderRoute('/library?lens=all&preview=case-1', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...recording,
          target: { ...recording.target, mediaKind: 'epub' as const },
          fields: [title, tags],
        })),
      })
      const rail = await screen.findByRole('button', { name: /^Tags/u })
      expect(rail).toHaveAccessibleName('Tags Optional')
      await user.click(rail)
      const choices = await screen.findByRole('region', { name: 'Tags choices' })
      expect(
        within(choices).getByRole('radio', { name: /^Choose proposed value: Espionage/u }),
      ).toBeEnabled()
      const canvas = document.querySelector('.decision-canvas')
      if (!(canvas instanceof HTMLElement)) throw new Error('decision canvas missing')
      expect(within(canvas).getByText(reason)).toBeVisible()
      expect(canvas.textContent).not.toContain('Nothing to decide for this field.')
      expect(canvas.textContent).not.toContain(UNOFFERED_DISSENT_TEXT)
      expect(canvas.textContent).not.toMatch(/needs (?:your )?(?:review|choice)/iu)
    })

    it('is skipped when the field that needed review is decided', async () => {
      const user = userEvent.setup()
      const { decision, settled } = settle(title, 'keep_current')
      let current = recording
      renderRoute('/library?lens=all&preview=case-1', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
        recordDecision: vi.fn<ReviewHttp['recordDecision']>(async () => {
          current = settled
          return {
            confirmation: { status: 'confirmed' as const, case: current },
            invalidation_sequences: [],
            schema_version: 'human-decision-ack-v2' as const,
            ...decision,
          }
        }),
      })

      await user.click(
        await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
      )
      expect(await screen.findByRole('heading', { name: 'Review complete' })).toBeVisible()
      expect(screen.queryByRole('region', { name: 'ASIN choices' })).toBeNull()
    })
  })

  it('keeps the work opened while a stale choice looks for its successor (#2949)', async () => {
    const user = userEvent.setup()
    let release: (successor: string | null) => void = () => undefined
    const getCaseSuccessor = vi.fn<ReviewHttp['getCaseSuccessor']>(
      () =>
        new Promise((resolve) => {
          release = resolve
        }),
    )
    const { router } = renderRoute('/library?lens=all&preview=case-1&field=title', {
      ...createHttp(),
      recordDecision: vi.fn<ReviewHttp['recordDecision']>(async () => {
        throw new ApiError(409, 'stale')
      }),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) => ({ ...detail, id })),
      getCaseSuccessor,
    })
    await user.click(await screen.findByRole('radio', { name: 'Choose proposed value: New title' }))
    await waitFor(() => expect(getCaseSuccessor).toHaveBeenCalledOnce())
    await act(() => router.navigate({ to: '/library', search: { lens: 'all', preview: 'case-2' } }))
    await act(async () => release(null))
    await routeSettled()
    expect(router.state.location.search).toEqual({ lens: 'all', preview: 'case-2' })
  })

  it('clears a stale attempt before reopening its actionable current field', async () => {
    const user = userEvent.setup()
    const recordDecision = vi.fn<ReviewHttp['recordDecision']>(async () => {
      throw new ApiError(409, 'stale')
    })
    renderRoute('/library?lens=all&preview=case-1&field=title', {
      ...createHttp(),
      recordDecision,
    })

    await user.click(await screen.findByRole('radio', { name: 'Choose proposed value: New title' }))
    await waitFor(() =>
      expect(screen.getByRole('heading', { level: 2, name: 'Works' })).toBeVisible(),
    )
    await user.click(
      screen.getByRole('button', {
        name: 'A Book. Author details unavailable. Books · Ebook (EPUB). 1 field needs you',
      }),
    )

    const proposed = await screen.findByRole('radio', { name: 'Choose proposed value: New title' })
    expect(recordDecision).toHaveBeenCalledOnce()
    expect(document.body.textContent).not.toContain('Recording choice…')
    expect(proposed).toHaveAttribute('aria-checked', 'false')
    expect(proposed).not.toHaveTextContent('Recording…')
    // The stale command recorded nothing, so the work still needs the owner on Title.
    expect(screen.getByText('Needs you', { selector: 'dt' }).nextElementSibling).toHaveTextContent(
      /^1$/u,
    )
    expect(screen.getByRole('button', { name: /Title.*Needs you/u })).toBeVisible()
    expect(screen.getByRole('button', { name: /Title.*Needs you/u })).toHaveAttribute(
      'aria-current',
      'true',
    )
  })

  it.each([
    ['a direct replacement choice on the same case', null, false],
    ['a direct replacement choice beside another unresolved field', null, true],
    ['a direct replacement whose recorded case refresh fails', null, false],
    ['an explicit replacement recovery on the same case', null, false],
    ['an explicit recovery with the same consideration', null, false],
    ['an explicit successor-case recovery', 'case-2', false],
    ['an explicit retired-case recovery', 'case-2', false],
    ['an explicit retired-case recovery with unavailable detail', 'case-2', false],
  ])('retains a stale cover choice and recovers through %s', async (label, successorId, other) => {
    const user = userEvent.setup()
    const directChoice = label.startsWith('a direct')
    const failRecordedRefresh = label.includes('recorded case refresh fails')
    const base = detail.fields[0]
    if (!base) throw new Error('cover stale fixture requires a field')
    const candidate = (suffix: string, incumbent: boolean) => ({
      artifactId: `cover_${suffix.repeat(64)}`,
      candidateKind: 'candidate' as const,
      deterministicCitations: [`citation-${suffix}`],
      deterministicRank: incumbent ? null : 0,
      deterministicRankKey: [1, 0, -960000, -800, -1200, incumbent ? 0 : 1, suffix],
      height: 1200,
      identity: { outcome: 'verified_work_match' as const },
      incumbent,
      matchState: 'same_book' as const,
      observation: null,
      originalSha256: suffix.repeat(64),
      ordinal: incumbent ? 0 : 1,
      previewSha256: suffix.repeat(64),
      reference: `cover_transport_ref_${suffix.repeat(64)}`,
      selectable: !incumbent,
      manualEligible: !incumbent,
      sourceKinds: [incumbent ? ('epub' as const) : ('open_library' as const)],
      state: incumbent ? ('excluded' as const) : ('acceptable' as const),
      width: 800,
    })
    const coverDetail = (id: string, alternative: string): CaseDetailView => ({
      ...detail,
      id,
      fields: [
        {
          ...base,
          destination: 'cover' as const,
          currentValue: `cover_${'1'.repeat(64)}`,
          currentRaw: `cover_${'1'.repeat(64)}`,
          proposedValues: [{ kind: 'cover', value: `cover_${alternative.repeat(64)}` }],
          proposalId: `proposal-${id}`,
          targetFingerprint: `fingerprint-${id}`,
          coverConsideration: {
            id: `cover_consideration_${alternative.repeat(64)}`,
            choiceContexts: [],
            current: true,
            candidates: [candidate('1', true), candidate(alternative, false)],
            incumbent: {
              reference: `cover_transport_ref_${'1'.repeat(64)}`,
              state: 'available',
            },
            omissions: [],
            policy: {
              recommended_candidate_reference: `cover_transport_ref_${alternative.repeat(64)}`,
              acceptable_candidate_references: [`cover_transport_ref_${alternative.repeat(64)}`],
              status: 'recommended',
              reasons: [],
            },
            policyPreferences: {
              avoidPromotionalText: false,
              avoidTieInBranding: false,
              preferMinimalComposition: false,
            },
            policyReference: `cover_policy_${'3'.repeat(64)}`,
            providerFetching: false,
            ready: true,
            reviewerAccessRevision: null,
            reviewerEngine: null,
            reviewerModel: null,
            reviewerStatus: 'unavailable',
            reviewerUnavailableReason: null,
            targetFingerprint: `fingerprint-${id}`,
          },
        },
        ...(other ? [base] : []),
      ],
    })
    const initial = coverDetail('case-1', '2')
    const current = coverDetail(successorId ?? 'case-1', '3')
    let retainSameConsideration = label.includes('same consideration')
    let stale = false
    let failCurrentLookup = true
    let successfulDecisions = 0
    let recordedRefreshAvailable = false
    const defaultHttp = createHttp()
    const recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (...args) => {
      if (!stale) {
        stale = true
        throw new ApiError(409, 'stale')
      }
      const acknowledgement = await defaultHttp.recordDecision(...args)
      successfulDecisions += 1
      if (!('actor' in acknowledgement)) throw new Error('ordinary cover decision required')
      if (failRecordedRefresh && !recordedRefreshAvailable)
        return { ...acknowledgement, confirmation: { status: 'unavailable' } }
      return recordedAcknowledgement(current, acknowledgement)
    })
    const http: ReviewHttp = {
      ...createHttp(),
      recordDecision,
      getLibrary: vi.fn(async () =>
        label.includes('retired-case') && stale
          ? { ...library, works: library.works.filter((work) => work.reviewCaseId !== initial.id) }
          : library,
      ),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id) => {
        if (!stale || retainSameConsideration) return initial
        if (label.includes('unavailable detail') && id === initial.id)
          throw new Error('retired case unavailable')
        if (failRecordedRefresh && successfulDecisions === 1 && !recordedRefreshAvailable) {
          throw new Error('recorded current case refresh unavailable')
        }
        if (id === current.id) return current
        return { ...initial, current: false }
      }),
      getCaseSuccessor: vi.fn(async () => {
        if (failCurrentLookup) {
          failCurrentLookup = false
          throw new Error('current comparison unavailable')
        }
        return successorId
      }),
    }
    const { queryClient } = renderRoute('/library?lens=all&preview=case-1&field=cover', http)

    const proposed = await screen.findByRole('radio', { name: /Open Library cover/u })
    await routeSettled()
    await user.click(proposed)
    if (retainSameConsideration) {
      await screen.findByText(
        'This cover comparison changed before your choice was recorded. No cover was changed.',
      )
      // The stale tap fails inline, beside the cover it came from; a stale
      // decision is not retried as it was (#1290).
      expect(recordDecision).toHaveBeenCalledOnce()
      expect(screen.getByRole('radio', { name: /Open Library cover/u })).toHaveFocus()
      expect(screen.queryByRole('dialog')).toBeNull()
      expect(screen.queryByRole('button', { name: 'Try the same choice again' })).toBeNull()
      retainSameConsideration = false
    }
    expect(
      await screen.findByText(
        'This cover comparison changed before your choice was recorded. No cover was changed.',
      ),
    ).toBeVisible()
    expect(screen.getByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    if (label.includes('retired-case')) {
      await queryClient.invalidateQueries({ queryKey: ['library'] })
      await waitFor(() =>
        expect(screen.getByRole('button', { name: 'Review current comparison' })).toHaveFocus(),
      )
      expect(screen.getAllByRole('heading', { level: 2, name: 'A Book' })).toHaveLength(1)
    }
    expect(document.body.textContent).not.toContain('Recording…')
    expect(recordDecision).toHaveBeenCalledOnce()

    await user.click(screen.getByRole('button', { name: 'Review current comparison' }))
    expect(
      await screen.findByText(
        'The current comparison could not be loaded. Choose Review current comparison to try again.',
      ),
    ).toBeVisible()
    expect(screen.getByRole('button', { name: 'Review current comparison' })).toBeEnabled()

    if (directChoice) {
      const currentAlternative = screen.getByRole('radio', {
        name: /Open Library cover/u,
      })
      expect(within(currentAlternative).getByRole('img')).toHaveAttribute(
        'src',
        expect.stringContaining(`cover_transport_ref_${'3'.repeat(64)}`),
      )
      await user.click(currentAlternative)
      await waitFor(() => expect(recordDecision).toHaveBeenCalledTimes(2))
      expect(
        screen.queryByText(
          'This cover comparison changed before your choice was recorded. No cover was changed.',
        ),
      ).toBeNull()
      expect(screen.queryByRole('button', { name: 'Review current comparison' })).toBeNull()
      if (failRecordedRefresh) {
        expect(
          await screen.findByText(
            'Your choice was recorded, but this work could not be reloaded. Choose Reload this work before choosing again.',
          ),
        ).toBeVisible()
        expect(screen.queryByRole('radio', { name: /Open Library cover/u })).toBeNull()
        const reconciliation = queryClient.getQueryData<{
          destination: string
          message: string
          detailUpdatedAt: number
        }>(reconciliationKey('case-1'))
        expect(reconciliation?.destination).toBe('cover')
        expect(reconciliation?.message).toBe(
          'Your choice was recorded, but this work could not be reloaded. Choose Reload this work before choosing again.',
        )
        expect(typeof reconciliation?.detailUpdatedAt).toBe('number')
        expect(recordDecision).toHaveBeenCalledTimes(2)
        expect(successfulDecisions).toBe(1)
        recordedRefreshAvailable = true
        await user.click(screen.getByRole('button', { name: 'Reload this work' }))
        expect(await screen.findByRole('radio', { name: /Open Library cover/u })).toBeVisible()
        await waitFor(() =>
          expect(queryClient.getQueryData(reconciliationKey('case-1'))).toBeNull(),
        )
        return
      }
      if (other) {
        expect(await screen.findByRole('button', { name: /Title.*Needs you/u })).toBeVisible()
      } else {
        expect(await screen.findByText('Review complete')).toBeVisible()
      }
      return
    }

    await user.click(screen.getByRole('button', { name: 'Review current comparison' }))
    const currentAlternative = await screen.findByRole('radio', {
      name: /Open Library cover/u,
    })
    expect(within(currentAlternative).getByRole('img')).toHaveAttribute(
      'src',
      expect.stringContaining(`cover_transport_ref_${'3'.repeat(64)}`),
    )
    expect(
      screen.queryByText(
        'This cover comparison changed before your choice was recorded. No cover was changed.',
      ),
    ).toBeNull()
    expect(recordDecision).toHaveBeenCalledOnce()
  })

  describe('a stale cover choice on an earlier build (#1742)', () => {
    const staleCover = (getCaseSuccessor: ReviewHttp['getCaseSuccessor']) => {
      const base = detail.fields[0]
      if (!base) throw new Error('cover stale fixture requires a field')
      const candidate = (suffix: string, incumbent: boolean) => ({
        artifactId: `cover_${suffix.repeat(64)}`,
        candidateKind: 'candidate' as const,
        deterministicCitations: [`citation-${suffix}`],
        deterministicRank: incumbent ? null : 0,
        deterministicRankKey: [1, 0, -960000, -800, -1200, incumbent ? 0 : 1, suffix],
        height: 1200,
        identity: { outcome: 'verified_work_match' as const },
        incumbent,
        matchState: 'same_book' as const,
        observation: null,
        originalSha256: suffix.repeat(64),
        ordinal: incumbent ? 0 : 1,
        previewSha256: suffix.repeat(64),
        reference: `cover_transport_ref_${suffix.repeat(64)}`,
        selectable: !incumbent,
        manualEligible: !incumbent,
        sourceKinds: [incumbent ? ('epub' as const) : ('open_library' as const)],
        state: incumbent ? ('excluded' as const) : ('acceptable' as const),
        width: 800,
      })
      const cover: CaseDetailView = {
        ...detail,
        id: 'case-1',
        fields: [
          {
            ...base,
            destination: 'cover' as const,
            currentValue: `cover_${'1'.repeat(64)}`,
            currentRaw: `cover_${'1'.repeat(64)}`,
            proposedValues: [{ kind: 'cover', value: `cover_${'2'.repeat(64)}` }],
            proposalId: 'proposal-case-1',
            targetFingerprint: 'fingerprint-case-1',
            coverConsideration: {
              id: `cover_consideration_${'2'.repeat(64)}`,
              choiceContexts: [],
              current: true,
              candidates: [candidate('1', true), candidate('2', false)],
              incumbent: { reference: `cover_transport_ref_${'1'.repeat(64)}`, state: 'available' },
              omissions: [],
              policy: {
                recommended_candidate_reference: `cover_transport_ref_${'2'.repeat(64)}`,
                acceptable_candidate_references: [`cover_transport_ref_${'2'.repeat(64)}`],
                status: 'recommended',
                reasons: [],
              },
              policyPreferences: {
                avoidPromotionalText: false,
                avoidTieInBranding: false,
                preferMinimalComposition: false,
              },
              policyReference: `cover_policy_${'3'.repeat(64)}`,
              providerFetching: false,
              ready: true,
              reviewerAccessRevision: null,
              reviewerEngine: null,
              reviewerModel: null,
              reviewerStatus: 'unavailable',
              reviewerUnavailableReason: null,
              targetFingerprint: 'fingerprint-case-1',
            },
          },
        ],
      }
      const http: ReviewHttp = {
        ...createHttp(),
        recordDecision: vi.fn<ReviewHttp['recordDecision']>(async () => {
          throw new ApiError(409, 'stale')
        }),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => cover),
        getCaseSuccessor,
      }
      renderRoute('/library?lens=all&preview=case-1&field=cover', http)
      return http
    }
    const openNotice = async () => {
      const user = userEvent.setup()
      const proposed = await screen.findByRole('radio', { name: /Open Library cover/u })
      await routeSettled()
      await user.click(proposed)
      const review = await screen.findByRole('button', { name: 'Review current comparison' })
      return { user, review }
    }

    it('offers the reload when the current comparison meets a newer build', async () => {
      staleCover(
        vi.fn<ReviewHttp['getCaseSuccessor']>(async () => {
          throw new BuildMismatchError()
        }),
      )
      const { user, review } = await openNotice()
      await user.click(review)
      const reload = await screen.findByRole('button', { name: 'Reload' })
      const lead = screen.getByText('The current comparison was not loaded.', { exact: false })
      expect(lead).not.toHaveAttribute('role')
      expect(lead.closest('[role="alert"]')).toBeNull()
      expect(screen.queryByRole('button', { name: 'Review current comparison' })).toBeNull()
      expect(screen.queryByText(/The current comparison could not be loaded\./u)).toBeNull()
      expect(
        screen.getByText(
          'This cover comparison changed before your choice was recorded. No cover was changed.',
        ),
      ).toBeVisible()
      await waitFor(() => expect(reload).toHaveFocus())
      expect(document.body).not.toHaveFocus()
    })

    it('keeps Review current comparison focusable while it reads', async () => {
      let release: (successor: string | null) => void = () => undefined
      staleCover(
        vi.fn<ReviewHttp['getCaseSuccessor']>(
          () =>
            new Promise((resolve) => {
              release = resolve
            }),
        ),
      )
      const { user, review } = await openNotice()
      await user.click(review)
      const loading = await screen.findByRole('button', { name: 'Loading current comparison…' })
      expect(loading).toBe(review)
      expect(loading).not.toBeDisabled()
      expect(loading).toHaveAttribute('aria-disabled', 'true')
      expect(loading).toHaveFocus()
      await act(async () => release(null))
    })
  })

  it.each(['pointer', 'keyboard'])(
    'does not carry failed same-field advancement into a manual field change via %s',
    async (input) => {
      const user = userEvent.setup()
      const titleField = detail.fields[0]
      if (!titleField) throw new Error('workspace fixture requires a title field')
      const authorsField = {
        ...titleField,
        destination: 'authors' as const,
        currentValue: 'Ada Example',
        proposalId: 'proposal-authors',
        targetFingerprint: 'fingerprint-authors',
      }
      const http: ReviewHttp = {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [titleField, authorsField],
        })),
        recordDecision: vi.fn(async () => {
          throw new ApiError(503, 'unavailable')
        }),
      }
      const scrollTo = vi.mocked(window.scrollTo)
      scrollTo.mockClear()
      const { router } = renderRoute('/library?lens=all&preview=case-1&field=title', http)
      const navigate = vi.spyOn(router, 'navigate')

      await user.click(
        await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
      )
      expect(
        await screen.findByText(
          'Your choice could not be confirmed. Choose Try the same choice again to send it once more.',
        ),
      ).toBeVisible()
      scrollTo.mockClear()
      const authors = screen.getByRole('button', { name: /Authors.*Needs you/u })
      if (input === 'pointer') await user.click(authors)
      else {
        authors.focus()
        await user.keyboard('{Enter}')
      }

      await waitFor(() => expect(authors).toHaveAttribute('aria-current', 'true'))
      await act(
        async () => await new Promise<void>((resolve) => requestAnimationFrame(() => resolve())),
      )
      expect(navigate).toHaveBeenLastCalledWith(expect.objectContaining({ resetScroll: false }))
      expect(authors).toHaveFocus()
      expect(scrollTo).not.toHaveBeenCalledWith({ top: 0 })
    },
  )

  it('keeps the page where it was when the reviewer chooses another field of the work', async () => {
    // Safari shortens the page while the field's canvas is replaced, which
    // moves it up; the position held when the field was chosen is put back (#2590).
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const authorsField = {
      ...titleField,
      destination: 'authors' as const,
      currentValue: 'Ada Example',
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [titleField, authorsField],
      })),
    }
    const scrollTo = vi.mocked(window.scrollTo)
    renderRoute('/library?lens=all&preview=case-1&field=title', http)
    const authors = await screen.findByRole('button', { name: /Authors.*Needs you/u })
    const title = screen.getByRole('button', { name: /Title.*Needs you/u })
    // The page is shortened between the choice and the new field's layout.
    let position = 687
    const scrollY = vi.spyOn(window, 'scrollY', 'get').mockImplementation(() => position)
    try {
      scrollTo.mockClear()
      // After the choice is handled (React listens at its root), before the next layout.
      document.addEventListener(
        'click',
        () => {
          position = 393
        },
        { once: true },
      )
      await user.click(authors)
      await waitFor(() => expect(authors).toHaveAttribute('aria-current', 'true'))
      expect(scrollTo).toHaveBeenCalledWith({ top: 687 })
      // Choosing the field already shown moves nothing.
      scrollTo.mockClear()
      await user.click(authors)
      expect(scrollTo).not.toHaveBeenCalled()
      // Where the page did not move, nothing is scrolled.
      position = 412
      await user.click(title)
      await waitFor(() => expect(title).toHaveAttribute('aria-current', 'true'))
      expect(scrollTo).not.toHaveBeenCalled()
    } finally {
      scrollY.mockRestore()
    }
  })

  it('preserves final completion when the reviewer moves on while a decision settles', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const recordedAuthors = {
      ...titleField,
      destination: 'authors' as const,
      needsAttention: false,
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
      humanDecision: {
        actor: 'owner',
        application: 'apply' as const,
        application_reason: null,
        decision_id: 'decision-authors',
        destination: 'authors' as const,
        occurred_at: 1,
        outcome: 'keep_current' as const,
        proposal_id: 'proposal-authors',
        review_case_id: 'case-1',
        selected_value: null,
        target_fingerprint: 'fingerprint-authors',
      },
    }
    let current: CaseDetailView = { ...detail, fields: [titleField, recordedAuthors] }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      recordDecision: vi.fn(
        // eslint-disable-next-line @typescript-eslint/no-unused-vars -- ReviewHttp includes cancellation unused by this scenario.
        async (_reviewCaseId: string, command: DecisionCommand, _signal?: AbortSignal) => {
          if (command.outcome === 'accept' && command.selectedValue === undefined) {
            throw new Error('accept command requires its selected value')
          }
          const selectedValue = command.selectedValue ?? null
          current = {
            ...detail,
            fields: [
              {
                ...titleField,
                needsAttention: false,
                humanDecision: {
                  actor: 'owner',
                  application: 'apply' as const,
                  application_reason: null,
                  decision_id: `decision-title-${command.outcome}`,
                  destination: 'title' as const,
                  occurred_at: 1,
                  outcome: command.outcome,
                  proposal_id: titleField.proposalId,
                  review_case_id: 'case-1',
                  selected_value: selectedValue,
                  target_fingerprint: titleField.targetFingerprint,
                },
              },
              recordedAuthors,
            ],
          }
          return {
            confirmation: { status: 'confirmed' as const, case: current },
            invalidation_sequences: [],
            schema_version: 'human-decision-ack-v2' as const,
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: `decision-title-${command.outcome}`,
            destination: 'title' as const,
            occurred_at: 1,
            outcome: command.outcome,
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: selectedValue,
            target_fingerprint: titleField.targetFingerprint,
          }
        },
      ),
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
    expect(await screen.findByText('Review complete')).toBeVisible()
    // The same exact current field remains voluntarily revisitable, without
    // returning to the Attention queue. A second choice is a new command.
    await user.click(screen.getByRole('button', { name: /Title.*Decided/u }))
    const replacement = await screen.findByRole('radio', {
      name: 'Choose proposed value: New title',
    })
    await user.click(replacement)
    await waitFor(() => expect(http.recordDecision).toHaveBeenCalledTimes(2))
    const [first, second] = vi.mocked(http.recordDecision).mock.calls.map(([, command]) => command)
    expect(first?.idempotencyKey).not.toBe(second?.idempotencyKey)
    await user.click(screen.getByRole('button', { name: /Title.*Decided/u }))
    expect(screen.getByRole('radio', { name: 'Choose proposed value: New title' })).toHaveAttribute(
      'aria-checked',
      'true',
    )
    expect(screen.queryByText('Queue position')).toBeNull()
  })

  it('keeps visible route focus while an uncached selected detail loads', async () => {
    const user = userEvent.setup()
    let release: ((value: CaseDetailView) => void) | undefined
    const pendingDetail = new Promise<CaseDetailView>((resolve) => {
      release = resolve
    })
    renderRoute('/library?lens=all', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => pendingDetail),
    })

    await user.click(await screen.findByRole('button', { name: /^A Book\./u }))
    expect(await screen.findByText('Loading selected work…')).toBeVisible()
    const loadingRegion = screen.getByText('Loading selected work…').closest('section')
    expect(loadingRegion).toHaveClass('workspace-detail')
    expect(loadingRegion).toHaveAttribute('data-route-focus', 'true')
    await waitFor(() => expect(loadingRegion).toHaveFocus())
    await act(async () => {
      release?.(detail)
    })
    expect(
      await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
    ).toBeVisible()
    await waitFor(() => expect(document.querySelector('[data-route-focus]')).toHaveFocus())
  })

  it('keeps a persistent control focused when selected detail becomes ready', async () => {
    const user = userEvent.setup()
    let release: ((value: CaseDetailView) => void) | undefined
    const pendingDetail = new Promise<CaseDetailView>((resolve) => {
      release = resolve
    })
    renderRoute('/library?lens=all', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => pendingDetail),
    })

    await user.click(await screen.findByRole('button', { name: /^A Book\./u }))
    const loadingRegion = screen.getByText('Loading selected work…').closest('section')
    if (!loadingRegion) throw new Error('loading detail requires a workspace region')
    await waitFor(() => expect(loadingRegion).toHaveFocus())
    const back = screen.getByRole('button', { name: 'Back to works' })
    back.focus()
    expect(back).toHaveFocus()
    await act(async () => {
      release?.(detail)
    })
    expect(
      await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
    ).toBeVisible()
    await act(
      async () => await new Promise<void>((resolve) => requestAnimationFrame(() => resolve())),
    )
    expect(back).toHaveFocus()
  })

  it('restores selected detail focus after its retry control is replaced', async () => {
    const user = userEvent.setup()
    let release: ((value: CaseDetailView) => void) | undefined
    const pendingDetail = new Promise<CaseDetailView>((resolve) => {
      release = resolve
    })
    let detailReads = 0
    renderRoute('/library?lens=all&preview=case-1&field=title', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
        detailReads += 1
        if (detailReads === 1) throw new Error('temporary selected detail failure')
        return pendingDetail
      }),
    })

    const retry = await screen.findByRole('button', { name: 'Try again' })
    await routeSettled()
    retry.focus()
    expect(retry).toHaveFocus()
    await user.click(retry)
    expect(await screen.findByText('Loading selected work…')).toBeVisible()
    // The workspace holds focus while the retry reads, not the page (#1742).
    expect(document.querySelector('#main-content .workspace-detail')).toHaveFocus()
    await act(async () => {
      release?.(detail)
    })
    expect(
      await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
    ).toBeVisible()
    await waitFor(() => expect(document.querySelector('[data-route-focus]')).toHaveFocus())
  })

  it('restores retry focus when selected detail retry fails', async () => {
    const user = userEvent.setup()
    let rejectRetry: ((error: Error) => void) | undefined
    const pendingRetry = new Promise<CaseDetailView>((_resolve, reject) => {
      rejectRetry = reject
    })
    let detailReads = 0
    renderRoute('/library?lens=all&preview=case-1&field=title', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
        detailReads += 1
        if (detailReads === 1) throw new Error('initial selected detail failure')
        return pendingRetry
      }),
    })

    const retry = await screen.findByRole('button', { name: 'Try again' })
    await routeSettled()
    retry.focus()
    await user.click(retry)
    expect(await screen.findByText('Loading selected work…')).toBeVisible()
    // The workspace holds focus while the retry reads, not the page (#1742).
    expect(document.querySelector('#main-content .workspace-detail')).toHaveFocus()
    await act(async () => {
      rejectRetry?.(new Error('retry selected detail failure'))
    })
    const remountedRetry = await screen.findByRole('button', { name: 'Try again' })
    expect(remountedRetry).toHaveFocus()
  })

  it('keeps a persistent control focused during selected detail retry', async () => {
    const user = userEvent.setup()
    let release: ((value: CaseDetailView) => void) | undefined
    const pendingDetail = new Promise<CaseDetailView>((resolve) => {
      release = resolve
    })
    let detailReads = 0
    renderRoute('/library?lens=all&preview=case-1&field=title', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
        detailReads += 1
        if (detailReads === 1) throw new Error('temporary selected detail failure')
        return pendingDetail
      }),
    })

    await user.click(await screen.findByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('Loading selected work…')).toBeVisible()
    const back = screen.getByRole('button', { name: 'Back to works' })
    back.focus()
    expect(back).toHaveFocus()
    await act(async () => {
      release?.(detail)
    })
    expect(
      await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
    ).toBeVisible()
    await act(
      async () => await new Promise<void>((resolve) => requestAnimationFrame(() => resolve())),
    )
    expect(back).toHaveFocus()
  })

  it('keeps a persistent control focused when selected detail retry fails', async () => {
    const user = userEvent.setup()
    let rejectRetry: ((error: Error) => void) | undefined
    const pendingRetry = new Promise<CaseDetailView>((_resolve, reject) => {
      rejectRetry = reject
    })
    let detailReads = 0
    renderRoute('/library?lens=all&preview=case-1&field=title', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => {
        detailReads += 1
        if (detailReads === 1) throw new Error('initial selected detail failure')
        return pendingRetry
      }),
    })

    await user.click(await screen.findByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('Loading selected work…')).toBeVisible()
    const back = screen.getByRole('button', { name: 'Back to works' })
    back.focus()
    expect(back).toHaveFocus()
    await act(async () => {
      rejectRetry?.(new Error('retry selected detail failure'))
    })
    await screen.findByRole('button', { name: 'Try again' })
    expect(back).toHaveFocus()
  })

  it('suppresses workspace decisions for a superseded case', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        current: false,
      })),
    }
    renderRoute('/library?lens=all&preview=case-1', http)

    expect(
      await screen.findByText(
        'This review is out of date. Choose the work again in Works to open the current one.',
      ),
    ).toHaveAttribute('role', 'alert')
    expect(screen.queryByRole('button', { name: /Current value/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /Specific proposed value/ })).toBeNull()
    expect(screen.queryByRole('radio')).toBeNull()
  })

  it('preserves the selected field in Library and clears it when another work is selected', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    const firstWork = library.works[0]
    if (!titleField || !firstWork) throw new Error('workspace fixture requires a field and work')
    const authorsField = {
      ...titleField,
      destination: 'authors' as const,
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
    }
    const secondWork = { ...firstWork, id: 'work-2', reviewCaseId: 'case-2', title: 'Second work' }
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => ({
        ...library,
        counts: { ...library.counts, all: 2 },
        works: [firstWork, secondWork],
      })),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) => ({
        ...detail,
        id,
        title: id === 'case-2' ? 'Second work' : detail.title,
        fields: [titleField, authorsField],
      })),
    }
    const { router } = renderRoute('/library?lens=all&preview=case-1&field=authors', http)

    expect(screen.queryByRole('link', { name: /Open full review|Open all evidence/u })).toBeNull()
    await user.click(await screen.findByRole('button', { name: /^Second work\./u }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', preview: 'case-2' }),
    )
  })

  it.each([undefined, 'starting-page'])(
    'carries the actual later Attention page through a fresh diagnostic return from %s',
    async (start) => {
      const user = userEvent.setup()
      const title = detail.fields[0]
      if (!title) throw new Error('title fixture required')
      const item = {
        id: 'case-1',
        destination: 'title' as const,
        title: 'A Book',
        authors: [],
        library: 'Books',
        mediaKind: 'epub' as const,
        notices: [],
        provenance: [],
        workAttentionCount: 1,
      }
      const target = {
        ...item,
        id: 'case-2',
        destination: 'authors' as const,
        title: 'Later attention target',
      }
      const http = createHttp()
      http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) =>
        cursor === 'later-page'
          ? { total: 2, items: [target] }
          : { total: 2, items: [item], nextCursor: 'later-page' },
      )
      http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) =>
        id === 'case-2'
          ? {
              ...detail,
              id,
              title: target.title,
              fields: [
                {
                  ...title,
                  destination: 'authors' as const,
                  currentValue: 'Later author',
                  currentRaw: 'Later author',
                },
              ],
            }
          : detail,
      )
      expect(
        (await http.getLibrary({ lens: 'all' })).works.some(
          (work) => work.reviewCaseId === target.id,
        ),
      ).toBe(false)
      expect(
        (await http.getAttention(start ? { cursor: start } : {})).items.some(
          (row) => row.id === target.id,
        ),
      ).toBe(false)
      const initial = `/library?lens=all&q=needle&cursor=library-page${start ? '&attentionCursor=starting-page' : ''}`
      const first = renderRoute(initial, http)
      await user.click(await screen.findByRole('button', { name: /^Attention/u }))
      await user.click(await screen.findByRole('button', { name: 'Load more attention' }))
      await user.click(await screen.findByRole('button', { name: /, Later attention target$/u }))
      await waitFor(() =>
        expect(first.router.state.location.search).toMatchObject({
          attentionCursor: 'later-page',
          preview: 'case-2',
          field: 'authors',
          q: 'needle',
          cursor: 'library-page',
          lens: 'all',
        }),
      )
      expect(await screen.findByRole('heading', { name: target.title })).toBeVisible()
      await user.click(screen.getByRole('link', { name: 'Evidence' }))
      await user.click(await screen.findByRole('link', { name: 'History' }))
      const emitted = first.router.state.location.href
      cleanup()
      const fresh = renderRoute(emitted, http)
      expect(fresh.queryClient).not.toBe(first.queryClient)
      await user.click(await screen.findByRole('link', { name: 'Back to work' }))
      expect(await screen.findByRole('heading', { name: target.title })).toBeVisible()
      expect(
        await screen.findByRole('radio', { name: 'Choose current value: Later author' }),
      ).toBeVisible()
      expect(fresh.router.state.location.search).toMatchObject({
        attentionCursor: 'later-page',
        field: 'authors',
        preview: 'case-2',
        q: 'needle',
        cursor: 'library-page',
      })
      cleanup()
      // Without the Attention page the case read still names the work (#1365).
      renderRoute('/library?lens=all&preview=case-2&field=authors', http)
      expect(await screen.findByRole('heading', { name: target.title })).toBeVisible()
      expect(
        await screen.findByRole('radio', { name: 'Choose current value: Later author' }),
      ).toBeVisible()
      expect(screen.queryByText('This work is not in the current list of works.')).toBeNull()
    },
  )

  it.each([undefined, 'starting-page'])(
    'retains field-specific Attention page provenance from %s and preserves ordinary field changes',
    async (start) => {
      const user = userEvent.setup()
      const title = detail.fields[0]
      if (!title) throw new Error('title fixture required')
      const item = {
        id: 'case-2',
        destination: 'title' as const,
        title: 'Split field work',
        authors: [],
        library: 'Books',
        mediaKind: 'epub' as const,
        notices: [],
        provenance: [],
        workAttentionCount: 2,
      }
      const http = createHttp()
      http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) =>
        cursor === 'later-page'
          ? { total: 2, items: [{ ...item, destination: 'authors' as const }] }
          : { total: 2, items: [item], nextCursor: 'later-page' },
      )
      http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({
        ...detail,
        id,
        fields: [title, { ...title, destination: 'authors' as const }],
      }))
      const { router } = renderRoute(
        `/library?lens=all&attention=open${start ? '&attentionCursor=starting-page' : ''}`,
        http,
      )
      await user.click(
        await screen.findByRole('button', { name: /^Title · .*, Split field work$/u }),
      )
      await waitFor(() => expect(router.state.location.search.attentionCursor).toBe(start))
      expect(router.state.location.search.attention).toBeUndefined()
      await act(async () => router.history.back())
      expect(await screen.findByLabelText('Attention queue')).toBeVisible()
      await user.click(await screen.findByRole('button', { name: 'Load more attention' }))
      await user.click(
        await screen.findByRole('button', { name: /^Authors · .*, Split field work$/u }),
      )
      await waitFor(() =>
        expect(router.state.location.search).toMatchObject({
          attentionCursor: 'later-page',
          field: 'authors',
        }),
      )
      await user.click(await screen.findByRole('button', { name: /^Title/u }))
      await waitFor(() =>
        expect(router.state.location.search).toMatchObject({
          attentionCursor: 'later-page',
          field: 'title',
        }),
      )
    },
  )

  it.each(['ready', 'absent', 'failed', 'persistent'] as const)(
    'settles the newly anchored work from its case read whatever its Attention page says: %s',
    async (outcome) => {
      const user = userEvent.setup()
      const title = detail.fields[0]
      if (!title) throw new Error('title fixture required')
      const firstItem = {
        id: 'case-1',
        destination: 'title' as const,
        title: 'A Book',
        authors: [],
        library: 'Books',
        mediaKind: 'epub' as const,
        notices: [],
        provenance: [],
        workAttentionCount: 1,
      }
      const target = { ...firstItem, id: 'case-2', title: 'Anchored target' }
      type Page = Awaited<ReturnType<ReviewHttp['getAttention']>>
      let settle: ((value: Page) => void) | undefined
      let fail: ((error: Error) => void) | undefined
      let releaseDetail: (() => void) | undefined
      const detailRead = new Promise<void>((resolve) => (releaseDetail = resolve))
      let laterReads = 0
      const http = createHttp()
      http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) => {
        if (cursor !== 'later-page')
          return { total: 2, items: [firstItem], nextCursor: 'later-page' }
        laterReads += 1
        if (laterReads === 1) return { total: 2, items: [target] }
        return new Promise<Page>((resolve, reject) => {
          settle = resolve
          fail = reject
        })
      })
      http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => {
        if (id !== 'case-2') return detail
        await detailRead
        return {
          ...detail,
          id,
          title: target.title,
          fields: [{ ...title, currentValue: 'Anchored choice' }],
        }
      })
      renderRoute('/library?lens=all&attention=open', http)
      await waitFor(() => expect(screen.getByRole('heading', { name: 'Attention' })).toHaveFocus())
      await user.click(await screen.findByRole('button', { name: 'Load more attention' }))
      const row = await screen.findByRole('button', { name: /, Anchored target$/u })
      row.focus()
      await user.keyboard('{Enter}')
      const loading = await screen.findByText('Loading selected work…')
      const workspace = loading.closest('section')
      await waitFor(() => expect(workspace).toHaveFocus())
      const search = screen.getByRole('searchbox')
      if (outcome === 'persistent') search.focus()
      await act(async () => {
        if (outcome === 'failed') fail?.(new Error('anchored identity unavailable'))
        else settle?.({ total: 2, items: outcome === 'absent' ? [] : [target] })
      })
      // Until the case read settles, the work is loading, never absent (#1365).
      expect(screen.getByText('Loading selected work…')).toBeVisible()
      expect(screen.queryByText('This work is not in the current list of works.')).toBeNull()
      expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
      expect(
        screen.queryByRole('radio', { name: 'Choose current value: Anchored choice' }),
      ).toBeNull()
      await act(async () => releaseDetail?.())
      const heading = await screen.findByRole('heading', { name: target.title })
      expect(
        await screen.findByRole('radio', { name: 'Choose current value: Anchored choice' }),
      ).toBeVisible()
      if (outcome === 'persistent') expect(search).toHaveFocus()
      else await waitFor(() => expect(heading.closest('[data-route-focus]')).toHaveFocus())
    },
  )

  it('settles the newly anchored work after Try again reads its failed case and Attention again: retry', async () => {
    const user = userEvent.setup()
    const title = detail.fields[0]
    if (!title) throw new Error('title fixture required')
    const firstItem = {
      id: 'case-1',
      destination: 'title' as const,
      title: 'A Book',
      authors: [],
      library: 'Books',
      mediaKind: 'epub' as const,
      notices: [],
      provenance: [],
      workAttentionCount: 1,
    }
    const target = { ...firstItem, id: 'case-2', title: 'Anchored target' }
    type Page = Awaited<ReturnType<ReviewHttp['getAttention']>>
    let settle: ((value: Page) => void) | undefined
    let fail: ((error: Error) => void) | undefined
    let laterReads = 0
    let caseReads = 0
    const http = createHttp()
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) => {
      if (cursor !== 'later-page') return { total: 2, items: [firstItem], nextCursor: 'later-page' }
      laterReads += 1
      if (laterReads === 1) return { total: 2, items: [target] }
      return new Promise<Page>((resolve, reject) => {
        settle = resolve
        fail = reject
      })
    })
    // The anchored case's own read fails twice, then recovers.
    http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => {
      if (id !== 'case-2') return detail
      caseReads += 1
      if (caseReads < 3) throw new ApiError(503, 'unavailable')
      return {
        ...detail,
        id,
        title: target.title,
        fields: [{ ...title, currentValue: 'Anchored choice' }],
      }
    })
    renderRoute('/library?lens=all&attention=open', http)
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Attention' })).toHaveFocus())
    await user.click(await screen.findByRole('button', { name: 'Load more attention' }))
    const row = await screen.findByRole('button', { name: /, Anchored target$/u })
    row.focus()
    await user.keyboard('{Enter}')
    await screen.findByText('Loading selected work…')
    await act(async () => fail?.(new Error('anchored identity unavailable')))
    const retry = await screen.findByRole('button', { name: 'Try again' })
    retry.focus()
    await user.click(retry)
    await waitFor(() => expect(laterReads).toBe(3))
    await waitFor(() => expect(caseReads).toBe(2))
    await act(async () => fail?.(new Error('still unavailable')))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Try again' })).toHaveFocus())
    await user.keyboard('{Enter}')
    await waitFor(() => expect(laterReads).toBe(4))
    await act(async () => settle?.({ total: 2, items: [target] }))
    const heading = await screen.findByRole('heading', { name: target.title })
    expect(
      await screen.findByRole('radio', { name: 'Choose current value: Anchored choice' }),
    ).toBeVisible()
    expect(caseReads).toBe(3)
    await waitFor(() => expect(heading.closest('[data-route-focus]')).toHaveFocus())
  })

  it.each(['not_found', 'pending'])(
    'calls an off-page work unavailable only once its case read fails: %s',
    async (state) => {
      const http = createHttp()
      http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async () => {
        if (state === 'pending') return new Promise<CaseDetailView>(() => undefined)
        throw new ApiError(404, 'not_found')
      })
      renderRoute('/library?lens=all&preview=missing-case', http)
      if (state === 'pending') {
        // The Library result has settled without it, but its own read has not (#1365).
        expect(await screen.findByRole('button', { name: /^A Book\./u })).toBeVisible()
        expect(await screen.findByText('Loading selected work…')).toBeVisible()
        expect(screen.queryByText(/not in the current list of works/u)).toBeNull()
      } else
        expect(
          await screen.findByText('This work is not in the current list of works.'),
        ).toBeVisible()
      expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
      expect(screen.queryByText(/This review is out of date/u)).toBeNull()
      expect(http.getCaseDetail).toHaveBeenCalledWith(
        'missing-case',
        expect.any(AbortSignal),
        'foreground',
      )
    },
  )

  it.each(['before', 'after'] as const)(
    'recovers and paginates the contextual attention queue with the open-focus frames %s the retry',
    async (frames) => {
      const user = userEvent.setup()
      let calls = 0
      const item = {
        id: 'case-1',
        destination: 'title' as const,
        title: 'A Book',
        authors: [],
        library: 'Books',
        mediaKind: 'epub' as const,
        classificationReason: 'Canonical library attention reason',
        notices: ['internal-library-notice'],
        provenance: [],
        workAttentionCount: 1,
      }
      const http: ReviewHttp = {
        ...createHttp(),
        getAttention: vi.fn(async (search: AttentionSearch) => {
          calls += 1
          if (calls === 1) throw new Error('temporary attention failure')
          return search.cursor
            ? { total: 2, items: [{ ...item, id: 'case-2', title: 'Second queued work' }] }
            : { total: 2, nextCursor: 'next', items: [item] }
        }),
      }
      renderRoute('/library?lens=all', http)

      const open = await screen.findByRole('button', { name: /Attention/ })
      // The rail takes focus two frames after opening; hold those frames so
      // the retry lands on a chosen side of them (#1399).
      const queued = new Map<number, FrameRequestCallback>()
      let nextFrame = 0
      vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
        queued.set(++nextFrame, callback)
        return nextFrame
      })
      vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((id) => {
        queued.delete(id)
      })
      const runFrames = async () =>
        await act(async () => {
          for (const callback of queued.values()) callback(0)
          queued.clear()
        })
      await user.click(open)
      const retry = await screen.findByRole('button', { name: 'Try again' })
      const rail = screen.getByLabelText('Attention queue')
      if (frames === 'before') {
        await runFrames()
        expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus()
      }
      await user.click(retry)
      expect(await within(rail).findByText('A Book')).toBeVisible()
      if (frames === 'after') await runFrames()
      await waitFor(() =>
        expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus(),
      )
      expect(within(rail).getByText(/Canonical library attention reason/u)).toBeVisible()
      expect(within(rail).queryByText('internal-library-notice')).toBeNull()
      await user.click(screen.getByRole('button', { name: 'Load more attention' }))
      expect(await screen.findByText('Second queued work')).toBeVisible()
      expect(http.getAttention).toHaveBeenLastCalledWith(
        { cursor: 'next' },
        expect.any(AbortSignal),
        'foreground',
      )
    },
  )

  it('keeps focus on Try again when an Attention retry fails again (#1288)', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getAttention: vi.fn(async () => {
        throw new Error('attention stays unavailable')
      }),
    }
    renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    await waitFor(() =>
      expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus(),
    )
    await user.click(await within(rail).findByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(http.getAttention).toHaveBeenCalledTimes(2))
    // The button is gone while it reads and back when the read fails again;
    // focus returns to it rather than falling to the page.
    await waitFor(() =>
      expect(within(rail).getByRole('button', { name: 'Try again' })).toHaveFocus(),
    )
    expect(document.body).not.toHaveFocus()
  })

  it('offers a reload, not another try, when the Attention queue meets a newer build', async () => {
    const http: ReviewHttp = {
      ...createHttp(),
      getAttention: vi.fn(async () => {
        throw new BuildMismatchError()
      }),
    }
    renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    const lead = await within(rail).findByText('Attention was not loaded.', { exact: false })
    expect(lead).toBeVisible()
    expect(lead).not.toHaveAttribute('role')
    expect(within(rail).getByRole('button', { name: 'Reload' })).toBeVisible()
    expect(within(rail).queryByText(/Attention could not be loaded\./u)).toBeNull()
    expect(within(rail).queryByRole('button', { name: 'Try again' })).toBeNull()
  })

  it('moves focus to Reload when an Attention retry meets a newer build (#1399)', async () => {
    const user = userEvent.setup()
    let calls = 0
    const http: ReviewHttp = {
      ...createHttp(),
      getAttention: vi.fn(async () => {
        calls += 1
        if (calls === 1) throw new Error('temporary attention failure')
        throw new BuildMismatchError()
      }),
    }
    renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    await waitFor(() =>
      expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus(),
    )
    await user.click(await within(rail).findByRole('button', { name: 'Try again' }))
    // The retry removes Try again; the failed read focuses the control that
    // replaces it, which on a newer build is the reload.
    await waitFor(() => expect(within(rail).getByRole('button', { name: 'Reload' })).toHaveFocus())
    expect(document.body).not.toHaveFocus()
    expect(within(rail).queryByRole('button', { name: 'Try again' })).toBeNull()
  })

  it('offers a reload, not another try, when more attention meets a newer build', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getAttention: vi.fn(async (search: AttentionSearch) => {
        if (search.cursor) throw new BuildMismatchError()
        return {
          total: 2,
          nextCursor: 'next',
          items: [
            {
              id: 'case-1',
              destination: 'title' as const,
              title: 'A Book',
              authors: [],
              library: 'Books',
              mediaKind: 'epub' as const,
              classificationReason: 'Canonical library attention reason',
              notices: [],
              provenance: [],
              workAttentionCount: 1,
            },
          ],
        }
      }),
    }
    renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    await user.click(await within(rail).findByRole('button', { name: 'Load more attention' }))
    const lead = await within(rail).findByText('More attention was not loaded.', { exact: false })
    expect(lead).toBeVisible()
    expect(lead).not.toHaveAttribute('role')
    expect(within(rail).getByRole('button', { name: 'Reload' })).toBeVisible()
    expect(within(rail).getByText('A Book')).toBeVisible()
    expect(within(rail).queryByText(/More attention could not be loaded\./u)).toBeNull()
    expect(within(rail).queryByRole('button', { name: 'Try again' })).toBeNull()
  })

  it('keeps Try again when more attention fails for another reason', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getAttention: vi.fn(async (search: AttentionSearch) => {
        if (search.cursor) throw new ApiError(503, 'unavailable')
        return {
          total: 2,
          nextCursor: 'next',
          items: [
            {
              id: 'case-1',
              destination: 'title' as const,
              title: 'A Book',
              authors: [],
              library: 'Books',
              mediaKind: 'epub' as const,
              classificationReason: 'Canonical library attention reason',
              notices: [],
              provenance: [],
              workAttentionCount: 1,
            },
          ],
        }
      }),
    }
    renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    await user.click(await within(rail).findByRole('button', { name: 'Load more attention' }))
    const alert = await within(rail).findByRole('alert')
    expect(alert).toHaveTextContent(
      /^More attention could not be loaded\. If trying again does not help, restart Mechanical Librarian\. Try again$/u,
    )
    expect(within(alert).getByRole('button', { name: 'Try again' })).toBeVisible()
    expect(within(rail).queryByRole('button', { name: 'Reload' })).toBeNull()
  })

  it.each(['success', 'mismatch'] as const)(
    'moves focus to what replaces a load-more Try again after a %s (#1742)',
    async (outcome) => {
      const user = userEvent.setup()
      const row = (id: string, title: string) => ({
        id,
        destination: 'title' as const,
        title,
        authors: [],
        library: 'Books',
        mediaKind: 'epub' as const,
        classificationReason: 'Canonical library attention reason',
        notices: [],
        provenance: [],
        workAttentionCount: 1,
      })
      let more = 0
      const http: ReviewHttp = {
        ...createHttp(),
        getAttention: vi.fn(async (search: AttentionSearch) => {
          if (!search.cursor)
            return { total: 2, nextCursor: 'next', items: [row('case-1', 'A Book')] }
          more += 1
          if (more === 1) throw new ApiError(503, 'unavailable')
          if (outcome === 'mismatch') throw new BuildMismatchError()
          return { total: 2, items: [row('case-2', 'Second queued work')] }
        }),
      }
      renderRoute('/library?lens=all&attention=open', http)
      const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
      await user.click(await within(rail).findByRole('button', { name: 'Load more attention' }))
      const alert = await within(rail).findByRole('alert')
      await user.click(within(alert).getByRole('button', { name: 'Try again' }))
      if (outcome === 'success') {
        // The retry runs as a Load more press, so the first row it adds takes focus (#1284).
        await waitFor(() =>
          expect(within(rail).getByRole('button', { name: /Second queued work$/u })).toHaveFocus(),
        )
      } else {
        const reload = await within(rail).findByRole('button', {
          name: 'Reload',
        })
        await waitFor(() => expect(reload).toHaveFocus())
        const lead = within(rail).getByText('More attention was not loaded.', { exact: false })
        expect(lead).not.toHaveAttribute('role')
        expect(lead.closest('[role="alert"]')).toBeNull()
      }
      expect(document.body).not.toHaveFocus()
    },
  )

  it.each(['Close', 'toggle', 'Escape'] as const)(
    'cancels the opening reveal when %s closes the rail before it runs (#1563)',
    async (closer) => {
      const user = userEvent.setup()
      renderRoute('/library?lens=all', createHttp())
      const toggle = await screen.findByRole('button', { name: /Attention/ })
      await routeSettled()
      // The rail reveals its heading two frames after opening; hold those
      // frames so the closer lands before them, as a fast owner's can.
      const queued = new Map<number, FrameRequestCallback>()
      let nextFrame = 0
      vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
        queued.set(++nextFrame, callback)
        return nextFrame
      })
      vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((id) => {
        queued.delete(id)
      })
      const runFrames = () => {
        for (const callback of queued.values()) callback(0)
        queued.clear()
      }
      // setup.ts stubs scrollIntoView on the prototype; count calls per element.
      const scrollsOf = (element: Element) =>
        vi
          .mocked(Element.prototype.scrollIntoView)
          .mock.contexts.filter((context) => context === element).length
      const railGone = async () => {
        await waitFor(() =>
          expect(screen.queryByRole('complementary', { name: 'Attention queue' })).toBeNull(),
        )
        act(runFrames)
      }

      // Positive control: left alone, the frames reveal the heading.
      await user.click(toggle)
      let rail = await screen.findByRole('complementary', { name: 'Attention queue' })
      let heading = within(rail).getByRole('heading', { name: 'Attention' })
      act(runFrames)
      expect(heading).toHaveFocus()
      expect(scrollsOf(heading)).toBe(1)
      await user.click(within(rail).getByRole('button', { name: 'Close' }))
      await railGone()
      await waitFor(() => expect(toggle).toHaveFocus())

      await user.click(toggle)
      rail = await screen.findByRole('complementary', { name: 'Attention queue' })
      heading = within(rail).getByRole('heading', { name: 'Attention' })
      const focused = vi.spyOn(heading, 'focus')
      expect(queued.size).toBeGreaterThan(0)
      if (closer === 'Close') {
        const close = within(rail).getByRole('button', { name: 'Close' })
        close.focus()
        fireEvent.click(close)
      } else if (closer === 'toggle') fireEvent.click(toggle)
      else {
        rail.focus()
        fireEvent.keyDown(rail, { key: 'Escape' })
      }
      act(runFrames)
      expect(focused).not.toHaveBeenCalled()
      expect(scrollsOf(heading)).toBe(0)
      await railGone()
      // Every closer hands focus back to the toggle, the toggle included,
      // rather than leaving it on the Library controls that route-ready focus
      // moves to first (#1566).
      await waitFor(() => expect(toggle).toHaveFocus())
      expect(focused).not.toHaveBeenCalled()
      expect(scrollsOf(heading)).toBe(0)
    },
  )

  it('leaves focus where the owner moved it in the rail when the opening reveal runs late (#1742)', async () => {
    const user = userEvent.setup()
    renderRoute('/library?lens=all', createHttp())
    const toggle = await screen.findByRole('button', { name: /Attention/ })
    await routeSettled()
    // A slow page can run the reveal's two frames after the owner has already
    // moved into the rail, as a Load more whose page lands first does.
    const queued = new Map<number, FrameRequestCallback>()
    let nextFrame = 0
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
      queued.set(++nextFrame, callback)
      return nextFrame
    })
    vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((id) => {
      queued.delete(id)
    })
    const runFrames = () => {
      // The reveal queues its second frame from its first.
      while (queued.size) {
        const callbacks = [...queued.values()]
        queued.clear()
        for (const callback of callbacks) callback(0)
      }
    }
    await user.click(toggle)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    const heading = within(rail).getByRole('heading', { name: 'Attention' })
    // Tab from the toggle reaches the rail's first control, its Close.
    const close = within(rail).getByRole('button', { name: 'Close' })
    act(() => close.focus())
    expect(queued.size).toBeGreaterThan(0)
    act(runFrames)
    expect(close).toHaveFocus()
    expect(heading).not.toHaveFocus()
  })

  it.each([
    ['wide, with no selection', '/library?lens=all', false],
    ['wide, with a selected work', '/library?lens=all&preview=case-1', false],
    ['760px and below, with a selected work', '/library?lens=all&preview=case-1', true],
  ] as const)(
    'returns focus as Close does when the toggle closes the rail, %s (#1566)',
    async (_layout, path, narrow) => {
      if (narrow) {
        const previousMatchMedia = window.matchMedia
        vi.stubGlobal('matchMedia', (query: string) => ({
          matches: query === '(max-width: 760px)' || query === '(max-width: 1024px)',
          media: query,
          onchange: null,
          addEventListener: vi.fn(),
          removeEventListener: vi.fn(),
          addListener: vi.fn(),
          removeListener: vi.fn(),
          dispatchEvent: vi.fn(() => true),
        }))
        onTestFinished(() => {
          vi.stubGlobal('matchMedia', previousMatchMedia)
        })
      }
      const user = userEvent.setup()
      renderRoute(path, createHttp())
      const toggle = await screen.findByRole('button', { name: /Attention/ })
      await routeSettled()
      const queued = new Map<number, FrameRequestCallback>()
      let nextFrame = 0
      vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
        queued.set(++nextFrame, callback)
        return nextFrame
      })
      vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((id) => {
        queued.delete(id)
      })
      const runFrames = () => {
        for (const callback of queued.values()) callback(0)
        queued.clear()
      }

      await user.click(toggle)
      const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
      const heading = within(rail).getByRole('heading', { name: 'Attention' })
      act(runFrames)
      expect(heading).toHaveFocus()
      await user.click(toggle)
      await waitFor(() =>
        expect(screen.queryByRole('complementary', { name: 'Attention queue' })).toBeNull(),
      )
      act(runFrames)
      // Like Close and Escape, the toggle keeps focus, except at 760px and
      // below, where closing reveals the selected work and focus goes to it.
      const work = document.querySelector('.selected-work-header')
      if (path.includes('preview')) expect(work).toBeInstanceOf(HTMLElement)
      await waitFor(() => expect(narrow ? work : toggle).toHaveFocus())
      expect(document.querySelector('header.library-header')).not.toHaveFocus()
      if (!narrow && work) expect(work).not.toHaveFocus()
    },
  )

  it('uses the review-case identity for workspace selection and advances through the frozen attention cohort', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    const firstWork = library.works[0]
    if (!titleField) throw new Error('detail fixture requires a title field')
    if (!firstWork) throw new Error('library fixture requires a work')
    const selectedLibrary: LibraryView = {
      ...library,
      works: [{ ...firstWork, id: 'work-identity-is-not-case-identity' }],
    }
    const settled: CaseDetailView = {
      ...detail,
      fields: [
        {
          ...titleField,
          needsAttention: false,
          humanDecision: {
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'decision-identity',
            destination: 'title' as const,
            occurred_at: 1,
            outcome: 'keep_current',
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: null,
            target_fingerprint: titleField.targetFingerprint,
          },
        },
      ],
    }
    let current = detail
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => selectedLibrary),
      getAttention: vi.fn(async () => ({
        total: 2,
        items: [
          {
            id: 'case-1',
            destination: 'title' as const,
            title: 'A Book',
            authors: [],
            library: 'Books',
            mediaKind: 'epub' as const,
            notices: [],
            provenance: ['Local catalogue'],
            workAttentionCount: 1,
          },
          {
            id: 'case-2',
            destination: 'authors' as const,
            title: 'Off-page successor',
            authors: ['Ada Example'],
            library: 'Project Gutenberg',
            mediaKind: 'm4b' as const,
            notices: [],
            provenance: ['Project Gutenberg record'],
            workAttentionCount: 1,
          },
        ],
      })),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) =>
        id === 'case-2' ? { ...detail, id, title: 'Off-page successor' } : current,
      ),
      recordDecision: vi.fn(async () => {
        current = settled
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner',
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-identity',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: titleField.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: titleField.targetFingerprint,
        }
      }),
    }
    const { router } = renderRoute('/library?lens=all', http)

    expect(screen.queryByRole('link', { name: 'Attention' })).toBeNull()
    await user.click(await screen.findByRole('button', { name: /^A Book\./u }))
    const currentValue = (await screen.findByText('Old title')).closest('button')
    if (!currentValue)
      throw new Error('workspace fixture requires a current-value decision control')
    await user.click(currentValue)

    expect(await screen.findByText('Review complete')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Review next work' }))
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'all',
        preview: 'case-2',
        field: 'authors',
      }),
    )
    expect(await screen.findByRole('heading', { name: 'Off-page successor' })).toBeVisible()
    expect(http.getCaseDetail).toHaveBeenCalledWith('case-1', expect.any(AbortSignal), 'foreground')
    // The next work was warmed while this one was open, and opened from it (#2117).
    expect(vi.mocked(http.getCaseDetail).mock.calls.filter(([id]) => id === 'case-2')).toEqual([
      ['case-2', expect.any(AbortSignal), 'background'],
    ])
  })

  it.each([
    { queue: 'its last page', offered: 'earlier' },
    { queue: 'more pages', offered: 'later' },
    { queue: 'a later page', offered: 'earlier' },
    { queue: 'a later page whose start fails once', offered: 'earlier' },
    { queue: 'a later page, nothing before it', offered: null },
  ])(
    'offers another work that still asks when the queue is on $queue',
    async ({ queue, offered }) => {
      const more = queue === 'more pages'
      const paged = queue.startsWith('a later page')
      let fails = queue.endsWith('fails once')
      const user = userEvent.setup()
      const titleField = detail.fields[0]
      if (!titleField) throw new Error('attention queue fixture requires a title field')
      const current = { ...detail, id: 'case-1', current: true, fields: [titleField] }
      const settled = {
        ...current,
        fields: [
          {
            ...titleField,
            needsDecision: false,
            choices: [
              { kind: 'current' as const, value: 'Old title', support: [], selected: true },
            ],
          },
        ],
      }
      const asking = (id: string, title: string) => ({
        id,
        destination: 'title' as const,
        title,
        authors: [],
        library: 'Books',
        mediaKind: 'epub' as const,
        notices: [],
        provenance: [],
        workAttentionCount: 1,
      })
      const earlier = asking('case-earlier', 'Earlier queue work')
      const later = asking('case-later', 'Later queue work')
      let decided = false
      const http: ReviewHttp = {
        ...createHttp(),
        getAttention: vi.fn(async (search: { cursor?: string }) => {
          const own = decided ? [] : [asking('case-1', 'A Book')]
          const total = (decided ? 0 : 1) + (offered === null ? 0 : more ? 2 : 1)
          if (search.cursor === 'later') return { total, items: [later] }
          if (search.cursor === 'own') return { total, items: own }
          if (paged && fails) {
            fails = false
            throw new Error('the start of the queue was not read')
          }
          return {
            total,
            items: [...(offered === null ? [] : [earlier]), ...(paged ? [] : own)],
            ...(more ? { nextCursor: 'later' } : {}),
          }
        }),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) =>
          id === 'case-1' ? (decided ? settled : current) : { ...current, id },
        ),
        recordDecision: vi.fn(async () => {
          decided = true
          return {
            confirmation: { status: 'confirmed' as const, case: settled },
            invalidation_sequences: [],
            schema_version: 'human-decision-ack-v2' as const,
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'decision-last-in-queue',
            destination: 'title' as const,
            occurred_at: 1,
            outcome: 'keep_current' as const,
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: null,
            target_fingerprint: titleField.targetFingerprint,
          }
        }),
      }
      const { queryClient, router } = renderRoute(
        `/library?lens=needs_attention&attention=open&preview=case-1&field=title${paged ? '&attentionCursor=own' : ''}`,
        http,
      )
      await screen.findByRole('button', { name: paged ? /, A Book$/u : /, Earlier queue work$/u })
      if (paged) {
        // The queue's start as read earlier, with a work decided since.
        queryClient.setQueryData(['attention', 'workspace', null, null], {
          pages: [{ items: [asking('case-decided', 'Decided work')] }],
          pageParams: [undefined],
        })
        // The start is read only once this work is complete.
        expect(http.getAttention).toHaveBeenCalledOnce()
      }
      await user.click(
        await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
      )
      expect(await screen.findByText('Review complete')).toBeVisible()
      if (offered === null) {
        expect(await screen.findByText('No other work needs you.')).toBeVisible()
        expect(screen.queryByRole('button', { name: 'Review next work' })).toBeNull()
        expect(vi.mocked(http.getCaseDetail).mock.calls.map(([id]) => id)).not.toContain(
          'case-decided',
        )
        return
      }
      if (queue.endsWith('fails once'))
        await user.click(await screen.findByRole('button', { name: 'Try again' }))
      const next = await screen.findByRole('button', { name: 'Review next work' })
      expect(screen.queryByText('No other work needs you.')).toBeNull()
      await user.click(next)
      await waitFor(() =>
        expect(router.state.location.search).toMatchObject({ preview: `case-${offered}` }),
      )
      expect(router.state.location.search.attentionCursor).toBe(more ? 'later' : undefined)
    },
  )

  it('retains completion identity and a return path after the completed work leaves its lens', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    const firstWork = library.works[0]
    if (!titleField || !firstWork)
      throw new Error('completion fixture requires a work and title field')
    const settled: CaseDetailView = {
      ...detail,
      fields: [
        {
          ...titleField,
          needsAttention: false,
          humanDecision: {
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'decision-complete',
            destination: 'title' as const,
            occurred_at: 1,
            outcome: 'keep_current',
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: null,
            target_fingerprint: titleField.targetFingerprint,
          },
        },
      ],
    }
    const successor = {
      id: 'case-2',
      destination: 'authors' as const,
      title: 'Next work',
      authors: [],
      library: 'Books',
      mediaKind: 'epub' as const,
      notices: [],
      provenance: [],
      workAttentionCount: 1,
    }
    let current = detail
    let libraryReads = 0
    let summaryReads = 0
    let attentionReads = 0
    const http: ReviewHttp = {
      ...createHttp(),
      // The lens=all read is the library summary; it is counted on its own.
      getLibrary: vi.fn(async (search: LibrarySearch) =>
        search.lens === 'all'
          ? (summaryReads++, library)
          : ++libraryReads === 1
            ? { ...library, lens: 'needs_attention' as const }
            : {
                ...library,
                lens: 'needs_attention' as const,
                counts: {
                  attention: 1,
                  all: 1,
                  clear: 0,
                  notMatched: 0,
                  failed: 0,
                  flagged: 0,
                  new: 0,
                },
                works: [],
              },
      ),
      getAttention: vi.fn(async () =>
        ++attentionReads === 1
          ? {
              total: 2,
              items: [
                {
                  ...successor,
                  id: 'case-1',
                  destination: 'title' as const,
                  title: firstWork.title,
                },
                successor,
              ],
            }
          : { total: 1, items: [successor] },
      ),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      recordDecision: vi.fn(async () => {
        current = settled
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [90, 91, 92],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner',
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-complete',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: titleField.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: titleField.targetFingerprint,
        }
      }),
    }
    const updates = createLiveStream()
    renderRoute('/library?lens=needs_attention&preview=case-1&field=title', http, updates)

    await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
    const complete = (await screen.findByText('Review complete')).closest('article')
    if (!complete) throw new Error('completion boundary is required')
    expect(within(complete).getByRole('heading', { name: 'Review complete' })).toBeVisible()
    expect(screen.getByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    expect(screen.getByRole('button', { name: 'Review next work' })).toBeVisible()

    await user.click(screen.getByRole('button', { name: /Title.*Old title/u }))
    expect(await screen.findByRole('button', { name: 'Back to completion' })).toBeVisible()
    // A recorded exact-current field is no longer Attention work, but retains
    // the same eligible choices for a voluntary append-only replacement.
    expect(screen.getByRole('radio', { name: 'Choose current value: Old title' })).toHaveAttribute(
      'aria-checked',
      'true',
    )
    expect(screen.getByRole('radio', { name: 'Choose proposed value: New title' })).toBeVisible()
    expect(screen.queryByText('Queue position')).toBeNull()
    expect(screen.queryByText('This field needs your choice.')).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Back to completion' }))
    expect(await screen.findByText('Review complete')).toBeVisible()
    // The authoritative decision refreshes its visible aggregates once. Its
    // own later announcement is still recognised rather than causing a second
    // read.
    await act(async () => {
      updates.announce({ sequence: 91, subject: 'case-1', topic: 'library' })
    })
    expect([libraryReads, summaryReads, attentionReads]).toEqual([2, 2, 2])
    // The stream echo is still settled on exit after the immediate aggregate
    // refresh, and the completed work is gone from the lens.
    await user.click(screen.getByRole('button', { name: 'Back to works' }))
    expect(await screen.findByText('No works here.')).toBeVisible()
    await waitFor(() => expect([libraryReads, summaryReads, attentionReads]).toEqual([3, 3, 3]))
  })

  it('never lets a retained rail prune the next search queue when a review completes', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('completion fixture requires a title field')
    const decision = {
      actor: 'owner',
      application: 'apply' as const,
      application_reason: null,
      decision_id: 'decision-complete',
      destination: 'title' as const,
      occurred_at: 1,
      outcome: 'keep_current' as const,
      proposal_id: titleField.proposalId,
      review_case_id: 'case-1',
      selected_value: null,
      target_fingerprint: titleField.targetFingerprint,
    }
    const settled: CaseDetailView = {
      ...detail,
      fields: [{ ...titleField, needsAttention: false, humanDecision: decision }],
    }
    const item = (id: string, destination: TargetDestination, title: string) => ({
      id,
      destination,
      title,
      authors: [],
      library: 'Books',
      mediaKind: 'epub' as const,
      notices: [],
      provenance: [],
      workAttentionCount: 1,
    })
    const earlier = item('case-2', 'authors', 'Earlier queue work')
    type Page = Awaited<ReturnType<ReviewHttp['getAttention']>>
    const searched: ((page: Page) => void)[] = []
    let current = detail
    const http: ReviewHttp = {
      ...createHttp(),
      getAttention: vi.fn<ReviewHttp['getAttention']>(async ({ q }) =>
        q
          ? new Promise<Page>((resolve) => searched.push(resolve))
          : { total: 2, items: [earlier, item('case-1', 'title', 'A Book')] },
      ),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      recordDecision: vi.fn(async () => {
        current = settled
        return {
          ...decision,
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [90],
          schema_version: 'human-decision-ack-v2' as const,
        }
      }),
    }
    const { router } = renderRoute(
      '/library?lens=all&attention=open&preview=case-1&field=title',
      http,
    )
    const choose = await screen.findByRole('radio', { name: 'Choose current value: Old title' })
    await screen.findByRole('button', { name: /, Earlier queue work$/u })
    await act(async () =>
      router.navigate({
        to: '/library',
        search: {
          lens: 'all',
          attention: 'open',
          preview: 'case-1',
          field: 'title',
          q: 'later',
        },
      }),
    )
    await waitFor(() =>
      expect(screen.getByLabelText('Attention queue')).toHaveAttribute('aria-busy', 'true'),
    )
    // The retained rail ranks the earlier search's work ahead of this one.
    await user.click(choose)
    expect(await screen.findByText('Review complete')).toBeVisible()
    await act(async () => searched.forEach((resolve) => resolve({ total: 1, items: [earlier] })))
    expect(await screen.findByRole('button', { name: 'Review next work' })).toBeVisible()
  })

  const renderLaterPageProviderRetry = () => {
    const predecessor = { ...detail, id: 'case-1', current: true }
    const successor: CaseDetailView = {
      ...detail,
      id: 'case-2',
      current: true,
      title: 'Recovered work',
      fields: detail.fields.map((field) => ({ ...field, needsAttention: false })),
    }
    const unrelated: CaseDetailView = {
      ...detail,
      id: 'case-3',
      target: { ...detail.target, item: 'Other work' },
      title: 'Other work',
    }
    let libraryReads = 0
    const http: ReviewHttp = {
      ...createHttp(),
      // The lens=all read is the library summary, not this route's page.
      getLibrary: vi.fn(async (search: LibrarySearch) =>
        search.lens === 'all'
          ? library
          : ++libraryReads === 1
            ? {
                ...library,
                lens: 'needs_attention' as const,
                works: library.works.map((work) => ({
                  ...work,
                  preparationOutcomes: [
                    {
                      companionIsbn: false,
                      anchored: false,
                      coverOnly: false,
                      providerRequests: 1,
                      laneKind: 'work' as const,
                      provider: 'catalogue',
                      reason: 'Provider retry is awaiting its next permitted request.',
                      status: 'rate_limited' as const,
                    },
                  ],
                })),
              }
            : {
                ...library,
                lens: 'needs_attention' as const,
                counts: {
                  attention: 0,
                  all: 1,
                  clear: 1,
                  notMatched: 0,
                  failed: 0,
                  flagged: 0,
                  new: 0,
                },
                works: [],
              },
      ),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) =>
        id === 'case-2'
          ? successor
          : id === 'case-3'
            ? unrelated
            : libraryReads > 1
              ? { ...predecessor, current: false }
              : predecessor,
      ),
    }
    const updates = createLiveStream()
    const { router } = renderRoute(
      '/library?lens=needs_attention&cursor=later-page&preview=case-1&field=title',
      http,
      updates,
    )
    return { http, libraryReads: () => libraryReads, router, updates }
  }

  it('follows an off-page successor named by a null-subject invalidation', async () => {
    const predecessor = { ...detail, id: 'case-1', current: true }
    const successor = { ...detail, id: 'case-2', current: true, title: 'Null-subject successor' }
    let stale = false
    const updates = createLiveStream()
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => (stale ? { ...library, works: [] } : library)),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) =>
        id === 'case-2' ? successor : { ...predecessor, current: !stale },
      ),
      getCaseSuccessor: vi.fn(async () => (stale ? 'case-2' : null)),
    }
    const { router } = renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()

    stale = true
    await act(async () => {
      updates.announce({ sequence: 76, subject: null, topic: 'library' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    })

    expect(http.getCaseSuccessor).toHaveBeenCalledTimes(1)
    expect(await screen.findByRole('heading', { name: 'Null-subject successor' })).toBeVisible()
    expect(http.getCaseSuccessor).toHaveBeenCalledWith(
      'case-1',
      expect.any(AbortSignal),
      'foreground',
    )
    expect(router.state.location.search.preview).toBe('case-2')
  })

  it('retries a failed null-subject lineage lookup with the invalidated Library query', async () => {
    const predecessor = { ...detail, id: 'case-1', current: true }
    const successor = { ...detail, id: 'case-2', current: true, title: 'Retried successor' }
    let stale = false
    const updates = createLiveStream()
    const getCaseSuccessor = vi
      .fn<ReviewHttp['getCaseSuccessor']>()
      .mockRejectedValueOnce(new Error('synthetic transport failure'))
      .mockResolvedValueOnce('case-2')
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => (stale ? { ...library, works: [] } : library)),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) =>
        id === 'case-2' ? successor : { ...predecessor, current: !stale },
      ),
      getCaseSuccessor,
    }
    const { router } = renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()

    stale = true
    await act(async () => {
      updates.announce({ sequence: 78, subject: null, topic: 'library' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    })

    expect(await screen.findByRole('heading', { name: 'Retried successor' })).toBeVisible()
    await waitFor(() => expect(getCaseSuccessor).toHaveBeenCalledTimes(2))
    expect(router.state.location.search.preview).toBe('case-2')
  })

  it('clears a null-subject reconciliation after an authoritative no-successor result', async () => {
    const updates = createLiveStream()
    const getCaseSuccessor = vi.fn<ReviewHttp['getCaseSuccessor']>().mockResolvedValue(null)
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => ({ ...library })),
      getCaseSuccessor,
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()

    await act(async () => {
      updates.announce({ sequence: 79, subject: null, topic: 'library' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds * 2))
      window.dispatchEvent(new Event('focus'))
      window.dispatchEvent(new Event('online'))
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    })

    expect(getCaseSuccessor).toHaveBeenCalledTimes(1)
  })

  it('retires an exhausted null-subject cycle across focus, reconnect, and selection re-enable', async () => {
    const first = { ...detail, id: 'case-1', current: true }
    const second = { ...detail, id: 'case-2', current: true, title: 'New selection' }
    const updates = createLiveStream()
    const getCaseSuccessor = vi
      .fn<ReviewHttp['getCaseSuccessor']>()
      .mockRejectedValueOnce(new Error('first synthetic transport failure'))
      .mockRejectedValueOnce(new Error('second synthetic transport failure'))
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) =>
        id === 'case-2' ? second : first,
      ),
      getCaseSuccessor,
    }
    const { queryClient, router } = renderRoute(
      '/library?lens=all&preview=case-1&field=title',
      http,
      updates,
    )
    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()

    await act(async () => {
      updates.announce({ sequence: 80, subject: null, topic: 'library' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds * 2 + 40))
    })
    await waitFor(() => expect(getCaseSuccessor).toHaveBeenCalledTimes(2))

    await act(async () => {
      window.dispatchEvent(new Event('focus'))
      window.dispatchEvent(new Event('online'))
      await router.navigate({
        to: '/library',
        search: { lens: 'all', preview: 'case-2', field: 'title' },
      })
      await router.navigate({
        to: '/library',
        search: { lens: 'all', preview: 'case-1', field: 'title' },
      })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds * 2 + 40))
    })

    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()
    await waitFor(() => expect(getCaseSuccessor).toHaveBeenCalledTimes(2))

    cleanup()
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    )
    await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    expect(getCaseSuccessor).toHaveBeenCalledTimes(2)
  })

  it('retires a mid-flight null-subject generation when its selection leaves and returns', async () => {
    const first = { ...detail, id: 'case-1', current: true }
    const second = { ...detail, id: 'case-2', current: true, title: 'New selection' }
    const updates = createLiveStream()
    let rejectLookup: ((reason: Error) => void) | undefined
    const getCaseSuccessor = vi
      .fn<ReviewHttp['getCaseSuccessor']>()
      .mockImplementationOnce(
        () =>
          new Promise<string | null>((_resolve, reject) => {
            rejectLookup = reject
          }),
      )
      .mockResolvedValueOnce('case-2')
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) =>
        id === 'case-2' ? second : first,
      ),
      getCaseSuccessor,
    }
    const { router } = renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()

    updates.announce({ sequence: 83, subject: null, topic: 'library' })
    await waitFor(() => expect(getCaseSuccessor).toHaveBeenCalledTimes(1))
    await act(async () => {
      await router.navigate({
        to: '/library',
        search: { lens: 'all', preview: 'case-2', field: 'title' },
      })
      await router.navigate({
        to: '/library',
        search: { lens: 'all', preview: 'case-1', field: 'title' },
      })
      rejectLookup?.(new Error('stale transport failure'))
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds * 2 + 40))
    })

    expect(router.state.location.search.preview).toBe('case-1')
    expect(getCaseSuccessor).toHaveBeenCalledTimes(1)
  })

  it('starts a fresh bounded cycle when a later null-subject invalidation repeats its predecessor', async () => {
    const successor = { ...detail, id: 'case-2', current: true, title: 'Later successor' }
    let stale = false
    const updates = createLiveStream()
    const getCaseSuccessor = vi
      .fn<ReviewHttp['getCaseSuccessor']>()
      .mockRejectedValueOnce(new Error('first synthetic transport failure'))
      .mockRejectedValueOnce(new Error('second synthetic transport failure'))
      .mockRejectedValueOnce(new Error('third synthetic transport failure'))
      .mockResolvedValueOnce('case-2')
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => (stale ? { ...library, works: [] } : library)),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) =>
        id === 'case-2' ? successor : { ...detail, id: 'case-1', current: !stale },
      ),
      getCaseSuccessor,
    }
    const { router } = renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()

    await act(async () => {
      updates.announce({ sequence: 81, subject: null, topic: 'library' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds * 2 + 40))
    })
    await waitFor(() => expect(getCaseSuccessor).toHaveBeenCalledTimes(2))
    // A later preparation frame, past the Library refresh bound.
    await act(() => new Promise((resolve) => setTimeout(resolve, libraryRefreshMilliseconds)))

    stale = true
    await act(async () => {
      updates.announce({ sequence: 82, subject: null, topic: 'library' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    })

    expect(await screen.findByRole('heading', { name: 'Later successor' })).toBeVisible()
    expect(getCaseSuccessor).toHaveBeenCalledTimes(4)
    expect(router.state.location.search.preview).toBe('case-2')
  }, 15_000)

  it('reconciles a buffered successor after deferred detail proves its predecessor historical', async () => {
    const predecessor = { ...detail, id: 'case-1', current: false }
    const successor = { ...detail, id: 'case-2', current: true, title: 'Deferred successor' }
    let stale = false
    let resolveInitial: ((value: typeof predecessor) => void) | undefined
    const initial = new Promise<typeof predecessor>((resolve) => {
      resolveInitial = resolve
    })
    let firstDetail = true
    const updates = createLiveStream()
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => (stale ? { ...library, works: [] } : library)),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) => {
        if (id === 'case-2') return successor
        if (firstDetail) {
          firstDetail = false
          return initial
        }
        return predecessor
      }),
      getCaseSuccessor: vi.fn(async () => (stale ? 'case-2' : null)),
    }
    const { router } = renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    await waitFor(() => expect(http.getCaseDetail).toHaveBeenCalled())
    // The route asks for the work before the page opens (#2117); the frame
    // arrives once the page shows it loading.
    expect(await screen.findByText('Loading selected work…')).toBeVisible()

    stale = true
    await act(async () => {
      updates.announce({ sequence: 77, subject: null, topic: 'library' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    })
    resolveInitial?.(predecessor)

    expect(await screen.findByRole('heading', { name: 'Deferred successor' })).toBeVisible()
    expect(router.state.location.search.preview).toBe('case-2')
  })

  it('buffers a named successor until deferred detail establishes the selected predecessor', async () => {
    const predecessor = { ...detail, id: 'case-1', current: false }
    const successor = { ...detail, id: 'case-2', current: true, title: 'Buffered successor' }
    let stale = false
    let resolveInitial: ((value: typeof predecessor) => void) | undefined
    const initial = new Promise<typeof predecessor>((resolve) => {
      resolveInitial = resolve
    })
    let firstDetail = true
    const updates = createLiveStream()
    const getCaseSuccessor = vi.fn(async () => null)
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => (stale ? { ...library, works: [] } : library)),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) => {
        if (id === 'case-2') return successor
        if (firstDetail) {
          firstDetail = false
          return initial
        }
        return predecessor
      }),
      getCaseSuccessor,
    }
    const { router } = renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    await waitFor(() =>
      expect(http.getCaseDetail).toHaveBeenCalledWith(
        'case-1',
        expect.any(AbortSignal),
        'foreground',
      ),
    )
    // The route asks for the work before the page opens (#2117); the frame
    // arrives once the page shows it loading.
    expect(await screen.findByText('Loading selected work…')).toBeVisible()

    stale = true
    await act(async () => {
      updates.announce({ sequence: 78, subject: 'case-2', topic: 'library' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    })
    resolveInitial?.(predecessor)

    expect(await screen.findByRole('heading', { name: 'Buffered successor' })).toBeVisible()
    expect(router.state.location.search.preview).toBe('case-2')
    expect(getCaseSuccessor).not.toHaveBeenCalled()
  })

  it('follows a rightful later-page provider-retry successor when an unrelated frame arrives last', async () => {
    const { http, libraryReads, router, updates } = renderLaterPageProviderRetry()

    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    await act(async () => {
      updates.announce({ sequence: 76, subject: 'case-2', topic: 'library' })
      updates.announce({ sequence: 77, subject: 'case-3', topic: 'library' })
    })

    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'needs_attention',
        cursor: 'later-page',
        preview: 'case-2',
        field: 'title',
      }),
    )
    expect(await screen.findByRole('heading', { level: 2, name: 'Recovered work' })).toBeVisible()
    expect(http.getCaseDetail).toHaveBeenCalledWith('case-2')
    expect(http.getCaseDetail).not.toHaveBeenCalledWith('case-3')
    await waitFor(() => expect(libraryReads()).toBe(2))
  })

  it('inspects every coalesced later-page provider-retry candidate until it finds the rightful successor', async () => {
    const { http, libraryReads, router, updates } = renderLaterPageProviderRetry()

    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    await act(async () => {
      updates.announce({ sequence: 76, subject: 'case-3', topic: 'library' })
      updates.announce({ sequence: 77, subject: 'case-2', topic: 'library' })
    })

    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'needs_attention',
        cursor: 'later-page',
        preview: 'case-2',
        field: 'title',
      }),
    )
    expect(await screen.findByRole('heading', { level: 2, name: 'Recovered work' })).toBeVisible()
    expect(http.getCaseDetail).toHaveBeenCalledWith('case-3')
    expect(http.getCaseDetail).toHaveBeenCalledWith('case-2')
    await waitFor(() => expect(libraryReads()).toBe(2))
  })

  // The names of other finished works fill the bounded memory first (#2758).
  const crowd = (updates: ReturnType<typeof createLiveStream>, count: number) => {
    for (let index = 0; index < count; index += 1)
      updates.announce({
        sequence: 100 + index,
        subject: `case-other-${String(index)}`,
        topic: 'library',
      })
  }
  it.each([50, 200])(
    'follows the open work to its successor after %d other works finished',
    async (others) => {
      const { http, router, updates } = renderLaterPageProviderRetry()
      http.getCaseSuccessor = vi.fn(async () => 'case-2')

      expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
      await act(async () => {
        crowd(updates, others)
        updates.announce({ sequence: 900, subject: 'case-2', topic: 'library' })
      })

      expect(await screen.findByRole('heading', { level: 2, name: 'Recovered work' })).toBeVisible()
      expect(router.state.location.search.preview).toBe('case-2')
      // The server names the successor, so none of the others is read.
      expect(http.getCaseSuccessor).toHaveBeenCalledTimes(1)
      expect(
        vi.mocked(http.getCaseDetail).mock.calls.filter(([id]) => id.startsWith('case-other-')),
      ).toEqual([])
    },
  )

  it('tries the names it kept when the server cannot name the successor', async () => {
    const { http, router, updates } = renderLaterPageProviderRetry()
    http.getCaseSuccessor = vi.fn(async () => {
      throw new ApiError(503, 'unavailable')
    })

    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    await act(async () => {
      updates.announce({ sequence: 99, subject: 'case-2', topic: 'library' })
      crowd(updates, 60)
    })

    expect(await screen.findByRole('heading', { level: 2, name: 'Recovered work' })).toBeVisible()
    expect(router.state.location.search.preview).toBe('case-2')
  })

  it('keeps a later-page provider-retry selection when no coalesced candidate has its target', async () => {
    const { http, libraryReads, router, updates } = renderLaterPageProviderRetry()

    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    await act(async () => {
      updates.announce({ sequence: 76, subject: 'case-3', topic: 'library' })
    })

    await waitFor(() => expect(libraryReads()).toBe(2))
    await waitFor(() => expect(http.getCaseDetail).toHaveBeenCalledWith('case-3'))
    expect(router.state.location.search.preview).toBe('case-1')
    expect(http.getCaseDetail).not.toHaveBeenCalledWith('case-2')
  })

  it('reconciles a later provider-retry successor after an unchanged no-match batch without looping', async () => {
    const { http, libraryReads, router, updates } = renderLaterPageProviderRetry()
    const detailReads = (id: string) =>
      vi.mocked(http.getCaseDetail).mock.calls.filter(([requested]) => requested === id).length

    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    await act(async () => {
      updates.announce({ sequence: 76, subject: 'case-3', topic: 'library' })
    })
    await waitFor(() => expect(libraryReads()).toBe(2))
    await waitFor(() => expect(detailReads('case-3')).toBe(1))
    // The move's own read, then the selected-case query read again because
    // the move ended nowhere and the retained read is no longer current (#1365).
    await waitFor(() => expect(detailReads('case-1')).toBe(3))
    // No loop, and the next frame arrives past the Library refresh bound.
    await new Promise((resolve) => setTimeout(resolve, libraryRefreshMilliseconds + 20))
    expect(libraryReads()).toBe(2)
    expect(detailReads('case-1')).toBe(3)
    expect(detailReads('case-3')).toBe(1)

    await act(async () => {
      updates.announce({ sequence: 77, subject: 'case-2', topic: 'library' })
    })
    await waitFor(() =>
      expect(router.state.location.search).toEqual({
        lens: 'needs_attention',
        cursor: 'later-page',
        preview: 'case-2',
        field: 'title',
      }),
    )
    expect(await screen.findByRole('heading', { level: 2, name: 'Recovered work' })).toBeVisible()
    await waitFor(() => expect(libraryReads()).toBe(3))
    expect(detailReads('case-1')).toBe(4)
    expect(detailReads('case-3')).toBe(1)
    // One read proves target identity before navigation; the other is the
    // ordinary selected-case query for the replacement URL.
    expect(detailReads('case-2')).toBe(2)
  }, 15_000)

  it('acts on every Library announcement except the echo of its own decision', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const settled: CaseDetailView = {
      ...detail,
      fields: [
        {
          ...titleField,
          needsAttention: false,
          humanDecision: {
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'd',
            destination: 'title' as const,
            occurred_at: 1,
            outcome: 'keep_current',
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: null,
            target_fingerprint: titleField.targetFingerprint,
          },
        },
      ],
    }
    let current = detail
    let libraryReads = 0
    let attentionReads = 0
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => {
        libraryReads += 1
        return library
      }),
      getAttention: vi.fn(async () => {
        attentionReads += 1
        return { total: 0, items: [] }
      }),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      // The positions the server says this decision caused. 41 is its Library
      // row, which is the only one this tab may recognise.
      recordDecision: vi.fn(async () => {
        current = settled
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [40, 41, 42],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-echo',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: titleField.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: titleField.targetFingerprint,
        }
      }),
    }
    const updates = createLiveStream()
    renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    await waitFor(() => expect([libraryReads, attentionReads]).toEqual([1, 1]))

    const announce = async (update: Parameters<typeof updates.announce>[0]) => {
      await act(async () => {
        updates.announce(update)
        await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
      })
    }
    const crossLibraryBound = () =>
      act(() => new Promise((resolve) => setTimeout(resolve, libraryRefreshMilliseconds)))

    await user.click(screen.getByRole('radio', { name: 'Choose current value: Old title' }))
    expect(await screen.findByText('Review complete')).toBeVisible()
    // The authoritative result refreshes the displayed aggregates exactly
    // once, before the stream echo is handled.
    expect([libraryReads, attentionReads]).toEqual([2, 2])

    // The echo of this tab's own decision. Recognised by position, so it is
    // settled rather than acted on.
    await announce({ sequence: 41, subject: 'case-1', topic: 'library' })
    expect([libraryReads, attentionReads]).toEqual([2, 2])

    // Everything else still streams in while the owner keeps recording. A work
    // finishing preparation names its own case, which is not this one.
    await announce({ sequence: 55, subject: 'case-2', topic: 'library' })
    await waitFor(() => expect([libraryReads, attentionReads]).toEqual([3, 3]))

    // A work that could not finish names no case at all. Each later frame
    // arrives past the Library refresh bound, so each is its own read.
    await crossLibraryBound()
    await announce({ sequence: 56, subject: null, topic: 'library' })
    await waitFor(() => expect([libraryReads, attentionReads]).toEqual([4, 4]))

    // A subjectless frame is what the channel emits when a subscription
    // outgrows its bound and collapses to topic-wide, keeping the highest
    // position it replaced -- which can be one this tab caused. Acting on it is
    // one redundant read; recognising it would discard every work collapsed
    // into it, so position alone is never enough.
    await crossLibraryBound()
    await announce({ sequence: 42, subject: null, topic: 'library' })
    await waitFor(() => expect([libraryReads, attentionReads]).toEqual([5, 5]))

    // The positions this decision caused on other topics are never treated as
    // Library echoes, whatever they carry.
    await announce({ sequence: 40, subject: 'case-1', topic: 'case' })
    expect([libraryReads, attentionReads]).toEqual([5, 5])

    // A read taken for another reason discharges what the echo deferred, so
    // leaving costs nothing more.
    await user.click(screen.getByRole('button', { name: 'Back to works' }))
    expect(await screen.findByRole('heading', { level: 2, name: 'Works' })).toBeVisible()
    expect([libraryReads, attentionReads]).toEqual([5, 5])
  }, 15_000)

  it('settles a recognised echo on the way out when nothing else read the Library', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const settled: CaseDetailView = {
      ...detail,
      fields: [
        {
          ...titleField,
          needsAttention: false,
          humanDecision: {
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'd',
            destination: 'title' as const,
            occurred_at: 1,
            outcome: 'keep_current',
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: null,
            target_fingerprint: titleField.targetFingerprint,
          },
        },
      ],
    }
    let current = detail
    let libraryReads = 0
    let attentionReads = 0
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => {
        libraryReads += 1
        return library
      }),
      getAttention: vi.fn(async () => {
        attentionReads += 1
        return { total: 0, items: [] }
      }),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      recordDecision: vi.fn(async () => {
        current = settled
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [70, 71, 72],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-settle',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: titleField.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: titleField.targetFingerprint,
        }
      }),
    }
    const updates = createLiveStream()
    renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    await waitFor(() => expect([libraryReads, attentionReads]).toEqual([1, 1]))

    await user.click(screen.getByRole('radio', { name: 'Choose current value: Old title' }))
    expect(await screen.findByText('Review complete')).toBeVisible()
    await act(async () => {
      updates.announce({ sequence: 71, subject: 'case-1', topic: 'library' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    })
    expect([libraryReads, attentionReads]).toEqual([2, 2])

    // The acknowledged result refreshed the displayed aggregates; its deferred
    // stream echo is still settled once as this case is left.
    await user.click(screen.getByRole('button', { name: 'Back to works' }))
    await waitFor(() => expect([libraryReads, attentionReads]).toEqual([3, 3]))

    // And leaving a case that recognised nothing costs nothing.
    await user.click(await screen.findByRole('button', { name: /^A Book\./u }))
    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Back to works' }))
    expect(await screen.findByRole('heading', { level: 2, name: 'Works' })).toBeVisible()
    expect([libraryReads, attentionReads]).toEqual([3, 3])
  })

  it('holds a Library frame that outruns the response naming it, and releases what the response disowns', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const settled: CaseDetailView = {
      ...detail,
      fields: [
        {
          ...titleField,
          needsAttention: false,
          humanDecision: {
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'd',
            destination: 'title' as const,
            occurred_at: 1,
            outcome: 'keep_current',
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: null,
            target_fingerprint: titleField.targetFingerprint,
          },
        },
      ],
    }
    let current = detail
    let libraryReads = 0
    let release: (() => void) | undefined
    const answered = new Promise<void>((resolve) => {
      release = resolve
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => {
        libraryReads += 1
        return library
      }),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      recordDecision: vi.fn(async () => {
        await answered
        current = settled
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [80, 81, 82],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-outrun',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: titleField.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: titleField.targetFingerprint,
        }
      }),
    }
    const updates = createLiveStream()
    renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    await waitFor(() => expect(libraryReads).toBe(1))

    await user.click(screen.getByRole('radio', { name: 'Choose current value: Old title' }))
    // The server publishes the echo before it writes the response that names
    // it, so this is the real order, not a contrived one. The frame arrives
    // with nothing yet able to explain it.
    await act(async () => {
      updates.announce({ sequence: 81, subject: 'case-1', topic: 'library' })
      updates.announce({ sequence: 99, subject: 'case-1', topic: 'library' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    })
    // Held, not acted on: a read here would be the whole-Library read on the
    // decision path that #635 removed.
    expect(libraryReads).toBe(1)

    // The response arrives and claims 81. It does not claim 99, which was
    // therefore somebody else's news all along and is acted on now.
    await act(async () => {
      release?.()
      await answered
    })
    await waitFor(() => expect(libraryReads).toBe(3))
    expect(await screen.findByText('Review complete')).toBeVisible()

    // 81 stays owed, and leaving settles it once.
    await user.click(screen.getByRole('button', { name: 'Back to works' }))
    await waitFor(() => expect(libraryReads).toBe(4))
  })

  it("a tab that recorded nothing acts on every announcement, including another tab's decision", async () => {
    let libraryReads = 0
    let attentionReads = 0
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => {
        libraryReads += 1
        return library
      }),
      getAttention: vi.fn(async () => {
        attentionReads += 1
        return { total: 0, items: [] }
      }),
    }
    const updates = createLiveStream()
    renderRoute('/library?lens=all&preview=case-1&field=title', http, updates)
    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    await waitFor(() => expect([libraryReads, attentionReads]).toEqual([1, 1]))

    // The same frame the recording tab recognises. This one caused nothing, so
    // it holds no positions and acts on all of them.
    await act(async () => {
      updates.announce({ sequence: 41, subject: 'case-1', topic: 'library' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    })
    await waitFor(() => expect([libraryReads, attentionReads]).toEqual([2, 2]))
  })

  it('keeps a choice on its exact field until acknowledgement refreshes the case', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const authorsField = {
      ...titleField,
      destination: 'authors' as const,
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
    }
    let release: (() => void) | undefined
    const deferred = new Promise<void>((resolve) => {
      release = resolve
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [titleField, authorsField],
      })),
      recordDecision: vi.fn(async () => {
        await deferred
        return recordedAcknowledgement(
          { ...detail, fields: [titleField, authorsField] },
          {
            invalidation_sequences: [],
            schema_version: 'human-decision-ack-v2' as const,
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'decision-title',
            destination: 'title' as const,
            occurred_at: 1,
            outcome: 'keep_current',
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: null,
            target_fingerprint: titleField.targetFingerprint,
          },
        )
      }),
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    const choice = await screen.findByRole('radio', { name: 'Choose current value: Old title' })
    const readsBefore = vi.mocked(http.getLibrary).mock.calls.length
    const caseReadsBefore = vi.mocked(http.getCaseDetail).mock.calls.length
    await user.click(choice)

    expect(screen.getByRole('button', { name: /Title.*Needs you/u })).toHaveAttribute(
      'aria-current',
      'true',
    )
    expect(vi.mocked(http.recordDecision)).toHaveBeenCalledTimes(1)
    expect(vi.mocked(http.getLibrary).mock.calls.length).toBe(readsBefore)
    expect(vi.mocked(http.getCaseDetail).mock.calls.length).toBe(caseReadsBefore)

    const chosen = await screen.findByRole('radio', { name: 'Choose current value: Old title' })
    expect(chosen).toHaveAttribute('aria-checked', 'true')
    expect(chosen).toHaveTextContent('Recording…')
    expect(screen.getByRole('radio', { name: 'Choose proposed value: New title' })).toBeEnabled()
    await act(async () => {
      release?.()
    })
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /Authors.*Needs you/u })).toHaveAttribute(
        'aria-current',
        'true',
      ),
    )
  })

  it('records one command per field however often its choices are pressed', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const authorsField = {
      ...titleField,
      destination: 'authors' as const,
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
    }
    let release: (() => void) | undefined
    const deferred = new Promise<void>((resolve) => {
      release = resolve
    })
    const recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (_id, command) => {
      await deferred
      return recordedAcknowledgement(
        { ...detail, fields: [titleField, authorsField] },
        {
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: `decision-${command.destination}`,
          destination: command.destination,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: command.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: command.targetFingerprint,
        },
      )
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [titleField, authorsField],
      })),
      recordDecision,
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
    expect(screen.getByRole('button', { name: /Title.*Needs you/u })).toHaveAttribute(
      'aria-current',
      'true',
    )
    await user.click(await screen.findByRole('radio', { name: 'Choose proposed value: New title' }))

    expect(recordDecision).toHaveBeenCalledTimes(1)
    expect(recordDecision.mock.calls[0]?.[1].destination).toBe('title')
    await act(async () => {
      release?.()
    })
  })

  it('keeps another field guarded while a failed choice is reconciled', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const authorsField = {
      ...titleField,
      destination: 'authors' as const,
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
    }
    let rejectTitle: ((error: Error) => void) | undefined
    const titlePending = new Promise<never>((_resolve, reject) => {
      rejectTitle = reject
    })
    let releaseAuthors: (() => void) | undefined
    const authorsPending = new Promise<void>((resolve) => {
      releaseAuthors = resolve
    })
    const recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (_id, command) => {
      if (command.destination === 'title') return await titlePending
      await authorsPending
      return recordedAcknowledgement(
        { ...detail, fields: [titleField, authorsField] },
        {
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-authors',
          destination: 'authors' as const,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: command.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: command.targetFingerprint,
        },
      )
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [titleField, authorsField],
      })),
      recordDecision,
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
    await user.click(screen.getByRole('button', { name: /Authors.*Needs you/u }))
    await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
    expect(recordDecision).toHaveBeenCalledTimes(1)

    await act(async () => {
      rejectTitle?.(new ApiError(422, 'unsupported'))
    })
    await waitFor(() => expect(recordDecision).toHaveBeenCalledTimes(2))
    const authorsKey = recordDecision.mock.calls[1]?.[1].idempotencyKey
    await user.click(screen.getByRole('button', { name: /Authors.*Needs you/u }))
    await user.click(screen.getByRole('radio', { name: 'Choose current value: Old title' }))
    expect(recordDecision).toHaveBeenCalledTimes(2)
    expect(recordDecision.mock.calls[1]?.[1].idempotencyKey).toBe(authorsKey)

    await act(async () => {
      releaseAuthors?.()
    })
  })

  it('does not submit a second field until the first acknowledgement advances there', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const authorsField = {
      ...titleField,
      destination: 'authors' as const,
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
    }
    let release: (() => void) | undefined
    const deferred = new Promise<void>((resolve) => {
      release = resolve
    })
    const sent: string[] = []
    const recordDecision = vi.fn<ReviewHttp['recordDecision']>(async (_id, command) => {
      sent.push(command.destination)
      if (command.destination === 'title') await deferred
      return recordedAcknowledgement(
        { ...detail, fields: [titleField, authorsField] },
        {
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: `decision-${command.destination}`,
          destination: command.destination,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: command.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: command.targetFingerprint,
        },
      )
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [titleField, authorsField],
      })),
      recordDecision,
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
    expect(screen.getByRole('button', { name: /Title.*Needs you/u })).toHaveAttribute(
      'aria-current',
      'true',
    )
    expect(sent).toEqual(['title'])

    await act(async () => {
      release?.()
    })
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /Authors.*Needs you/u })).toHaveAttribute(
        'aria-current',
        'true',
      ),
    )
    await act(
      async () => await new Promise<void>((resolve) => requestAnimationFrame(() => resolve())),
    )
    expect(screen.getByRole('radio', { name: 'Choose current value: Old title' })).toHaveFocus()
    expect(sent).toEqual(['title'])
    await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
    await waitFor(() => expect(sent).toEqual(['title', 'authors']))
  })

  it('states what write consent makes true when the work is complete', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const settled = (writesConsented: boolean): CaseDetailView => ({
      ...detail,
      writesConsented,
      fields: [
        {
          ...titleField,
          needsAttention: false,
          humanDecision: {
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'decision-title',
            destination: 'title' as const,
            occurred_at: 1,
            outcome: 'keep_current',
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: null,
            target_fingerprint: titleField.targetFingerprint,
          },
        },
      ],
    })
    // Without consent nothing reminds the owner that nothing was written (#1519).
    for (const [writesConsented, expected] of [
      [false, '1 field recorded.'],
      [true, 'Activity lists every write.'],
    ] as const) {
      const user = userEvent.setup()
      let current: CaseDetailView = { ...detail, writesConsented }
      const http: ReviewHttp = {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
        recordDecision: vi.fn(async () => {
          current = settled(writesConsented)
          return {
            confirmation: { status: 'confirmed' as const, case: current },
            invalidation_sequences: [],
            schema_version: 'human-decision-ack-v2' as const,
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'decision-title',
            destination: 'title' as const,
            occurred_at: 1,
            outcome: 'keep_current' as const,
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: null,
            target_fingerprint: titleField.targetFingerprint,
          }
        }),
      }
      renderRoute('/library?lens=all&preview=case-1&field=title', http)
      const choices = await screen.findAllByRole('radio', {
        name: 'Choose current value: Old title',
      })
      const latest = choices[choices.length - 1]
      if (!latest) throw new Error('the current route rendered no choice')
      await user.click(latest)
      expect(await screen.findByText(expected)).toBeVisible()
      expect(screen.queryByText(/Nothing is written yet|No library data changed/u)).toBeNull()
      if (!writesConsented) expect(screen.queryByText('Activity lists every write.')).toBeNull()
      cleanup()
    }
  })

  it('gives the review comparison a one-line evidence footer and the summary its own', async () => {
    const first = library.works[0]
    if (!first) throw new Error('library fixture requires a work')
    const consulted = {
      ...first,
      preparationOutcomes: [
        {
          companionIsbn: false,
          anchored: false,
          coverOnly: false,
          providerRequests: 1,
          laneKind: 'work' as const,
          provider: 'hardcover-main',
          reason: 'Answered with one candidate.',
          status: 'candidates' as const,
        },
      ],
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => ({ ...library, works: [consulted] })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)
    // The protected footer: one line, no subtitle, and it says what it is
    // evidence for. The work summary is not a comparison and keeps its own.
    expect(await screen.findByText('1 source lookup')).toBeVisible()
    expect(screen.queryByText(/consulted for this work$/u)).toBeNull()
  })

  it('names every field in the rail with no count or teaching line above it', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const authorsField = {
      ...titleField,
      destination: 'authors' as const,
      proposalId: 'proposal-authors',
      targetFingerprint: 'fingerprint-authors',
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [titleField, authorsField],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    const rail = await screen.findByRole('navigation', { name: 'Review fields' })
    for (const cell of within(rail).getAllByRole('button')) {
      expect(cell.textContent).toMatch(/[A-Za-z]/u)
      expect(cell.textContent).not.toMatch(/^\s*\d/u)
    }
    expect(within(rail).getByRole('button', { name: /^Title/u })).toBeVisible()
    expect(within(rail).getByRole('button', { name: /^Authors/u })).toBeVisible()
    // The rail names its fields; no count line or teaching line sits above it.
    expect(screen.queryByText(/remaining ·/u)).toBeNull()
    expect(screen.queryByText('One tap records and opens the next field')).toBeNull()
    await userEvent.setup().click(within(rail).getByRole('button', { name: /^Authors/u }))
    await waitFor(() =>
      expect(within(rail).getByRole('button', { name: /^Authors/u })).toHaveAttribute(
        'aria-current',
        'true',
      ),
    )
    expect(screen.queryByText(/remaining ·/u)).toBeNull()
    expect(screen.queryByText('One tap records and opens the next field')).toBeNull()
  })

  it('hides unavailable unproposed primary fields until the owner reveals their named order', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const emptySubtitle = {
      ...titleField,
      classification: 'unsupported',
      classificationCause: 'unsupported' as const,
      classificationReason: 'This field is unavailable for the current service capability.',
      currentValue: 'Unavailable',
      destination: 'subtitle' as const,
      decisionActions: [],
      editable: false,
      currentRaw: null,
      needsAttention: false,
      navigationRole: 'inspect',
      proposedValues: [],
    }
    const emptySeries = {
      ...emptySubtitle,
      destination: 'series' as const,
      currentRaw: '',
    }
    const emptyGenres = {
      ...emptySubtitle,
      destination: 'genres' as const,
      currentRaw: [],
    }
    const currentOnly = {
      ...titleField,
      classification: 'unsupported',
      classificationCause: 'unsupported' as const,
      classificationReason: 'This field is unavailable for the current service capability.',
      currentValue: 'An Author',
      destination: 'authors' as const,
      decisionActions: [],
      editable: false,
      currentRaw: ['An Author'],
      needsAttention: false,
      navigationRole: 'inspect',
      proposedValues: [],
    }
    const proposalOnly = {
      ...titleField,
      destination: 'description' as const,
      currentRaw: null,
      proposedValues: [{ kind: 'text' as const, value: 'A description' }],
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [emptySubtitle, currentOnly, emptySeries, proposalOnly, emptyGenres],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=authors', http)

    const rail = await screen.findByRole('navigation', { name: 'Review fields' })
    expect(within(rail).getByRole('button', { name: /^Authors/u })).toBeVisible()
    expect(within(rail).getByRole('button', { name: /^Description/u })).toBeVisible()
    expect(within(rail).queryByRole('button', { name: /^Subtitle/u })).toBeNull()
    expect(within(rail).getByRole('button', { name: 'Show 3 more fields' })).toBeVisible()

    await userEvent.setup().click(within(rail).getByRole('button', { name: 'Show 3 more fields' }))
    const names = within(rail)
      .getAllByRole('button')
      .map((button) => button.querySelector('strong')?.textContent)
    expect(names).toEqual(['Subtitle', 'Authors', 'Series', 'Description', 'Genres'])
    expect(within(rail).getByRole('button', { name: /^Subtitle/u })).toHaveFocus()
  })

  it('has no phantom all-empty selection and reveals canonical named fields on request', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const emptyTitle = {
      ...titleField,
      classification: 'unsupported',
      classificationCause: 'unsupported' as const,
      classificationReason: 'This field is unavailable for the current service capability.',
      currentValue: 'Unavailable',
      decisionActions: [],
      editable: false,
      currentRaw: null,
      needsAttention: false,
      navigationRole: 'inspect',
      proposedValues: [],
    }
    const emptySubtitle = {
      ...emptyTitle,
      destination: 'subtitle' as const,
      currentRaw: '',
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [emptyTitle, emptySubtitle],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1', http)

    const rail = await screen.findByRole('navigation', { name: 'Review fields' })
    // Nothing needs the owner and no field is open.
    expect(screen.getByText('Needs you', { selector: 'dt' }).nextElementSibling).toHaveTextContent(
      /^0$/u,
    )
    expect(rail.querySelector('[aria-current="true"]')).toBeNull()
    expect(within(rail).getByRole('button', { name: 'Show 2 more fields' })).toBeVisible()
    expect(within(rail).queryByRole('button', { name: /^Title/u })).toBeNull()

    await userEvent.setup().click(within(rail).getByRole('button', { name: 'Show 2 more fields' }))
    expect(within(rail).getByRole('button', { name: /^Title/u })).toHaveFocus()
  })

  it.each([
    [
      'an answer was lost (#3013)',
      {
        askedAgain: {
          reason: 'target_changed' as const,
          earlier: {
            outcome: 'owner_entered' as const,
            value: { kind: 'text' as const, value: 'A Subtitle' },
            occurred_at: 1_785_000_000,
          },
        },
      },
    ],
    [
      'the pinned value changed',
      {
        pin: {
          state: 'changed' as const,
          occurredAt: 1_785_000_000,
          value: {
            destination: 'subtitle' as const,
            state: 'value' as const,
            value: 'A Subtitle',
            formatted: null,
          },
        },
      },
    ],
  ])('opens on an empty field that asks with nothing offered when %s', async (_, asks) => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const settled = {
      ...titleField,
      decisionActions: [],
      needsAttention: false,
      navigationRole: 'inspect',
      proposedValues: [],
    }
    const empty = { ...settled, currentValue: 'Not set', currentRaw: null }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [
          settled,
          {
            ...empty,
            destination: 'subtitle' as const,
            classification: 'needs_attention',
            needsAttention: true,
            navigationRole: 'decide',
            ...asks,
          },
          { ...empty, destination: 'series' as const },
        ],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1', http)

    const rail = await screen.findByRole('navigation', { name: 'Review fields' })
    expect(screen.getByText('Needs you', { selector: 'dt' }).nextElementSibling).toHaveTextContent(
      /^1$/u,
    )
    expect(rail.querySelector('[aria-current="true"]')).toHaveTextContent(/^Subtitle/u)
    expect(within(rail).queryByRole('button', { name: /^Series/u })).toBeNull()
    expect(within(rail).getByRole('button', { name: 'Show 1 more field' })).toBeVisible()
  })

  it('names the same book-level fields as Detail, whether or not empty fields are shown (#1286 O2)', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        audiobookReviewScope: 'work' as const,
        // The fields router.detail's note test offers: Series as context, and
        // Series again empty with nothing proposed, are never named.
        fields: [
          { ...titleField, destination: 'genres' as const },
          titleField,
          { ...titleField, destination: 'description' as const },
          { ...titleField, destination: 'series' as const, inventoryRole: 'contextual' as const },
          {
            ...titleField,
            destination: 'series' as const,
            currentRaw: null,
            proposedValues: [],
          },
        ],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1', http)
    const note =
      'The sources matched this work’s book, which supports title, description, and genre choices. The exact recording is not known.'
    const context = await screen.findByRole('region', { name: 'Recording match' })
    expect(within(context).getByText(note)).toBeVisible()
    const rail = screen.getByRole('navigation', { name: 'Review fields' })
    await userEvent.setup().click(within(rail).getByRole('button', { name: 'Show 1 more field' }))
    expect(within(rail).getByRole('button', { name: /^Series/u })).toBeVisible()
    expect(
      within(screen.getByRole('region', { name: 'Recording match' })).getByText(note),
    ).toBeVisible()
    expect(
      within(screen.getByRole('region', { name: 'Recording match' })).queryByText(/series/u),
    ).toBeNull()
  })

  it('synchronously reveals and selects a hidden field named in the URL', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const emptySubtitle = {
      ...titleField,
      classification: 'unsupported',
      classificationCause: 'unsupported' as const,
      classificationReason: 'This field is unavailable for the current service capability.',
      currentValue: 'Unavailable',
      destination: 'subtitle' as const,
      decisionActions: [],
      editable: false,
      currentRaw: '',
      needsAttention: false,
      navigationRole: 'inspect',
      proposedValues: [],
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [titleField, emptySubtitle],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=subtitle', http)

    const rail = await screen.findByRole('navigation', { name: 'Review fields' })
    expect(within(rail).getByRole('button', { name: /^Subtitle/u })).toHaveAttribute(
      'aria-current',
      'true',
    )
    expect(screen.getByRole('heading', { name: 'Subtitle' })).toBeVisible()
    expect(screen.queryByRole('radio', { name: /Choose current value/u })).toBeNull()
  })

  it('immediately restores collapsed fields when authoritative detail gains a current value or proposal', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const emptyTitle = {
      ...titleField,
      classification: 'unsupported',
      classificationCause: 'unsupported' as const,
      classificationReason: 'This field is unavailable for the current service capability.',
      currentValue: 'Unavailable',
      decisionActions: [],
      editable: false,
      currentRaw: null,
      needsAttention: false,
      navigationRole: 'inspect',
      proposedValues: [],
    }
    const emptySubtitle = {
      ...emptyTitle,
      destination: 'subtitle' as const,
      currentRaw: '',
    }
    let authoritative = false
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () =>
        authoritative
          ? {
              ...detail,
              fields: [
                {
                  ...emptyTitle,
                  currentRaw: 'Current title',
                  currentValue: 'Current title',
                },
                {
                  ...emptySubtitle,
                  proposedValues: [{ kind: 'text' as const, value: 'A subtitle' }],
                },
              ],
            }
          : { ...detail, fields: [emptyTitle, emptySubtitle] },
      ),
    }
    const { queryClient } = renderRoute('/library?lens=all&preview=case-1', http)

    const rail = await screen.findByRole('navigation', { name: 'Review fields' })
    expect(within(rail).getByRole('button', { name: 'Show 2 more fields' })).toBeVisible()
    authoritative = true
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: ['review-case', 'case-1'] })
    })
    await waitFor(() => expect(within(rail).getByRole('button', { name: /^Title/u })).toBeVisible())
    expect(within(rail).getByRole('button', { name: /^Subtitle/u })).toBeVisible()
    expect(within(rail).queryByRole('button', { name: /Show .* more field/u })).toBeNull()
  })

  it('keeps applicable unavailable fields inspectable without making them actionable', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const unavailableField = {
      ...titleField,
      classification: 'unsupported' as const,
      classificationCause: 'unsupported' as const,
      classificationReason: 'This field is unavailable for the current service capability.',
      destination: 'subtitle' as const,
      editable: false,
      inventoryRole: 'contextual' as const,
      needsAttention: false,
      navigationRole: 'inspect' as const,
      proposalId: 'proposal-subtitle',
      proposedValues: [],
      targetFingerprint: 'fingerprint-subtitle',
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [titleField, unavailableField],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    const rail = await screen.findByRole('navigation', { name: 'Review fields' })
    expect(within(rail).getByRole('button', { name: /^Title/u })).toBeVisible()
    expect(within(rail).queryByRole('button', { name: /^Subtitle/u })).toBeNull()
    expect(screen.getByText('1 field unavailable')).toBeVisible()
    expect(screen.queryByText(/^No change:/u)).toBeNull()
    await userEvent.setup().click(screen.getByText('1 field unavailable'))
    expect(
      screen.getByText('This field is unavailable for the current service capability.'),
    ).toBeVisible()
  })

  describe('a field Automatic chose before Preview (#1575)', () => {
    const earlier =
      'Automatic chose a value before you entered Preview mode. Automatic does not write in Preview, and turning it on decides this field again.'
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const unchanged = (
      destination: 'authors' | 'title' | 'description',
      overrides: Partial<CaseDetailView['fields'][number]> = {},
    ) => ({
      ...titleField,
      classification: 'unsupported' as const,
      classificationCause: 'nothing_to_decide' as const,
      classificationReason: 'Nothing to decide for this field.',
      decisionActions: [],
      destination,
      editable: false,
      humanDecision: null,
      automaticDecision: null,
      needsAttention: false,
      navigationRole: 'inspect' as const,
      proposalId: `proposal-${destination}`,
      proposedValues: [],
      targetFingerprint: `fingerprint-${destination}`,
      ...overrides,
    })
    const open = async (field: string, fields: CaseDetailView['fields'][number][]) => {
      renderRoute(`/library?lens=all&preview=case-1&field=${field}`, {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields,
        })),
      })
      await screen.findByRole('navigation', { name: 'Review fields' })
    }

    it('says Automatic chose the value and shows it beside the current value', async () => {
      await open('authors', [
        unchanged('authors', {
          currentValue: 'Current Writer',
          earlierAutomaticValue: { kind: 'list', value: ['Ada Example'] },
        }),
        unchanged('title'),
      ])
      const rail = screen.getByRole('navigation', { name: 'Review fields' })
      expect(within(rail).getByRole('button', { name: /^Authors/u })).toHaveTextContent('No change')
      expect(screen.getByText(earlier)).toBeVisible()
      expect(screen.queryByText('No source offered a different value.')).toBeNull()
      const values = screen.getByLabelText('Authors current value')
      expect(values).toHaveTextContent(
        'Current valueCurrent WriterEarlier automatic choiceAda Example',
      )
      expect([...values.querySelectorAll('dt, dd')].map((node) => node.textContent)).toEqual([
        'Current value',
        'Current Writer',
        'Earlier automatic choice',
        'Ada Example',
      ])
    })

    it('shows a formatted Earlier automatic choice', async () => {
      await open('description', [
        unchanged('description', {
          currentValue: 'Current description.',
          earlierAutomaticValue: { kind: 'text', value: '<p>Earlier <b>bold</b></p><p>Then</p>' },
        }),
        unchanged('title'),
      ])
      const values = screen.getByLabelText('Description current value')
      const earlierValue = [...values.querySelectorAll('dd')][1]
      expect(earlierValue?.querySelector('.description-formatted')?.innerHTML).toBe(
        '<p>Earlier <strong>bold</strong></p><p>Then</p>',
      )
    })

    it('shows the note on a field the owner can enter a value for', async () => {
      await open('title', [
        unchanged('title', {
          earlierAutomaticValue: { kind: 'text', value: 'Earlier Title' },
          ownerControl: {
            entry: { maxCharacters: 512, suggestions: [] },
            subset: null,
            names: null,
            series: null,
            clear: false,
            current: null,
            withdraw: null,
          },
        }),
      ])
      expect(screen.getByText(earlier)).toBeVisible()
      expect(screen.getByLabelText('Title current value')).toHaveTextContent(
        'Earlier automatic choiceEarlier Title',
      )
      expect(screen.queryByText('No source offered a different value.')).toBeNull()
    })

    it('leaves an owner-entry field without an earlier choice as it was', async () => {
      await open('title', [
        unchanged('title', {
          ownerControl: {
            entry: { maxCharacters: 512, suggestions: [] },
            subset: null,
            names: null,
            series: null,
            clear: false,
            current: null,
            withdraw: null,
          },
        }),
      ])
      expect(screen.getByLabelText('Title current value')).not.toHaveTextContent(
        'Earlier automatic choice',
      )
      expect(screen.queryByText(earlier)).toBeNull()
      expect(screen.queryByText('No source offered a different value.')).toBeNull()
    })
  })

  describe('a field an earlier decision holds in Preview', () => {
    const HELD =
      'Your earlier choice still holds this field, so turning on Automatic leaves it as it is.'
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const unchanged = (
      destination: 'genres' | 'language' | 'title',
      overrides: Partial<CaseDetailView['fields'][number]> = {},
    ) => ({
      ...titleField,
      classification: 'unsupported' as const,
      classificationCause: 'nothing_to_decide' as const,
      classificationReason: 'Nothing to decide for this field.',
      decisionActions: [],
      destination,
      editable: false,
      humanDecision: null,
      automaticDecision: null,
      manualHold: false,
      needsAttention: false,
      navigationRole: 'inspect' as const,
      preservationOnly: false,
      proposalId: `proposal-${destination}`,
      targetFingerprint: `fingerprint-${destination}`,
      ...overrides,
    })
    const held = (
      destination: 'genres' | 'language',
      overrides: Partial<CaseDetailView['fields'][number]> = {},
    ) =>
      unchanged(destination, {
        classificationCause: 'held_in_preview',
        classificationReason: HELD,
        currentValue: 'Not set',
        proposedValues: [
          destination === 'genres'
            ? { kind: 'list', value: ['Fantasy'] }
            : { kind: 'text', value: 'English' },
        ],
        ...overrides,
      })
    const genresControl = {
      entry: null,
      subset: {
        maxItems: 32,
        options: [{ value: 'Fantasy', current: false, proposed: true, previous: false }],
      },
      names: null,
      series: null,
      clear: false,
      current: [],
      withdraw: null,
    }
    const open = async (field: string, fields: CaseDetailView['fields'][number][]) => {
      renderRoute(`/library?lens=all&preview=case-1&field=${field}`, {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields,
        })),
      })
      return await screen.findByRole('navigation', { name: 'Review fields' })
    }

    it.each([
      ['genres', /^Genres/u, { ownerControl: genresControl }],
      ['language', /^Language/u, {}],
    ] as const)(
      'reads Decided on %s and says the hold keeps Automatic off, with no Resume',
      async (destination, tab, overrides) => {
        const rail = await open(destination, [
          held(destination, overrides),
          unchanged('title', { proposedValues: [] }),
        ])
        expect(within(rail).getByRole('button', { name: tab })).toHaveTextContent('Decided')
        expect(screen.getByText(HELD)).toBeVisible()
        expect(screen.queryByRole('button', { name: 'Resume automatic handling' })).toBeNull()
        expect(screen.queryByText('No source offered a different value.')).toBeNull()
      },
    )

    it('still offers the pin and the owner entry on a held field', async () => {
      await open('genres', [
        held('genres', {
          ownerControl: genresControl,
          pinControl: { pin: 'available', unpin: false },
        }),
        unchanged('title', { proposedValues: [] }),
      ])
      expect(screen.getByRole('button', { name: 'Pin this value' })).toBeVisible()
      expect(screen.getByRole('button', { name: 'Choose genres' })).toBeVisible()
    })

    it('says nothing of an unheld field a source offers another value for', async () => {
      await open('language', [
        unchanged('language', {
          currentValue: 'Not set',
          proposedValues: [{ kind: 'text', value: 'English' }],
        }),
        unchanged('title', { proposedValues: [] }),
      ])
      expect(screen.getByLabelText('Language current value')).toBeVisible()
      expect(document.querySelector('.decision-context')).toBeNull()
      expect(screen.queryByText('No source offered a different value.')).toBeNull()
    })
  })

  describe('the fields with nothing to decide (#1514)', () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    // The server's cause code decides each row; the reason is only printed (#1791).
    const context = (
      destination: 'subtitle' | 'publisher' | 'language',
      cause: FieldCause,
      reason: string,
    ) => ({
      ...titleField,
      classification: 'unsupported' as const,
      classificationCause: cause,
      classificationReason: reason,
      destination,
      editable: false,
      inventoryRole: 'contextual' as const,
      needsAttention: false,
      navigationRole: 'inspect' as const,
      proposalId: `proposal-${destination}`,
      proposedValues: [],
      targetFingerprint: `fingerprint-${destination}`,
    })
    const unchanged = 'Nothing to decide for this field.'
    const waiting = 'This field is waiting for the library to accept changes to it again.'
    const open = async (fields: CaseDetailView['fields'][number][]) => {
      renderRoute('/library?lens=all&preview=case-1&field=title', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...detail,
          fields: [titleField, ...fields],
        })),
      })
      await screen.findByRole('navigation', { name: 'Review fields' })
      const details = document.querySelector<HTMLDetailsElement>('.automatic-resolution-details')
      if (!details) throw new Error('the panel is missing')
      return details
    }
    const rowOf = (details: HTMLElement, name: string) => {
      const row = within(details).getByText(name).closest('.automatic-resolution-row')
      if (!(row instanceof HTMLElement)) throw new Error(`no row for ${name}`)
      return row
    }

    it('names one unchanged field and why nothing changed', async () => {
      const details = await open([context('subtitle', 'nothing_to_decide', unchanged)])
      expect(details.querySelector('summary')).toHaveTextContent(/^No change: SubtitleShow why$/u)
      await userEvent.setup().click(within(details).getByText('Show why'))
      // Open, the control says what a press now does.
      expect(details.querySelector('summary')).toHaveTextContent(/^No change: SubtitleHide$/u)
      const row = rowOf(details, 'Subtitle')
      expect(row).toHaveTextContent('No source offered a different value.')
      expect(row).not.toHaveTextContent(/✓|No eligible change|nothing to decide/u)
      expect(within(row).queryByText(/Waiting|Unavailable/u)).toBeNull()
    })

    it('names every unchanged field in their order', async () => {
      const details = await open([
        context('subtitle', 'nothing_to_decide', unchanged),
        context(
          'publisher',
          'nothing_to_decide',
          'No source offered a different value. You can enter your own.',
        ),
      ])
      expect(details.querySelector('summary')).toHaveTextContent(
        /^No change: Subtitle, PublisherShow why$/u,
      )
    })

    it('says a waiting field is waiting, apart from the unchanged ones', async () => {
      const details = await open([context('publisher', 'external_field_failure', waiting)])
      expect(details.querySelector('summary')).toHaveTextContent(/^1 field waitingShow why$/u)
      await userEvent.setup().click(within(details).getByText('Show why'))
      const row = rowOf(details, 'Publisher')
      expect(row).toHaveClass('is-waiting')
      expect(within(row).getByText('Waiting')).toBeVisible()
      expect(row).toHaveTextContent(waiting)
    })

    it('names both kinds when the list holds both, keeping the field order', async () => {
      const details = await open([
        context('subtitle', 'nothing_to_decide', unchanged),
        context('publisher', 'external_field_failure', waiting),
        context('language', 'nothing_to_decide', unchanged),
      ])
      expect(details.querySelector('summary')).toHaveTextContent(
        /^No change: Subtitle, Language1 field waitingShow why$/u,
      )
      expect(
        [...details.querySelectorAll('.automatic-resolution-row strong')].map(
          (node) => node.firstChild?.textContent,
        ),
      ).toEqual(['Subtitle', 'Publisher', 'Language'])
      expect(rowOf(details, 'Subtitle')).toHaveClass('is-unchanged')
      expect(rowOf(details, 'Publisher')).toHaveClass('is-waiting')
    })

    // Rewording the server's reason moves no row: the code decides it (#1791).
    const shown = async (cause: FieldCause, reason: string) => {
      const details = await open([context('publisher', cause, reason)])
      await userEvent.setup().click(within(details).getByText('Show why'))
      return { details, row: rowOf(details, 'Publisher') }
    }

    it('reads a reworded unchanged reason as No change', async () => {
      const { details, row } = await shown('nothing_to_decide', 'Reworded: nothing differs here.')
      expect(details.querySelector('summary')).toHaveTextContent(/^No change: PublisherHide$/u)
      expect(row).toHaveClass('is-unchanged')
      expect(row).toHaveTextContent('No source offered a different value.')
      expect(within(row).queryByText(/Waiting|Unavailable/u)).toBeNull()
    })

    it('reads a waiting code as Waiting whatever its reason says', async () => {
      const reason = 'The library connection is down.'
      const { details, row } = await shown('external_connection_failure', reason)
      expect(details.querySelector('summary')).toHaveTextContent(/^1 field waitingHide$/u)
      expect(row).toHaveClass('is-waiting')
      expect(within(row).getByText('Waiting')).toBeVisible()
      expect(row).toHaveTextContent(reason)
    })

    it('reads an unavailable code as Unavailable though its reason says waiting', async () => {
      const reason = 'This field is waiting for the library connection to recover.'
      const { details, row } = await shown('unsupported', reason)
      expect(details.querySelector('summary')).toHaveTextContent(/^1 field unavailableHide$/u)
      expect(row).toHaveClass('is-unavailable')
      expect(within(row).getByText('Unavailable')).toBeVisible()
      expect(row).toHaveTextContent(reason)
    })

    it('reads an unchanged code as No change though its reason says waiting', async () => {
      const { details, row } = await shown('nothing_to_decide', waiting)
      expect(details.querySelector('summary')).toHaveTextContent(/^No change: PublisherHide$/u)
      expect(row).toHaveClass('is-unchanged')
      expect(row).not.toHaveTextContent(waiting)
      expect(within(row).queryByText(/Waiting|Unavailable/u)).toBeNull()
    })

    it('hides a reworded review reason on a field with nothing to decide', async () => {
      const { row } = await shown('review_needed', 'Reworded attention line.')
      expect(row).toHaveClass('is-unavailable')
      expect(row).toHaveTextContent('Nothing to decide for this field.')
      expect(row).not.toHaveTextContent('Reworded attention line.')
    })

    it('shows a review-worded reason when the code is not a review', async () => {
      const { row } = await shown('unsupported', 'This field needs your choice.')
      expect(row).toHaveClass('is-unavailable')
      expect(row).toHaveTextContent('This field needs your choice.')
      expect(row).not.toHaveTextContent('Nothing to decide for this field.')
    })
  })

  it('presents a date and year as one publication field', async () => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('workspace fixture requires a title field')
    const publicationDate = {
      ...titleField,
      destination: 'publishedDate' as const,
      proposalId: 'proposal-publication-date',
      targetFingerprint: 'fingerprint-publication-date',
    }
    const publicationYear = {
      ...titleField,
      destination: 'publishedYear' as const,
      inventoryRole: 'contextual' as const,
      proposalId: 'proposal-publication-year',
      targetFingerprint: 'fingerprint-publication-year',
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [publicationDate, publicationYear],
      })),
    }
    renderRoute('/library?lens=all&preview=case-1&field=publishedYear', http)

    const rail = await screen.findByRole('navigation', { name: 'Review fields' })
    expect(within(rail).getByRole('button', { name: /^Publication date/u })).toBeVisible()
    expect(within(rail).queryByRole('button', { name: /^PublishedYear/u })).toBeNull()
  })

  it('uses non-animated rail movement when reduced motion is requested', async () => {
    const originalScrollTo = HTMLElement.prototype.scrollTo
    const scrollTo = vi.fn()
    Object.defineProperty(HTMLElement.prototype, 'scrollTo', {
      configurable: true,
      value: scrollTo,
    })
    const original = window.matchMedia
    window.matchMedia = vi.fn((query: string) => ({
      matches: query === '(prefers-reduced-motion: reduce)',
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }))
    try {
      renderRoute('/library?lens=all&preview=case-1&field=title')
      await screen.findByRole('radio', { name: 'Choose current value: Old title' })
      expect(scrollTo).toHaveBeenCalledWith(expect.objectContaining({ behavior: 'auto' }))
    } finally {
      window.matchMedia = original
      Object.defineProperty(HTMLElement.prototype, 'scrollTo', {
        configurable: true,
        value: originalScrollTo,
      })
    }
  })

  it('centres a positioned rail from viewport coordinates and its existing scroll', async () => {
    const originalScrollTo = HTMLElement.prototype.scrollTo
    const originalRect = HTMLElement.prototype.getBoundingClientRect
    const scrollLeft = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'scrollLeft')
    const clientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth')
    const scrollTo = vi.fn()
    Object.defineProperty(HTMLElement.prototype, 'scrollTo', {
      configurable: true,
      value: scrollTo,
    })
    Object.defineProperty(HTMLElement.prototype, 'scrollLeft', {
      configurable: true,
      get(this: HTMLElement) {
        return this.classList.contains('field-filmstrip')
          ? 40
          : Number(scrollLeft?.get?.call(this) ?? 0)
      },
    })
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
      configurable: true,
      get(this: HTMLElement) {
        return this.classList.contains('field-filmstrip')
          ? 300
          : Number(clientWidth?.get?.call(this) ?? 0)
      },
    })
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (
      this: HTMLElement,
    ) {
      if (this.classList.contains('field-filmstrip')) return { left: 240, width: 300 } as DOMRect
      if (this.getAttribute('aria-current') === 'true') return { left: 540, width: 100 } as DOMRect
      return originalRect.call(this)
    })
    try {
      renderRoute('/library?lens=all&preview=case-1&field=title')
      await screen.findByRole('radio', { name: 'Choose current value: Old title' })
      expect(scrollTo).toHaveBeenCalledWith(expect.objectContaining({ left: 240 }))
    } finally {
      vi.restoreAllMocks()
      Object.defineProperty(HTMLElement.prototype, 'scrollTo', {
        configurable: true,
        value: originalScrollTo,
      })
      if (scrollLeft) Object.defineProperty(HTMLElement.prototype, 'scrollLeft', scrollLeft)
      if (clientWidth) Object.defineProperty(HTMLElement.prototype, 'clientWidth', clientWidth)
    }
  })

  it('loads later attention pages until completion finds a deliberate next-work choice', async () => {
    const user = userEvent.setup()
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('detail fixture requires a title field')
    const settled: CaseDetailView = {
      ...detail,
      fields: [
        {
          ...titleField,
          needsAttention: false,
          humanDecision: {
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'decision-page',
            destination: 'title' as const,
            occurred_at: 1,
            outcome: 'keep_current',
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: null,
            target_fingerprint: titleField.targetFingerprint,
          },
        },
      ],
    }
    let current = detail
    const getAttention = vi.fn<ReviewHttp['getAttention']>(async (search) =>
      search.cursor
        ? {
            total: 2,
            items: [
              {
                id: 'case-2',
                destination: 'authors' as const,
                title: 'Later page work',
                authors: [],
                library: 'Books',
                mediaKind: 'epub' as const,
                notices: [],
                provenance: [],
                workAttentionCount: 1,
              },
            ],
          }
        : {
            total: 2,
            nextCursor: 'later',
            items: [
              {
                id: 'case-1',
                destination: 'title' as const,
                title: 'A Book',
                authors: [],
                library: 'Books',
                mediaKind: 'epub' as const,
                notices: [],
                provenance: [],
                workAttentionCount: 1,
              },
            ],
          },
    )
    const http: ReviewHttp = {
      ...createHttp(),
      getAttention,
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id: string) =>
        id === 'case-2'
          ? {
              ...detail,
              id,
              title: 'Later page work',
              fields: [
                { ...titleField, destination: 'authors' as const, currentValue: 'Later author' },
              ],
            }
          : current,
      ),
      recordDecision: vi.fn(async () => {
        current = settled
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner',
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-page',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: titleField.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: titleField.targetFingerprint,
        }
      }),
    }
    const first = renderRoute('/library?lens=all&preview=case-1&field=title', http)

    await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
    expect(await screen.findByText('Review complete')).toBeVisible()
    expect(await screen.findByRole('button', { name: 'Review next work' })).toBeVisible()
    expect(getAttention).toHaveBeenCalledWith(
      { cursor: 'later' },
      expect.any(AbortSignal),
      'foreground',
    )
    await user.click(screen.getByRole('button', { name: 'Review next work' }))
    await waitFor(() =>
      expect(first.router.state.location.search).toMatchObject({
        preview: 'case-2',
        field: 'authors',
        attentionCursor: 'later',
      }),
    )
    await user.click(await screen.findByRole('link', { name: 'Evidence' }))
    const emitted = first.router.state.location.href
    cleanup()
    const fresh = renderRoute(emitted, http)
    expect(fresh.queryClient).not.toBe(first.queryClient)
    await user.click(await screen.findByRole('link', { name: 'Back to work' }))
    expect(await screen.findByRole('heading', { name: 'Later page work' })).toBeVisible()
    expect(
      await screen.findByRole('radio', { name: 'Choose current value: Later author' }),
    ).toBeVisible()
  })

  it('clears the cursor but keeps the open work when the Library search query changes', async () => {
    const user = userEvent.setup()
    const { router } = renderRoute('/library?lens=all&q=first&cursor=next&preview=case-1')

    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    await user.clear(screen.getByLabelText('Search title, author, identifier, library, or format'))
    await user.type(
      screen.getByLabelText('Search title, author, identifier, library, or format'),
      'second',
    )

    // A new page of results starts at the first page, but the work under review
    // stays open even when the search no longer lists its card.
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', preview: 'case-1', q: 'second' }),
    )
    expect(screen.getByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
  })

  it.each(['absent', 'error'] as const)(
    'keeps the selected work through a search that settles %s and clears only its rows',
    async (result) => {
      let settle: ((value: LibraryView) => void) | undefined
      let reject: ((error: Error) => void) | undefined
      const getLibrary = vi.fn<ReviewHttp['getLibrary']>(async (search) => {
        if (!search.q) return library
        return new Promise<LibraryView>((resolve, refuse) => {
          settle = resolve
          reject = refuse
        })
      })
      const { router } = renderRoute('/library?lens=all&preview=case-1', {
        ...createHttp(),
        getLibrary,
      })
      expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
      await act(async () => {
        await router.navigate({
          to: '/library',
          search: { lens: 'all', preview: 'case-1', q: 'pending' },
        })
      })
      // The previous rows stay in place, busy, until the URL's own read settles.
      const list = document.querySelector<HTMLElement>('.library-work-list')
      await waitFor(() => expect(list).toHaveAttribute('aria-busy', 'true'))
      expect(screen.getByRole('button', { name: /^A Book\./u })).toBeVisible()
      expect(screen.queryByText('Loading works…')).toBeNull()
      expect(screen.getByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
      await act(async () => {
        if (result === 'absent')
          settle?.({
            ...library,
            works: [],
            counts: {
              attention: 0,
              all: 0,
              clear: 0,
              notMatched: 0,
              failed: 0,
              flagged: 0,
              new: 0,
            },
          })
        else reject?.(new Error('Collection unavailable'))
      })
      // Search scopes the result list; the case read keeps the selection (#1365).
      await waitFor(() => expect(screen.queryByRole('button', { name: /^A Book\./u })).toBeNull())
      expect(screen.getByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
      expect(screen.queryByText(/not in the current list of works/u)).toBeNull()
      expect(screen.queryByText(/Selected work could not be loaded\./u)).toBeNull()
      expect(list).not.toHaveAttribute('aria-busy')
      await act(async () => {
        await router.navigate({
          to: '/library',
          search: { lens: 'all', preview: 'case-1', q: 'later' },
        })
      })
      expect(screen.getByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
      // Rows a settled read already cleared are never revived for a later read.
      expect(screen.queryByRole('button', { name: /^A Book\./u })).toBeNull()
    },
  )

  it('keeps the latest Library query when a prior replacement finishes late', async () => {
    const user = userEvent.setup()
    const { router } = renderRoute('/library?lens=all&q=first&cursor=next&preview=case-1')
    await screen.findByRole('heading', { level: 2, name: 'A Book' })
    const originalNavigate = router.navigate.bind(router)
    let releaseClear: (() => void) | undefined
    let replacements = 0
    const delayedNavigate = vi.spyOn(router, 'navigate').mockImplementation((options) => {
      replacements += 1
      if (replacements !== 1) return originalNavigate(options)
      return new Promise((resolve, reject) => {
        releaseClear = () => {
          void originalNavigate(options).then(resolve, reject)
        }
      })
    })
    const query = screen.getByLabelText('Search title, author, identifier, library, or format')

    await user.clear(query)
    await waitFor(() => expect(replacements).toBe(1))
    await user.type(query, 'second')
    expect(query).toHaveValue('second')
    act(() => releaseClear?.())

    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', preview: 'case-1', q: 'second' }),
    )
    expect(replacements).toBe(2)
    delayedNavigate.mockRestore()
  })

  it('coalesces a cleared Library query before its route load begins', async () => {
    const getLibrary = vi.fn<ReviewHttp['getLibrary']>(async () => library)
    const { router } = renderRoute('/library?lens=all&q=first&cursor=next&preview=case-1', {
      ...createHttp(),
      getLibrary,
    })
    await screen.findByRole('heading', { level: 2, name: 'A Book' })
    const query = screen.getByLabelText('Search title, author, identifier, library, or format')
    vi.useFakeTimers()
    try {
      fireEvent.change(query, { target: { value: '' } })
      fireEvent.change(query, { target: { value: 'second' } })
      expect(query).toHaveValue('second')
      expect(getLibrary.mock.calls.map(([search]) => search)).not.toContainEqual({
        lens: 'all',
        preview: 'case-1',
      })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(150)
      })
      vi.useRealTimers()
      await waitFor(() =>
        expect(router.state.location.search).toEqual({
          lens: 'all',
          preview: 'case-1',
          q: 'second',
        }),
      )

      const searches = getLibrary.mock.calls.map(([search]) => search)
      expect(searches.filter((search) => search.q === 'second')).toHaveLength(1)
      expect(searches).not.toContainEqual({ lens: 'all', preview: 'case-1' })
    } finally {
      vi.useRealTimers()
    }
  })

  it('relinquishes a pending Library query to a same-route URL change', async () => {
    const getLibrary = vi.fn<ReviewHttp['getLibrary']>(async () => library)
    const { router } = renderRoute('/library?lens=all&q=first&cursor=next&preview=case-1', {
      ...createHttp(),
      getLibrary,
    })
    await screen.findByRole('heading', { level: 2, name: 'A Book' })
    const query = screen.getByLabelText('Search title, author, identifier, library, or format')
    vi.useFakeTimers()
    try {
      fireEvent.change(query, { target: { value: 'typed' } })
      await act(async () => {
        await router.navigate({
          to: '/library',
          search: { lens: 'needs_attention', preview: 'case-1', q: 'first' },
        })
        await Promise.resolve()
      })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(150)
      })
      vi.useRealTimers()

      expect(router.state.location.search).toEqual({
        lens: 'needs_attention',
        preview: 'case-1',
        q: 'first',
      })
      expect(getLibrary.mock.calls.map(([search]) => search)).not.toContainEqual({
        lens: 'all',
        preview: 'case-1',
        q: 'typed',
      })
    } finally {
      vi.useRealTimers()
    }
  })

  it('starts a later owner query after invalidating an active Library replacement', async () => {
    const { router } = renderRoute('/library?lens=all&q=first&cursor=next&preview=case-1')
    await screen.findByRole('heading', { level: 2, name: 'A Book' })
    const originalNavigate = router.navigate.bind(router)
    let releaseFirst: (() => void) | undefined
    let libraryReplacements = 0
    const delayedNavigate = vi.spyOn(router, 'navigate').mockImplementation((options) => {
      if (options.from !== '/library') return originalNavigate(options)
      libraryReplacements += 1
      if (libraryReplacements !== 1) return originalNavigate(options)
      if (typeof options.search === 'function') options.search(router.state.location.search)
      return new Promise((resolve) => {
        releaseFirst = resolve
      })
    })
    const query = screen.getByLabelText('Search title, author, identifier, library, or format')
    vi.useFakeTimers()
    try {
      fireEvent.change(query, { target: { value: 'first ' } })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(150)
      })
      expect(libraryReplacements).toBe(1)
      await act(async () => {
        await originalNavigate({
          to: '/library',
          search: { lens: 'needs_attention', preview: 'case-1', q: 'first' },
        })
        await Promise.resolve()
      })
      fireEvent.change(query, { target: { value: 'latest' } })
      await act(async () => {
        await vi.advanceTimersByTimeAsync(150)
        releaseFirst?.()
        await Promise.resolve()
        await vi.advanceTimersByTimeAsync(150)
      })
      vi.useRealTimers()

      await waitFor(() =>
        expect(router.state.location.search).toEqual({
          lens: 'needs_attention',
          preview: 'case-1',
          q: 'latest',
        }),
      )
      expect(libraryReplacements).toBe(2)
    } finally {
      vi.useRealTimers()
      delayedNavigate.mockRestore()
    }
  })

  it('starts a fresh Library search after a rejected replacement', async () => {
    const user = userEvent.setup()
    const { router } = renderRoute('/library?lens=all&q=first&cursor=next&preview=case-1')
    await screen.findByRole('heading', { level: 2, name: 'A Book' })
    const failedNavigate = vi
      .spyOn(router, 'navigate')
      .mockRejectedValueOnce(new Error('route unavailable'))
    const query = screen.getByLabelText('Search title, author, identifier, library, or format')

    await user.clear(query)
    await waitFor(() => expect(failedNavigate).toHaveBeenCalledTimes(1))
    await user.clear(query)
    await user.type(query, 'second')

    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', preview: 'case-1', q: 'second' }),
    )
    failedNavigate.mockRestore()
  })

  it('does not revive queued Library search after leaving the route', async () => {
    const user = userEvent.setup()
    let releaseFirst: (() => void) | undefined
    const { router } = renderRoute('/library?lens=all&q=first&cursor=next&preview=case-1')
    await screen.findByRole('heading', { level: 2, name: 'A Book' })
    const originalNavigate = router.navigate.bind(router)
    let libraryReplacements = 0
    const delayedNavigate = vi.spyOn(router, 'navigate').mockImplementation((options) => {
      if (options.from !== '/library') return originalNavigate(options)
      libraryReplacements += 1
      if (libraryReplacements !== 1) return originalNavigate(options)
      return new Promise((resolve) => {
        releaseFirst = resolve
      })
    })
    const query = screen.getByLabelText('Search title, author, identifier, library, or format')

    await user.clear(query)
    await waitFor(() => expect(releaseFirst).toBeTypeOf('function'))
    await user.type(query, 'second')
    await originalNavigate({
      to: '/activity',
      search: { eventType: 'all', rangeDays: 30, page: 1, pageSize: 25 },
    })
    await screen.findByRole('heading', { name: 'Activity' })
    await originalNavigate({ to: '/policy', search: { section: 'identity' } })
    await screen.findByRole('heading', { name: 'Library policy' })
    await act(async () => {
      releaseFirst?.()
      await Promise.resolve()
    })

    expect(router.state.location.pathname).toBe('/policy')
    expect(libraryReplacements).toBe(1)
    delayedNavigate.mockRestore()
  })

  it('shows an off-page preview deep link from its case read without detail-only identity', async () => {
    const emptyLibrary: LibraryView = {
      lens: 'all',
      listing: library.listing,
      page: 1,
      counts: { attention: 0, all: 0, clear: 0, notMatched: 0, failed: 0, flagged: 0, new: 0 },
      works: [],
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async () => emptyLibrary),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        subtitle: 'internal identity',
      })),
    }
    renderRoute('/library?lens=all&preview=case-1', http)

    // The case read carries the same readable title, authors, library and
    // format a Library row does (#1365).
    expect(await screen.findByRole('heading', { level: 2, name: 'A Book' })).toBeVisible()
    expect(screen.queryByText('This work is not in the current list of works.')).toBeNull()
    expect(screen.queryByText('internal identity')).toBeNull()
    expect(screen.queryByRole('link', { name: /Open full review|Open all evidence/u })).toBeNull()
  })

  it('keeps Evidence as a read-only diagnostic instead of a Library decision surface', async () => {
    const { router } = renderRoute('/review/case-1?subview=evidence&field=title', createHttp())

    expect(await screen.findByRole('heading', { name: 'A Book' })).toBeVisible()
    expect(router.state.location.pathname).toBe('/review/case-1')
    expect(screen.getByRole('heading', { name: 'Evidence' })).toBeVisible()
    expect(screen.queryByRole('radio', { name: /Choose current value/u })).toBeNull()
  })

  it('aborts a superseded critical load and renders only the current route result', async () => {
    const signals = new Map<LibrarySearch['lens'], AbortSignal>()
    let resolveFirst: ((value: LibraryView) => void) | undefined
    const withTitle = (title: string): LibraryView => ({
      ...library,
      works: library.works.map((work, index) => (index === 0 ? { ...work, title } : work)),
    })
    const current = withTitle('Current result')
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn((search: LibrarySearch, signal?: AbortSignal): Promise<LibraryView> => {
        if (signal) signals.set(search.lens, signal)
        if (search.lens === 'no_attention_needed') return Promise.resolve(current)
        // The lens=all read is the library summary, which every lens keeps.
        if (search.lens === 'all') return Promise.resolve(library)
        return new Promise<LibraryView>((resolve) => {
          resolveFirst = resolve
        })
      }),
    }
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const router = createApplicationRouter(
      http,
      queryClient,
      createMemoryHistory({ initialEntries: ['/library?lens=needs_attention'] }),
    )
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    )
    await waitFor(() => expect(http.getLibrary).toHaveBeenCalledTimes(2))
    await router.navigate({ to: '/library', search: { lens: 'no_attention_needed' } })
    resolveFirst?.(withTitle('Stale result'))

    expect(await screen.findByRole('button', { name: /^Current result\./u })).toBeVisible()
    expect(screen.queryByRole('button', { name: /^Stale result\./u })).toBeNull()
    expect(signals.get('needs_attention')?.aborted).toBe(true)
    expect(signals.get('all')?.aborted).toBe(false)
    expect(http.getLibrary).toHaveBeenCalledTimes(3)
  })

  it.each([false, true])(
    'names mixed permission and held scope while paused: %s (#1286)',
    async (paused) => {
      const view = activity({
        paused,
        configured_libraries: ['fiction', 'history', 'research'].map((name) => ({
          connection: 'primary',
          library: name,
          prepared: { automatic: 1, human: 0, total: 1, stale_manifest: 0 },
        })),
        // Research shelf is held for an unexpected write: it cannot be given
        // permission, so it is never said to need it (#1286 X12).
        capabilities: ['fiction', 'history', 'research'].map((name) => ({
          connection: 'primary',
          library: name,
          state: name === 'research' ? ('not_ready' as const) : ('allowed' as const),
          destinations: [
            {
              consented: name === 'fiction',
              destination: 'title' as const,
              prepared: 1,
              state:
                name === 'research'
                  ? ('unexpected_effect_behavior' as const)
                  : ('allowed' as const),
            },
          ],
        })),
        waiting: {
          applying: 0,
          awaiting_permission: 1,
          awaiting_preparation: 0,
          held_for_recovery: 0,
          retrying: 0,
          scheduled: 0,
        },
      })
      const named = settingsView()
      const [shelf] = named.document.libraries
      if (!shelf) throw new Error('the settings fixture configures a library')
      const http: ReviewHttp = {
        ...createHttp(),
        getSettings: vi.fn(async () => ({
          ...named,
          document: {
            ...named.document,
            libraries: ['fiction', 'history', 'research'].map((name) => ({
              ...shelf,
              name,
              display_name:
                name === 'fiction'
                  ? 'Fiction Shelf'
                  : name === 'history'
                    ? 'History Room'
                    : 'Research Shelf',
            })),
          },
        })),
        getActivityConsent: vi.fn(async () => consentOf(view)),
        getLibrary: vi.fn(async () => ({ ...library, counts: { ...library.counts, all: 5 } })),
      }
      renderRoute('/library?lens=all', http)

      const heading = await screen.findByRole('heading', {
        name: `5 works are in Library. Writes are ${paused ? 'paused' : 'on'} for Fiction Shelf. History Room needs permission. Writes to Research Shelf are held`,
      })
      const notice = heading.closest('section')
      if (!notice) throw new Error('the handoff notice is a section')
      // What writes wait on is said once, in one sentence.
      // Beside a library that already writes, the line says nothing else is.
      expect(notice).toHaveTextContent('Nothing else is written until you give permission.')
      expect(notice).not.toHaveTextContent('Review current write permissions')
      expect(notice).not.toHaveTextContent('Readiness is checked when you open the review.')
      expect(within(notice).getAllByText(/until you give permission/u)).toHaveLength(1)
    },
  )

  it('offers the completion handoff inside Library with one action for every eligible destination', async () => {
    const user = userEvent.setup()
    const view = activity({
      configured_libraries: [
        {
          connection: 'primary',
          library: 'fiction',
          prepared: { automatic: 4, human: 6, total: 10, stale_manifest: 0 },
        },
      ],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'partially_allowed',
          destinations: [
            { consented: false, destination: 'title' as const, prepared: 4, state: 'allowed' },
            {
              consented: false,
              destination: 'cover' as const,
              prepared: 6,
              state: 'insufficient_permission',
            },
          ],
        },
      ],
      waiting: {
        applying: 0,
        awaiting_permission: 4,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled: 0,
      },
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => ({
        ...idlePreparation,
        schema_version: 'review-preparation-v3' as const,
        recovery_required: false,
        active: true,
        actionable: false,
        paused: false,
        libraries: [
          {
            scan_id: 'scan-1',
            connection: 'primary',
            library: 'fiction',
            library_id: 'library-1',
            state: 'processing' as const,
            checked: 9,
            total: 12,
            ready: 9,
            blocked: 0,
            recorded: 0,
            not_matched: 0,
            rescan_requested: false,
            discovery_failure: null,
            next_scan_at: null,
            stages: [],
          },
        ],
      })),
      getActivity: vi.fn(async () => view),
      getActivityConsent: vi.fn(async () => consentOf(view)),
      // The heading counts works in Library, not the scan's 9 ready cases (#1284).
      getLibrary: vi.fn(async () => ({ ...library, counts: { ...library.counts, all: 12 } })),
    }
    vi.mocked(http.getActivityPermissionReadiness).mockResolvedValue(permissionReadiness(view))
    renderRoute('/library?lens=all', http)

    // One compact notice inside the existing Library flow: what is in Library,
    // what the write state is, and the single action that changes it (#641, #639).
    expect(
      await screen.findByRole('heading', { name: '12 works are in Library. Writes are off' }),
    ).toBeVisible()
    // The notice reads the narrow consent read, never Activity history (#1236).
    expect(http.getActivity).not.toHaveBeenCalled()
    // Preparation still running does not withdraw the action.
    expect(
      screen.getByText(
        'Nothing is written until you give permission. Preparation continues meanwhile.',
      ),
    ).toBeVisible()
    // The page title, the Attention decision and status share one toolbar,
    // title then toggle, so focus order matches the visual order at every width (#1013).
    const controls = document.querySelector('header[aria-label="Library controls"]')
    const notices = document.querySelectorAll('.cm-library-handoff')
    expect(notices).toHaveLength(1)
    expect(controls?.firstElementChild).toBe(
      screen.getByRole('heading', { level: 1, name: 'Library' }).closest('.library-title'),
    )
    expect(controls?.children[1]).toBe(screen.getByRole('button', { name: /^Attention/u }))
    expect(controls?.lastElementChild).toBe(notices[0])
    await user.click(screen.getByRole('link', { name: 'Review write permissions' }))
    expect(await screen.findByRole('heading', { name: 'Write permissions' })).toBeVisible()
    expect(http.activityCommand).not.toHaveBeenCalled()
    await user.click(await screen.findByRole('checkbox', { name: /fiction/u }))
    await user.click(screen.getByRole('button', { name: 'Confirm write permissions' }))

    // Every eligible destination, and only those, after explicit review.
    expect(http.activityCommand).toHaveBeenCalledWith('activity/consent', {
      grants: [{ library: 'fiction', destinations: ['title'] }],
    })

    // Selected work keeps the same toolbar, in the same order, with one notice;
    // Back to works leads the workspace instead (#1284).
    cleanup()
    renderRoute('/library?lens=all&preview=case-1', http)
    expect(
      await screen.findByRole('heading', { name: '12 works are in Library. Writes are off' }),
    ).toBeVisible()
    const selectedNotices = document.querySelectorAll('.cm-library-handoff')
    const selectedControls = document.querySelector('header[aria-label="Library controls"]')
    expect(selectedNotices).toHaveLength(1)
    expect(document.querySelector('.compact-workspace-controls')).toBeNull()
    expect([...(selectedControls?.children ?? [])].map((child) => child.className)).toEqual([
      'library-title',
      'attention-toggle',
      'review-keys-toggle',
      'review-keys-dialog',
      selectedNotices[0]?.className,
    ])
    expect(document.querySelector('.library-workspace')?.firstElementChild).toBe(
      screen.getByRole('button', { name: 'Back to works' }),
    )
  })

  it('refreshes the notice on an activity invalidation and polls only while the stream is degraded', async () => {
    const off = activity({
      configured_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [
            { consented: false, destination: 'title' as const, prepared: 2, state: 'allowed' },
          ],
        },
      ],
      waiting: {
        applying: 0,
        awaiting_permission: 2,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled: 0,
      },
    })
    const enabled = { ...off, waiting: { ...off.waiting, awaiting_permission: 0, scheduled: 2 } }
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => ({
        ...idlePreparation,
        schema_version: 'review-preparation-v3' as const,
        recovery_required: false,
        active: false,
        actionable: false,
        paused: false,
        libraries: [],
      })),
      getActivityConsent: vi
        .fn<ReviewHttp['getActivityConsent']>()
        .mockResolvedValueOnce(consentOf(off))
        .mockResolvedValue(consentOf(enabled)),
    }
    const updates = createLiveStream()
    renderRoute('/library?lens=all', http, updates)
    expect(
      await screen.findByRole('heading', { name: '1 work is in Library. Writes are off' }),
    ).toBeVisible()

    // While live, the `activity` frame is what brings the notice up to date.
    await act(async () => {
      updates.announce({ sequence: 1, subject: null, topic: 'activity' })
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 20))
    })
    expect(
      await screen.findByRole('heading', {
        name: '1 work is in Library. Writes are on',
      }),
    ).toBeVisible()
    expect(http.getActivityConsent).toHaveBeenCalledTimes(2)
    expect(http.getActivity).not.toHaveBeenCalled()

    vi.useFakeTimers()
    onTestFinished(() => {
      vi.useRealTimers()
    })
    await act(async () => vi.advanceTimersByTimeAsync(31_000))
    expect(http.getActivityConsent).toHaveBeenCalledTimes(2)
    // Degraded, the 15 s cadence is the fallback, and only then.
    act(() => updates.setState('degraded'))
    await act(async () => vi.advanceTimersByTimeAsync(15_100))
    expect(http.getActivityConsent).toHaveBeenCalledTimes(3)
    await act(async () => vi.advanceTimersByTimeAsync(15_000))
    expect(http.getActivityConsent).toHaveBeenCalledTimes(4)
    expect(http.getActivity).not.toHaveBeenCalled()
  })
})

const providerRailWork = library.works[0]
const providerRailField = detail.fields[0]
if (!providerRailWork || !providerRailField) throw new Error('Provider rail fixtures are missing')

describe('Provider evidence rail', () => {
  it('groups a failed preparation separately from complete zero-attention work', async () => {
    const failed = {
      ...providerRailWork,
      id: 'failed',
      reviewCaseId: undefined,
      detailUrl: null,
      detailKind: null,
      attentionCount: 0,
      preparationOutcomes: [],
      preparation: {
        attempt: 3,
        checkGivenUp: false,
        diagnosticReference: 'prep-transient',
        mediaHealth: [],
        provider: null,
        reason: 'Preparation stopped after three tries.',
        recovery: 'Scan this library again to retry it.',
        recoveryAttempt: 0,
        stage: 'provider' as const,
        status: 'transient' as const,
      },
    }
    const http = Object.assign(createHttp(), {
      getLibrary: vi.fn(async () => ({ ...library, works: [failed] })),
    })
    renderRoute('/library?lens=all', http)
    expect(await screen.findByRole('heading', { name: 'Could not finish' })).toBeVisible()
    expect(screen.queryByRole('heading', { name: 'Settled' })).toBeNull()
    expect(screen.getByRole('article', { name: 'Could not finish' })).toHaveTextContent(
      'Scan this library again to retry it.',
    )
  })

  it.each(['all', 'needs_attention'])(
    'shows server-ordered page-local boundaries in %s',
    async (lens) => {
      const works = [
        {
          ...providerRailWork,
          id: 'complete',
          reviewCaseId: 'case-1',
          title: 'Zulu complete',
          preparationOutcomes: [
            {
              provider: 'Catalogue',
              laneKind: 'isbn' as const,
              status: 'no_match' as const,
              reason: 'No match',
              companionIsbn: false,
              anchored: false,
              coverOnly: false,
              providerRequests: 1,
            },
          ],
        },
        {
          ...providerRailWork,
          id: 'limited',
          reviewCaseId: 'case-2',
          title: 'Alpha limited',
          preparationOutcomes: [
            {
              provider: 'Catalogue',
              laneKind: 'isbn' as const,
              status: 'unavailable' as const,
              reason: 'Unavailable',
              companionIsbn: false,
              anchored: false,
              coverOnly: false,
              providerRequests: 1,
            },
          ],
        },
        ...(lens === 'all'
          ? [
              {
                ...providerRailWork,
                id: 'clear',
                reviewCaseId: 'case-3',
                title: 'Clear work',
                attentionCount: 0,
              },
            ]
          : []),
      ]
      const http = Object.assign(createHttp(), {
        getLibrary: vi.fn(async () => ({ ...library, works })),
      })
      renderRoute(`/library?lens=${lens}`, http)
      const complete = await screen.findByRole('heading', { name: 'Every lookup finished' })
      const limited = screen.getByRole('heading', { name: 'Some lookups gave no usable answer' })
      expect(
        complete.compareDocumentPosition(limited) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy()
      expect(screen.getByRole('button', { name: /Zulu complete/ })).toHaveAccessibleDescription(
        'No match.',
      )
      expect(screen.getByRole('button', { name: /Alpha limited/ })).toHaveAccessibleDescription(
        'Unavailable.',
      )
      expect(screen.queryByText('Retry scheduled')).toBeNull()
      if (lens === 'all') expect(screen.getByRole('heading', { name: 'Settled' })).toBeVisible()
    },
  )

  it.each([
    ['candidates', 'Matches found', 'complete'],
    ['no_match', 'No match', 'complete'],
    ['disabled', 'Turned off', 'complete'],
    ['insufficient_input', 'Too little to search with', 'complete'],
    ['authentication', 'API key refused', 'limited'],
    ['authorization', 'Access denied', 'limited'],
    ['rate_limited', 'Limiting requests', 'limited'],
    ['unavailable', 'Unavailable', 'limited'],
    ['incomplete', 'Incomplete answer', 'limited'],
    ['malformed', 'Unreadable answer', 'limited'],
    ['oversized', 'Answer too large', 'limited'],
    ['candidate_limit_exceeded', 'Too many matches', 'limited'],
    ['query_limit_exceeded', 'Lookup limit reached', 'limited'],
  ])(
    'names %s visibly and accessibly on a page starting within a group',
    async (status, label, group) => {
      const http = Object.assign(createHttp(), {
        getLibrary: vi.fn(async () => ({
          ...library,
          page: 2,
          works: [
            {
              ...providerRailWork,
              preparationOutcomes: [
                {
                  provider: 'Catalogue',
                  laneKind: 'discovery' as const,
                  status,
                  reason: 'Bounded status',
                  companionIsbn: false,
                  anchored: false,
                  coverOnly: false,
                  providerRequests: 0,
                },
              ],
            },
          ],
        })),
      })
      renderRoute('/library?lens=all', http)
      const row = await screen.findByRole('button', { name: /A Book\./ })
      expect(row).toHaveAccessibleDescription(`${label}.`)
      expect(within(row).getByText(label)).toBeVisible()
      expect(
        screen.getByRole('heading', {
          name:
            group === 'complete' ? 'Every lookup finished' : 'Some lookups gave no usable answer',
        }),
      ).toBeVisible()
    },
  )

  // iTunes is asked for an audiobook's cover alone, so its lane neither limits
  // nor matches the work (#1779).
  const coverOnlyLane = (status: 'candidates' | 'unavailable') => ({
    provider: 'iTunes',
    laneKind: 'work' as const,
    status,
    reason:
      status === 'candidates'
        ? 'Searched for a cover only. Nothing else it returns is compared.'
        : 'Searched for a cover only. No cover came back, and it is not retried.',
    companionIsbn: false,
    anchored: false,
    coverOnly: true,
    providerRequests: 1,
  })
  const audibleMiss = {
    provider: 'Audible',
    laneKind: 'work' as const,
    status: 'no_match' as const,
    reason: 'Returned no matching metadata.',
    companionIsbn: false,
    anchored: false,
    coverOnly: false,
    providerRequests: 1,
  }

  it('keeps an audiobook whose only failure is iTunes out of the limited group', async () => {
    const works = [
      {
        ...providerRailWork,
        id: 'store-down',
        reviewCaseId: 'case-1',
        title: 'Alpha store down',
        preparationOutcomes: [audibleMiss, coverOnlyLane('unavailable')],
      },
      {
        ...providerRailWork,
        id: 'limited',
        reviewCaseId: 'case-2',
        title: 'Zulu limited',
        preparationOutcomes: [{ ...audibleMiss, status: 'unavailable' as const }],
      },
    ]
    const http = Object.assign(createHttp(), {
      getLibrary: vi.fn(async () => ({ ...library, works })),
    })
    renderRoute('/library?lens=needs_attention', http)
    const complete = await screen.findByRole('heading', { name: 'Every lookup finished' })
    // One limited heading, after the complete block: the store's outage never
    // splits the list.
    const [limited, ...more] = screen.getAllByRole('heading', {
      name: 'Some lookups gave no usable answer',
    })
    expect(more).toHaveLength(0)
    expect(
      complete.compareDocumentPosition(limited as Node) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
    const row = screen.getByRole('button', { name: /Alpha store down/ })
    expect(row).toHaveAccessibleDescription('No match.')
    expect(row).not.toHaveTextContent('Unavailable')
    expect(
      row.compareDocumentPosition(limited as Node) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
  })

  it('never says an audiobook only iTunes found has matches', async () => {
    const baseWork = { ...providerRailWork }
    delete baseWork.reviewCaseId
    const work = {
      ...baseWork,
      id: 'library_work_store_only',
      workId: 'library_work_store_only',
      title: 'Store only',
      attentionCount: 0,
      attention: 'not_matched' as const,
      detailUrl: '/api/v1/library/report?connection=primary&library=audio&item=store-only',
      detailKind: 'report' as const,
      preparation: null,
      preparationOutcomes: [audibleMiss, coverOnlyLane('candidates')],
      summary: {
        fields: [],
        reason: 'No review decision is recorded for this work.',
        state: 'not_matched_no_match' as const,
      },
    }
    const http = Object.assign(createHttp(), {
      getLibrary: vi.fn(async () => ({
        ...library,
        counts: { attention: 0, all: 1, clear: 0, notMatched: 1, failed: 0, flagged: 0, new: 0 },
        works: [work],
      })),
    })
    renderRoute('/library?lens=all', http)
    const row = await screen.findByRole('button', { name: /^Store only\./u })
    expect(row).toHaveTextContent('No source matched')
    expect(row).toHaveAccessibleDescription('No match.')
    expect(row).not.toHaveTextContent('Matches found')
    expect(row).not.toHaveTextContent('Cover found')
  })

  it('shows a recorded refusal for an actionless contextual field', async () => {
    const reason = 'No source offered a value that can be used here.'
    const http = createHttp()
    http.getCaseDetail = vi.fn(async () => ({
      ...detail,
      fields: [
        {
          ...providerRailField,
          needsAttention: false,
          classification: 'context_only' as const,
          proposedValues: [],
          automaticWithheldReason: reason,
        },
      ],
    }))
    renderRoute('/library?lens=all&preview=case-1&field=title', http)
    expect(await screen.findByText(reason)).toBeVisible()
    expect(screen.queryByRole('button', { name: /New title/ })).toBeNull()
    expect(screen.queryByRole('radio')).toBeNull()
  })

  it('shows the field-local reason while keeping direct choices available', async () => {
    const reason =
      'Automatic decision withheld: a contributing provider lookup did not supply usable evidence. You can review this field.'
    const http = createHttp()
    http.getCaseDetail = vi.fn(async () => ({
      ...detail,
      fields: [{ ...providerRailField, automaticWithheldReason: reason }],
    }))
    renderRoute('/library?lens=all&preview=case-1', http)
    expect(await screen.findByText(reason)).toBeVisible()
    expect(screen.getByRole('radio', { name: /New title/ })).toBeEnabled()
  })
})

it('keeps clear and empty lenses free of provider headers and bounds many lane hints', async () => {
  const http = createHttp()
  http.getLibrary = vi.fn(async () => ({
    ...library,
    works: [
      {
        ...providerRailWork,
        attentionCount: 0,
        preparationOutcomes: Array.from({ length: 40 }, (_, index) => ({
          provider: `Source ${String(index)}`,
          laneKind: 'isbn' as const,
          status: 'no_match' as const,
          reason: 'No match',
          companionIsbn: false,
          anchored: false,
          coverOnly: false,
          providerRequests: 1,
        })),
      },
    ],
  }))
  renderRoute('/library?lens=no_attention_needed', http)
  const row = await screen.findByRole('button', { name: /A Book\./ })
  expect(row).toHaveAccessibleDescription('40 sources: No match.')
  expect(screen.queryByRole('heading', { name: /Provider evidence/ })).toBeNull()
})

it.each(['Evidence', 'History'] as const)(
  'returns from %s to the exact search page and selected field',
  async (departure) => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(async (search) => ({
      ...library,
      lens: search.lens,
      page: 2,
      works:
        search.q === 'needle' && search.cursor === 'page-two' && search.lens === 'needs_attention'
          ? library.works
          : [],
    }))
    expect((await http.getLibrary({ lens: 'needs_attention' })).works).toEqual([])
    const { router } = renderRoute(
      '/library?lens=needs_attention&q=needle&cursor=page-two&preview=case-1&field=title',
      http,
    )
    await screen.findByRole('heading', { name: 'Which title should this work use?' })
    // On Library, History is under More (#1477, L1).
    if (departure === 'History')
      await user.click(screen.getByRole('button', { name: 'More for this work' }))
    await user.click(screen.getByRole('link', { name: departure }))
    await screen.findByRole('heading', { name: departure })
    await user.click(
      screen.getByRole('link', {
        name: departure === 'Evidence' ? 'History' : 'Evidence',
      }),
    )
    await user.click(screen.getByRole('link', { name: 'Back to work' }))
    expect(
      await screen.findByRole('heading', { name: 'Which title should this work use?' }),
    ).toBeVisible()
    expect(router.state.location.search).toMatchObject({
      lens: 'needs_attention',
      q: 'needle',
      cursor: 'page-two',
      preview: 'case-1',
      field: 'title',
    })
    expect(screen.getByRole('button', { name: /A Book.*1 field needs you/ })).toHaveAttribute(
      'aria-current',
      'true',
    )
  },
)

it.each([
  [
    new ApiError(500, 'invalid_error_response'),
    'No answer came back. Check whether new advice was requested before retrying.',
  ],
  [
    new UncertainMutationError({
      operation: 'POST /api/v1/review-cases/{review_case_id}/description-advice/retry',
      responseStatus: 200,
      reason: 'const',
      at: '/queued',
    }),
    'No answer came back. Check whether new advice was requested before retrying.',
  ],
  [new ApiError(409, 'stale'), 'New advice could not be requested. Reload the page, then retry.'],
])('reports a description advice retry failing with %s', async (failure, copy) => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const http = createHttp()
  http.getCaseDetail = vi.fn(async () => ({ ...authored, id: 'case-1' }))
  let fail!: (error: unknown) => void
  http.retryDescriptionAdvice = vi.fn<ReviewHttp['retryDescriptionAdvice']>(
    () =>
      new Promise((_resolve, reject) => {
        fail = reject
      }),
  )
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Retry description advice' }))
  // Pending keeps the pressed button focused; it looks disabled and ignores a second press.
  const pending = await screen.findByRole('button', { name: 'Requesting retry…' })
  expect(pending).not.toBeDisabled()
  expect(pending).toHaveAttribute('aria-disabled', 'true')
  expect(pending).toHaveFocus()
  await user.click(pending)
  expect(http.retryDescriptionAdvice).toHaveBeenCalledOnce()

  await act(async () => fail(failure))
  expect(await screen.findByText(copy)).toBeVisible()
  await waitFor(() => expect(vi.mocked(http.getCaseDetail).mock.calls.length).toBeGreaterThan(1))
  const settled = screen.getByRole('button', { name: 'Retry description advice' })
  expect(settled).not.toHaveAttribute('aria-disabled')
  expect(settled).toHaveFocus()
  expect(http.retryDescriptionAdvice).toHaveBeenCalledOnce()
})

// While the monthly limit would refuse it, Retry is not offered (ADR-0120).
it.each([
  ['reached', { at: 1_798_400_000, too_large: null, resumes_at: 1_798_761_600, left_out: 3 }, []],
  ['not reached, with a model that lists no price', null, ['description_rewrite']],
] as const)('offers no description retry while the limit is %s', async (_state, reached, tasks) => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const http = createHttp()
  http.getCaseDetail = vi.fn(async () => ({ ...authored, id: 'case-1' }))
  http.getReviewerSpending = vi.fn(async () => ({
    ...noLimitSpending,
    revision: 1,
    limit: 30,
    left: 70_000_000,
    reached,
    unpriced_tasks: [...tasks],
  }))
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  await waitFor(() =>
    expect(document.querySelector('.description-advice-preparation')).not.toBeNull(),
  )
  await waitFor(() => expect(http.getReviewerSpending).toHaveBeenCalled())
  await waitFor(() =>
    expect(screen.queryByRole('button', { name: 'Retry description advice' })).toBeNull(),
  )
})

// Automatic can apply the adviser's text, but only once the owner turns that on.
describe('pointing out automatic description advice', () => {
  const hint = /Automatic can apply them for you too/u
  const show = async (
    advice: Partial<
      NonNullable<ReturnType<typeof readCaseDetail>['fields'][number]['descriptionAdvice']>
    > = {},
    automatic = false,
    authority: 'file' | 'store' = 'store',
    posture: 'automatic' | 'ask' = 'automatic',
  ) => {
    const authored = readCaseDetail(descriptionAdviceFixture)
    const settings = settingsView(authority)
    const http = createHttp()
    http.getCaseDetail = vi.fn(async () => ({
      ...authored,
      id: 'case-1',
      fields: authored.fields.map((field) =>
        field.descriptionAdvice
          ? { ...field, descriptionAdvice: { ...field.descriptionAdvice, ...advice } }
          : field,
      ),
    }))
    http.getSettings = vi.fn(async () => ({
      ...settings,
      document: {
        ...settings.document,
        description_advice: {
          ...settings.document.description_advice,
          automatic_application: automatic,
        },
      },
    }))
    const policy = await http.getPolicyState()
    http.getPolicyState = vi.fn(async () => ({
      ...policy,
      profile: {
        ...policy.profile,
        destinations: { ...policy.profile.destinations, description_fill: posture },
      },
    }))
    renderRoute('/library?lens=all&preview=case-1&field=description', http)
    return http
  }

  it('links ready advice to its Policy setting until Hide is pressed', async () => {
    try {
      const user = userEvent.setup()
      await show()
      const line = await screen.findByText(hint)
      expect(within(line).getByRole('link', { name: 'Description advice' })).toHaveAttribute(
        'href',
        '/policy?section=curation#description-advice',
      )
      await user.click(screen.getByRole('button', { name: 'Hide' }))
      expect(screen.queryByText(hint)).toBeNull()
      await waitFor(() =>
        expect(document.querySelector('.description-advice-preparation')).toHaveFocus(),
      )
      cleanup()
      await show()
      await screen.findByRole('button', { name: 'Retry description advice' })
      expect(screen.queryByText(hint)).toBeNull()
    } finally {
      document.cookie = 'ml_description_advice_hint=; Path=/; Max-Age=0'
    }
  })

  it.each([
    ['Automatic applies it already', {}, true, 'store', 'automatic'],
    ['a settings file is in force', {}, false, 'file', 'automatic'],
    ['Policy asks about descriptions', {}, false, 'store', 'ask'],
  ] as const)('says nothing while %s', async (_state, advice, automatic, authority, posture) => {
    const http = await show(advice, automatic, authority, posture)
    await screen.findByRole('button', { name: 'Retry description advice' })
    await waitFor(() => {
      expect(http.getSettings).toHaveBeenCalled()
      expect(http.getPolicyState).toHaveBeenCalled()
    })
    await act(async () => undefined)
    expect(screen.queryByText(hint)).toBeNull()
  })

  it.each([
    ['is out of date', { current: false }],
    ['has no text', { candidate: null }],
  ])('says nothing for advice that %s', async (_state, advice) => {
    await show(advice)
    await screen.findByRole('button', { name: 'Retry description advice' })
    await act(async () => undefined)
    expect(screen.queryByText(hint)).toBeNull()
  })
})

it('keeps a requested description advice retry focused and ignores another press', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const http = createHttp()
  http.getCaseDetail = vi.fn(async () => ({ ...authored, id: 'case-1' }))
  http.retryDescriptionAdvice = vi.fn(async () => undefined)
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  const user = userEvent.setup()
  const retry = await screen.findByRole('button', { name: 'Retry description advice' })
  await user.click(retry)
  expect(await screen.findByText('New advice requested.')).toBeVisible()
  expect(retry).not.toBeDisabled()
  expect(retry).toHaveAttribute('aria-disabled', 'true')
  expect(retry).toHaveFocus()
  await user.click(retry)
  expect(http.retryDescriptionAdvice).toHaveBeenCalledOnce()
})

it('says nothing about another work’s requested description advice (#2527)', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const http = createHttp()
  http.getCaseDetail = vi.fn(async (id: string) => ({ ...authored, id }))
  http.retryDescriptionAdvice = vi.fn(async () => undefined)
  const { queryClient, router } = renderRoute(
    '/library?lens=all&preview=case-1&field=description',
    http,
  )
  // Read already, so the canvas stays on screen when the work changes.
  await queryClient.query(detailQuery(http, 'case-2'))
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Retry description advice' }))
  expect(await screen.findByText('New advice requested.')).toBeVisible()
  await act(() =>
    router.navigate({
      to: '/library',
      search: { lens: 'all', preview: 'case-2', field: 'description' },
    }),
  )
  await waitFor(() => expect(screen.queryByText('New advice requested.')).toBeNull())
  const retry = await screen.findByRole('button', { name: 'Retry description advice' })
  expect(retry).not.toHaveAttribute('aria-disabled')
  await user.click(retry)
  expect(http.retryDescriptionAdvice).toHaveBeenLastCalledWith('case-2')
})

it('still shows a running description advice request on returning to its work (#2680)', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const http = createHttp()
  http.getCaseDetail = vi.fn(async (id: string) => ({ ...authored, id }))
  let answer!: () => void
  http.retryDescriptionAdvice = vi.fn<ReviewHttp['retryDescriptionAdvice']>(
    () =>
      new Promise((resolve) => {
        answer = resolve
      }),
  )
  const { queryClient, router } = renderRoute(
    '/library?lens=all&preview=case-1&field=description',
    http,
  )
  await queryClient.query(detailQuery(http, 'case-2'))
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Retry description advice' }))
  expect(await screen.findByRole('button', { name: 'Requesting retry…' })).toBeVisible()
  const open = (id: string) =>
    act(() =>
      router.navigate({
        to: '/library',
        search: { lens: 'all', preview: id, field: 'description' },
      }),
    )
  await open('case-2')
  const other = await screen.findByRole('button', { name: 'Retry description advice' })
  expect(other).not.toHaveAttribute('aria-disabled')
  await open('case-1')
  const back = await screen.findByRole('button', { name: 'Requesting retry…' })
  expect(back).toHaveAttribute('aria-disabled', 'true')
  await user.click(back)
  expect(http.retryDescriptionAdvice).toHaveBeenCalledOnce()
  await act(async () => answer())
  await waitFor(() =>
    expect(screen.getByRole('button', { name: 'Retry description advice' })).toBeVisible(),
  )
})

it('keeps description advice retry natively disabled while a decision records', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const http = createHttp()
  http.getCaseDetail = vi.fn(async () => ({ ...authored, id: 'case-1' }))
  http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(() => new Promise(() => undefined))
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  const user = userEvent.setup()
  await user.click(
    await screen.findByRole('radio', {
      name: 'Choose advised value: Authored synthetic description.',
    }),
  )
  await waitFor(() => expect(http.recordDecision).toHaveBeenCalled())
  const retry = screen.getByRole('button', { name: 'Retry description advice' })
  // The press did not cause this, so the button stays natively disabled.
  expect(retry).toBeDisabled()
  expect(retry).not.toHaveAttribute('aria-disabled')
  await user.click(retry)
  expect(http.retryDescriptionAdvice).not.toHaveBeenCalled()
})

it('offers advised text in the ordinary Description chooser with its immutable authored binding', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field) throw new Error('description fixture requires its field')
  const advice = field.descriptionAdvice
  if (!advice?.candidate) throw new Error('description fixture requires its candidate')
  const candidate = advice.candidate
  const proposed = field.proposedValues[0]
  if (!proposed) throw new Error('description fixture requires proposed text')
  // Retain the earlier ordinary choice when the authored selection supersedes it.
  field.humanDecision = {
    actor: 'owner',
    application: 'apply',
    application_reason: null,
    decision_id: 'prior-description',
    destination: 'description' as const,
    occurred_at: 1,
    outcome: 'accept',
    proposal_id: field.proposalId,
    review_case_id: 'case-1',
    selected_value: proposed,
    target_fingerprint: field.targetFingerprint,
  }
  const http = createHttp()
  http.getCaseDetail = vi.fn(async () => ({ ...authored, id: 'case-1', fields: [field] }))
  http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async () => ({
    schema_version: 'description-selection-ack-v1',
    decision_id: `human_decision_${'a'.repeat(64)}`,
    advised: true,
    invalidation_sequences: [],
    confirmation: {
      status: 'confirmed',
      case: {
        ...authored,
        id: 'case-1',
        fields: [
          {
            ...field,
            needsAttention: false,
            descriptionAdvice: {
              ...advice,
              selected_advice: {
                candidate,
                binding: advice.binding,
                current: true,
                formatted: null,
                visible_text: advice.visible_text,
              },
              selection: {
                decision_id: `human_decision_${'a'.repeat(64)}`,
                candidate_id: candidate.candidate_id,
                binding: advice.binding,
                origin: 'human',
                resolved_policy_id: `resolved_policy_${'b'.repeat(64)}`,
                qualification_manifest_sha256: 'c'.repeat(64),
                idempotency_digest: 'd'.repeat(64),
                occurred_at: 10,
                destination: 'description' as const,
                outcome: 'accept',
                application: 'guarded',
              },
            },
          },
        ],
      },
    },
  }))
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  const option = await screen.findByRole('radio', {
    name: 'Choose advised value: Authored synthetic description.',
  })
  expect(option).toHaveTextContent('Description adviser')
  expect(option).toHaveTextContent('openrouter · openai/gpt-5.6-sol')
  const chooser = option.closest('section.direct-choice')
  if (!(chooser instanceof HTMLElement)) throw new Error('description choice area is missing')
  expect(
    within(chooser).getByRole('radio', {
      name: 'Choose current value: Existing description.',
    }),
  ).toBeVisible()
  expect(
    within(chooser).getByRole('radio', {
      name: 'Choose proposed value: A qualified description.',
    }),
  ).toBeVisible()
  expect(screen.queryByRole('article', { name: 'Advised description' })).toBeNull()
  expect(
    screen.getByRole('radio', { name: 'Choose proposed value: A qualified description.' }),
  ).toHaveAttribute('aria-checked', 'true')
  await userEvent.setup().click(option)
  await waitFor(() => expect(http.recordDecision).toHaveBeenCalled())
  const call = vi.mocked(http.recordDecision).mock.calls[0]
  if (!call) throw new Error('description choice was not recorded')
  const command = call[1]
  expect(command.authoredDescription).toEqual({
    candidateId: advice.candidate.candidate_id,
    binding: advice.binding,
  })
  expect(command.idempotencyKey).toBeTruthy()
  await screen.findByRole('heading', { name: 'Review complete' })
  const completed = screen.getByRole('button', {
    name: 'Description · Adviser’s description chosenAuthored synthetic description.',
  })
  expect(completed).not.toHaveTextContent('A qualified description.')
  await userEvent.setup().click(
    within(screen.getByRole('navigation', { name: 'Review fields' })).getByRole('button', {
      name: /^Description/,
    }),
  )
  expect(await screen.findByText('Choice recorded.')).toBeVisible()
  expect(
    screen.getByRole('radio', { name: 'Choose advised value: Authored synthetic description.' }),
  ).toHaveAttribute('aria-checked', 'true')
  expect(
    screen.getByRole('radio', { name: 'Choose proposed value: A qualified description.' }),
  ).toHaveAttribute('aria-checked', 'false')
  expect(screen.queryByText('Recorded. Opening the next field…')).toBeNull()
})

// The completion card counts an adviser's description the owner chose, which
// is recorded as its selection and may have no decision beside it (#2227).
it.each([
  ['alone', '1 field recorded.'],
  ['beside a kept title', '2 fields recorded.'],
] as const)('counts a chosen adviser description %s on Review complete', async (shape, count) => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const field = authored.fields.find((item) => item.destination === 'description')
  const title = authored.fields.find((item) => item.destination === 'title')
  if (!field || !title) throw new Error('description fixture requires its fields')
  const advice = field.descriptionAdvice
  if (!advice?.candidate) throw new Error('description fixture requires its candidate')
  const candidate = advice.candidate
  field.humanDecision = null
  const others =
    shape === 'alone'
      ? []
      : [
          {
            ...title,
            needsAttention: false,
            humanDecision: {
              actor: 'owner' as const,
              application: 'apply' as const,
              application_reason: null,
              decision_id: 'kept-title',
              destination: 'title' as const,
              occurred_at: 1,
              outcome: 'keep_current' as const,
              proposal_id: title.proposalId,
              review_case_id: 'case-1',
              target_fingerprint: title.targetFingerprint,
              selected_value: null,
            },
          },
        ]
  const http = createHttp()
  http.getCaseDetail = vi.fn(async () => ({
    ...authored,
    id: 'case-1',
    fields: [...others, field],
  }))
  http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async () => ({
    schema_version: 'description-selection-ack-v1',
    decision_id: `human_decision_${'a'.repeat(64)}`,
    advised: true,
    invalidation_sequences: [],
    confirmation: {
      status: 'confirmed',
      case: {
        ...authored,
        id: 'case-1',
        fields: [
          ...others,
          {
            ...field,
            needsAttention: false,
            descriptionAdvice: {
              ...advice,
              selected_advice: {
                candidate,
                binding: advice.binding,
                current: true,
                formatted: null,
                visible_text: advice.visible_text,
              },
              selection: {
                decision_id: `human_decision_${'a'.repeat(64)}`,
                candidate_id: candidate.candidate_id,
                binding: advice.binding,
                origin: 'human',
                resolved_policy_id: `resolved_policy_${'b'.repeat(64)}`,
                qualification_manifest_sha256: 'c'.repeat(64),
                idempotency_digest: 'd'.repeat(64),
                occurred_at: 10,
                destination: 'description' as const,
                outcome: 'accept',
                application: 'guarded',
              },
            },
          },
        ],
      },
    },
  }))
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  await userEvent.setup().click(
    await screen.findByRole('radio', {
      name: 'Choose advised value: Authored synthetic description.',
    }),
  )
  const card = (await screen.findByRole('heading', { name: 'Review complete' })).closest('article')
  if (!(card instanceof HTMLElement)) throw new Error('the completion card is missing')
  expect(within(card).getByText(count)).toBeVisible()
  expect(
    within(card).getByRole('button', {
      name: 'Description · Adviser’s description chosenAuthored synthetic description.',
    }),
  ).toBeVisible()
  expect(within(card).getAllByRole('listitem')).toHaveLength(shape === 'alone' ? 1 : 2)
})

// Adviser text with formatting, read into elements from a closed set (ADR-0106).
const formattedAdvice = '<p>An <b>authored</b> line.</p><ul><li>One</li><li><i>Two</i></li></ul>'
const formattedVisible = 'An authored line. • One • Two'
const formattedAuthored = () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field) throw new Error('description fixture requires its field')
  const advice = field.descriptionAdvice
  if (!advice?.candidate) throw new Error('description fixture requires its candidate')
  const candidate = {
    ...advice.candidate,
    output: { ...advice.candidate.output, description: formattedAdvice },
  }
  // The server reads the advice as it writes it: its copy and visible text.
  field.descriptionAdvice = {
    ...advice,
    candidate,
    formatted: formattedAdvice,
    visible_text: formattedVisible,
  }
  return { authored, field, advice: field.descriptionAdvice, candidate }
}

it('shows a formatted advised description on its card and names the card as a description', async () => {
  const { authored, field } = formattedAuthored()
  renderRoute('/library?lens=all&preview=case-1&field=description', {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
      ...authored,
      id: 'case-1',
      fields: [field],
    })),
  })
  const option = await screen.findByRole('radio', { name: 'Choose advised description' })
  const card = option.closest('article')
  const content = card?.querySelector('.description-choice-content .description-formatted')
  if (!content) throw new Error('the advised card shows no formatted description')
  expect(content.innerHTML).toBe(
    '<p>An <strong>authored</strong> line.</p><ul><li>One</li><li><em>Two</em></li></ul>',
  )
  for (const element of content.querySelectorAll('*')) expect(element.attributes).toHaveLength(0)
  expect(card).not.toHaveTextContent('<b>')
  // The short cards keep their values as names.
  expect(
    screen.getByRole('radio', { name: 'Choose current value: Existing description.' }),
  ).toBeVisible()
})

it('shows each description’s formatted copy on its card and names it by its text', async () => {
  // The server's own copy from a closed set of tags, written as shown (#1995).
  const authored = readCaseDetail(descriptionAdviceFixture)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field) throw new Error('description fixture requires its field')
  const proposed = field.proposedValues[0]
  if (proposed?.kind !== 'text' || typeof proposed.value !== 'string') {
    throw new Error('description fixture requires text')
  }
  const text = proposed.value
  field.currentFormatted = `<p><b>${field.currentValue}</b></p>`
  field.proposedFormatted = [`<p>${text}</p><ul><li><i>listed</i></li></ul>`]
  renderRoute('/library?lens=all&preview=case-1&field=description', {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
      ...authored,
      id: 'case-1',
      fields: [field],
    })),
  })
  const proposedOption = await screen.findByRole('radio', { name: 'Choose proposed description' })
  const proposedContent = proposedOption
    .closest('article')
    ?.querySelector('.description-choice-content .description-formatted')
  expect(proposedContent?.innerHTML).toBe(`<p>${text}</p><ul><li><em>listed</em></li></ul>`)
  const currentOption = screen.getByRole('radio', { name: 'Choose current description' })
  const currentContent = currentOption
    .closest('article')
    ?.querySelector('.description-choice-content .description-formatted')
  expect(currentContent?.innerHTML).toBe(`<p><strong>${field.currentValue}</strong></p>`)
  for (const element of [
    ...(proposedContent?.querySelectorAll('*') ?? []),
    ...(currentContent?.querySelectorAll('*') ?? []),
  ])
    expect(element.attributes).toHaveLength(0)
})

it('shows advice with no formatted copy as the visible text that is written', async () => {
  // A link is dropped when written, so the card shows the text, never the link (#1995).
  const { authored, field, advice, candidate } = formattedAuthored()
  const tail = ' More words.'.repeat(30)
  field.descriptionAdvice = {
    ...advice,
    candidate: {
      ...candidate,
      output: {
        ...candidate.output,
        description: `See <a href="https://example.org/">this</a>.${tail}`,
      },
    },
    formatted: null,
    visible_text: `See this.${tail}`,
  }
  renderRoute('/library?lens=all&preview=case-1&field=description', {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
      ...authored,
      id: 'case-1',
      fields: [field],
    })),
  })
  const option = await screen.findByRole('radio', { name: 'Choose advised description' })
  const content = option.closest('article')?.querySelector('.description-choice-content')
  expect(content?.querySelector('a')).toBeNull()
  expect(content).toHaveTextContent('See this. More words.')
  expect(content).not.toHaveTextContent('<a')
})

it('says advice it cannot read safely cannot be chosen', async () => {
  // Text the description reader refuses is never written (#1995).
  const { authored, field, advice } = formattedAuthored()
  field.descriptionAdvice = { ...advice, readable: false, formatted: null, visible_text: null }
  renderRoute('/library?lens=all&preview=case-1&field=description', {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
      ...authored,
      id: 'case-1',
      fields: [field],
    })),
  })
  const option = await screen.findByRole('radio', { name: 'Choose advised description' })
  expect(option).toBeDisabled()
  expect(
    within(option).getByText('This advice’s formatting cannot be read. Retry description advice.'),
  ).toBeVisible()
})

it('names a formatted description in Review complete by its visible text', async () => {
  const { authored, field, advice, candidate } = formattedAuthored()
  const proposed = field.proposedValues[0]
  if (!proposed) throw new Error('description fixture requires proposed text')
  // The authored selection supersedes an earlier ordinary choice, as the server records it.
  field.humanDecision = {
    actor: 'owner',
    application: 'apply',
    application_reason: null,
    decision_id: 'prior-description',
    destination: 'description' as const,
    occurred_at: 1,
    outcome: 'accept',
    proposal_id: field.proposalId,
    review_case_id: 'case-1',
    selected_value: proposed,
    target_fingerprint: field.targetFingerprint,
  }
  const http = createHttp()
  http.getCaseDetail = vi.fn(async () => ({ ...authored, id: 'case-1', fields: [field] }))
  http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async () => ({
    schema_version: 'description-selection-ack-v1',
    decision_id: `human_decision_${'a'.repeat(64)}`,
    advised: true,
    invalidation_sequences: [],
    confirmation: {
      status: 'confirmed',
      case: {
        ...authored,
        id: 'case-1',
        fields: [
          {
            ...field,
            needsAttention: false,
            descriptionAdvice: {
              ...advice,
              selected_advice: {
                candidate,
                binding: advice.binding,
                current: true,
                formatted: null,
                visible_text: formattedVisible,
              },
              selection: {
                decision_id: `human_decision_${'a'.repeat(64)}`,
                candidate_id: candidate.candidate_id,
                binding: advice.binding,
                origin: 'human',
                resolved_policy_id: `resolved_policy_${'b'.repeat(64)}`,
                qualification_manifest_sha256: 'c'.repeat(64),
                idempotency_digest: 'd'.repeat(64),
                occurred_at: 10,
                destination: 'description' as const,
                outcome: 'accept',
                application: 'guarded',
              },
            },
          },
        ],
      },
    },
  }))
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  await userEvent
    .setup()
    .click(await screen.findByRole('radio', { name: 'Choose advised description' }))
  await screen.findByRole('heading', { name: 'Review complete' })
  const completed = screen.getByRole('button', {
    name: (name) =>
      name.replace(/\s+/gu, ' ') ===
      'Description · Adviser’s description chosenAn authored line. • One • Two',
  })
  expect(completed.querySelector('strong')?.textContent).toBe('An authored line. • One • Two')
  expect(completed).not.toHaveTextContent('<')
})

it('renders hostile multiline advice as text and refuses stale selection while ordinary choices remain', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field) throw new Error('description fixture requires its field')
  const advice = field.descriptionAdvice
  if (!advice?.candidate) throw new Error('description fixture requires its candidate')
  field.descriptionAdvice = {
    ...advice,
    current: false,
    candidate: {
      ...advice.candidate,
      output: { description: '<img src=x onerror=alert(1)>\nSecond line', disposition: 'ready' },
    },
    // The reader refuses this text, so the server sends no reading of it.
    formatted: null,
    visible_text: null,
    readable: false,
  }
  renderRoute('/library?lens=all&preview=case-1&field=description', {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
      ...authored,
      id: 'case-1',
      fields: [field],
    })),
  })
  const option = await screen.findByRole('radio', {
    name: /Choose advised value: <img src=x onerror=alert\(1\)>/,
  })
  expect(option.querySelector('img')).toBeNull()
  expect(option).toBeDisabled()
  expect(option).toHaveTextContent('This advice is out of date.')
  expect(
    screen.getByRole('radio', { name: 'Choose current value: Existing description.' }),
  ).toBeEnabled()
  expect(
    screen.getByRole('radio', { name: 'Choose proposed value: A qualified description.' }),
  ).toBeEnabled()
})

it('retries an advised selection through the ordinary controller with the same authored binding and idempotency key', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field) throw new Error('description fixture requires its field')
  const advice = field.descriptionAdvice
  if (!advice?.candidate) throw new Error('description fixture requires its candidate')
  const http = createHttp()
  http.getCaseDetail = vi.fn(async () => ({ ...authored, id: 'case-1', fields: [field] }))
  let release: (() => void) | undefined
  const pending = new Promise<void>((resolve) => {
    release = resolve
  })
  http.recordDecision = vi.fn(async () => {
    await pending
    throw new ApiError(503, 'persistence')
  })
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  const user = userEvent.setup()
  const option = await screen.findByRole('radio', {
    name: 'Choose advised value: Authored synthetic description.',
  })
  option.focus()
  await user.keyboard('{Enter}')
  await waitFor(() => expect(http.recordDecision).toHaveBeenCalledTimes(1))
  expect(screen.queryByLabelText('Writing to your library')).toBeNull()
  if (!release) throw new Error('pending decision fixture requires release')
  release()
  const retry = await screen.findByRole('button', { name: 'Try the same choice again' })
  expect(screen.queryByLabelText('Writing to your library')).toBeNull()
  await user.click(retry)
  await waitFor(() => expect(http.recordDecision).toHaveBeenCalledTimes(2))
  const calls = vi.mocked(http.recordDecision).mock.calls
  const [first, retried] = calls
  if (!first || !retried) throw new Error('description retry was not recorded')
  expect(retried[1]).toEqual(first[1])
  expect(first[1].authoredDescription?.binding).toEqual(advice.binding)
})

it('places the decision failure directly under its retry, both under the choices (#1584)', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field) throw new Error('description fixture requires its field')
  const proposed = field.proposedValues[0]
  if (!proposed) throw new Error('description fixture requires proposed text')
  // An earlier recorded change gives the field an external update status.
  field.humanDecision = {
    actor: 'owner',
    application: 'apply',
    application_reason: null,
    decision_id: 'prior-description',
    destination: 'description' as const,
    occurred_at: 1,
    outcome: 'accept',
    proposal_id: field.proposalId,
    review_case_id: 'case-1',
    selected_value: proposed,
    target_fingerprint: field.targetFingerprint,
  }
  const http = createHttp()
  http.getCaseDetail = vi.fn(async () => ({ ...authored, id: 'case-1', fields: [field] }))
  http.recordDecision = vi.fn(async () => {
    throw new ApiError(503, 'persistence')
  })
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  await userEvent.setup().click(
    await screen.findByRole('radio', {
      name: 'Choose advised value: Authored synthetic description.',
    }),
  )
  const retry = await screen.findByRole('button', { name: 'Try the same choice again' })
  const message = await screen.findByRole('alert')
  expect(message).toHaveTextContent('Your choice could not be confirmed.')
  const status = screen.getByLabelText('Writing to your library')
  expect(retry.nextElementSibling).toBe(message)
  // Both sit right under the choices, where the owner pressed.
  expect(retry.previousElementSibling).toHaveClass('direct-choice')
  expect(message.compareDocumentPosition(status) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
})

it('names Reload this work on the button its sentence names when the work could not be reloaded', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field) throw new Error('description fixture requires its field')
  const http = createHttp()
  let decided = false
  http.getCaseDetail = vi.fn(async () => {
    if (decided) throw new ApiError(503, 'persistence')
    return { ...authored, id: 'case-1', fields: [field] }
  })
  http.recordDecision = vi.fn(async () => {
    decided = true
    throw new ApiError(503, 'persistence')
  })
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  await userEvent.setup().click(
    await screen.findByRole('radio', {
      name: 'Choose advised value: Authored synthetic description.',
    }),
  )
  const message = await screen.findByText(/could not be reloaded after your choice/u)
  const alert = message.closest('[role="alert"]') ?? message
  expect(alert).toHaveTextContent('Choose Reload this work before choosing again.')
  expect(
    within(alert as HTMLElement).getByRole('button', { name: 'Reload this work' }),
  ).toBeVisible()
  expect(within(alert as HTMLElement).queryByRole('button', { name: 'Try again' })).toBeNull()
})

it('returns focus to the work after the page’s Reload this work reads it', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field) throw new Error('description fixture requires its field')
  const http = createHttp()
  let failing = false
  http.getCaseDetail = vi.fn(async () => {
    if (failing) throw new ApiError(503, 'persistence')
    return { ...authored, id: 'case-1', fields: [field] }
  })
  http.recordDecision = vi.fn(async () => {
    failing = true
    throw new ApiError(503, 'persistence')
  })
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  const user = userEvent.setup()
  await user.click(
    await screen.findByRole('radio', {
      name: 'Choose advised value: Authored synthetic description.',
    }),
  )
  const reload = await screen.findByRole('button', { name: 'Reload this work' })
  failing = false
  const scrolled = vi.mocked(Element.prototype.scrollIntoView)
  scrolled.mockClear()
  await user.click(reload)
  await waitFor(() =>
    expect(screen.queryByText(/could not be reloaded after your choice/u)).toBeNull(),
  )
  // The read that worked hands focus to the work, never to a stale line,
  // and no render says the work could not be reloaded after it was.
  await waitFor(() => expect(document.activeElement).toHaveAttribute('data-route-focus'))
  expect(
    scrolled.mock.contexts.filter((element) =>
      (element as Element).classList.contains('decision-failure'),
    ),
  ).toEqual([])
})

it('brings the lock’s line into view when the owner is returned to the field they left', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const http = createHttp()
  let decided = false
  http.getCaseDetail = vi.fn(async () => {
    if (decided) throw new Error('current case refresh unavailable')
    return { ...authored, id: 'case-1' }
  })
  let answer: () => void = () => undefined
  http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(
    () =>
      new Promise((resolve) => {
        answer = () => {
          decided = true
          resolve({
            schema_version: 'description-selection-ack-v1',
            decision_id: `human_decision_${'a'.repeat(64)}`,
            advised: true,
            invalidation_sequences: [],
            confirmation: { status: 'unavailable' },
          })
        }
      }),
  )
  const scrolled = vi.mocked(Element.prototype.scrollIntoView)
  const { router } = renderRoute('/library?lens=all&preview=case-1&field=description', http)
  await userEvent.setup().click(
    await screen.findByRole('radio', {
      name: 'Choose advised value: Authored synthetic description.',
    }),
  )
  await waitFor(() => expect(http.recordDecision).toHaveBeenCalled())
  // The owner moves on while the choice records.
  await router.navigate({
    to: '/library',
    search: (search: Record<string, unknown>) => ({ ...search, field: 'title' }),
  } as never)
  await screen.findByRole('heading', { name: 'Title' })
  scrolled.mockClear()
  answer()
  const line = await screen.findByText(/could not be reloaded/u)
  await waitFor(() => expect(scrolled.mock.contexts).toContain(line))
})

it('keeps focus on the failure line when a retry gets no answer and takes its button away', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field) throw new Error('description fixture requires its field')
  const http = createHttp()
  http.getCaseDetail = vi.fn(async () => ({ ...authored, id: 'case-1', fields: [field] }))
  let sent = 0
  http.recordDecision = vi.fn(async () => {
    sent += 1
    if (sent === 1) throw new ApiError(503, 'persistence')
    throw new UncertainMutationError({
      operation: 'POST /api/v1/review-cases/{review_case_id}/decisions',
      responseStatus: 200,
      at: '/presentation/now',
      reason: 'required',
    })
  })
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  const user = userEvent.setup()
  await user.click(
    await screen.findByRole('radio', {
      name: 'Choose advised value: Authored synthetic description.',
    }),
  )
  await user.click(await screen.findByRole('button', { name: 'Try the same choice again' }))
  const message = await screen.findByText(
    'No answer came back. Check whether your choice was recorded before choosing again.',
  )
  expect(screen.queryByRole('button', { name: 'Try the same choice again' })).toBeNull()
  await waitFor(() => expect(message).toHaveFocus())
  expect(document.activeElement).not.toBe(document.body)
})

it.each([
  [
    'link_changed',
    'Not recorded. The book link changed. Choose again when preparation has used the link.',
  ],
  ['decision_written', 'This choice has been written to your library, so it cannot be withdrawn.'],
] as const)(
  'says a %s refusal right under the choices, never at the field’s foot',
  async (code, said) => {
    const authored = readCaseDetail(descriptionAdviceFixture)
    const field = authored.fields.find((item) => item.destination === 'description')
    if (!field) throw new Error('description fixture requires its field')
    const http = createHttp()
    http.getCaseDetail = vi.fn(async () => ({ ...authored, id: 'case-1', fields: [field] }))
    http.recordDecision = vi.fn(async () => {
      throw new ApiError(409, code)
    })
    const scrolled = vi.mocked(Element.prototype.scrollIntoView)
    scrolled.mockClear()
    renderRoute('/library?lens=all&preview=case-1&field=description', http)
    await userEvent.setup().click(
      await screen.findByRole('radio', {
        name: 'Choose advised value: Authored synthetic description.',
      }),
    )
    const message = await screen.findByRole('alert')
    expect(message).toHaveTextContent(said)
    expect(message).toHaveClass('decision-failure')
    expect(message.previousElementSibling).toHaveClass('direct-choice')
    // Brought just into view, so the owner sees why nothing was chosen.
    expect(scrolled.mock.contexts).toContain(message)
    expect(scrolled).toHaveBeenCalledWith({ block: 'nearest' })
    // Nothing else says it again at the field's foot.
    expect(screen.getAllByText(said)).toHaveLength(1)
  },
)

it('places the reload-required alert directly above Reload this work, both under the choices (#1584)', async () => {
  const authored = readCaseDetail(descriptionAdviceFixture)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field) throw new Error('description fixture requires its field')
  const proposed = field.proposedValues[0]
  if (!proposed) throw new Error('description fixture requires proposed text')
  // An earlier recorded change gives the field an external update status.
  field.humanDecision = {
    actor: 'owner',
    application: 'apply',
    application_reason: null,
    decision_id: 'prior-description',
    destination: 'description' as const,
    occurred_at: 1,
    outcome: 'accept',
    proposal_id: field.proposalId,
    review_case_id: 'case-1',
    selected_value: proposed,
    target_fingerprint: field.targetFingerprint,
  }
  const http = createHttp()
  let decided = false
  // The refresh after the decision fails, so the case must be reloaded.
  http.getCaseDetail = vi.fn(async () => {
    if (decided) throw new Error('current case refresh unavailable')
    return { ...authored, id: 'case-1', fields: [field] }
  })
  // The decision records, but neither its response nor the refresh carries the case.
  http.recordDecision = vi.fn<ReviewHttp['recordDecision']>(async () => {
    decided = true
    return {
      schema_version: 'description-selection-ack-v1',
      decision_id: `human_decision_${'a'.repeat(64)}`,
      advised: true,
      invalidation_sequences: [],
      confirmation: { status: 'unavailable' },
    }
  })
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  await userEvent.setup().click(
    await screen.findByRole('radio', {
      name: 'Choose advised value: Authored synthetic description.',
    }),
  )
  const reload = await screen.findByRole('button', { name: 'Reload this work' })
  const message = screen.getByText(
    'Your choice was recorded, but this work could not be reloaded. Choose Reload this work before choosing again.',
  )
  expect(message).toHaveAttribute('role', 'alert')
  expect(screen.queryByRole('button', { name: 'Try the same choice again' })).toBeNull()
  const status = screen.getByLabelText('Writing to your library')
  expect(message.nextElementSibling).toBe(reload)
  // Both sit right under the recorded choice, not at the field's foot.
  expect(message.previousElementSibling).toHaveClass('recorded-outcome')
  expect(reload.compareDocumentPosition(status) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
})

it.each(['verified', 'no_change_required'] as const)(
  'shows the exact authored %s outcome without renewing a stale binding',
  async (outcome) => {
    const authored = readCaseDetail(descriptionAdviceFixture)
    const field = authored.fields.find((item) => item.destination === 'description')
    if (!field) throw new Error('description fixture requires its field')
    const advice = field.descriptionAdvice
    if (!advice?.candidate) throw new Error('description fixture requires its candidate')
    field.descriptionAdvice = {
      ...advice,
      current: outcome === 'no_change_required',
      application_outcome: outcome,
      selected_advice: {
        candidate: advice.candidate,
        binding: advice.binding,
        current: outcome === 'no_change_required',
        formatted: null,
        visible_text: advice.visible_text,
      },
      selection: {
        decision_id: `automatic_decision_${'a'.repeat(64)}`,
        candidate_id: advice.candidate.candidate_id,
        binding: advice.binding,
        origin: 'automatic_policy',
        resolved_policy_id: `resolved_policy_${'b'.repeat(64)}`,
        qualification_manifest_sha256: 'c'.repeat(64),
        idempotency_digest: 'd'.repeat(64),
        occurred_at: 10,
        destination: 'description' as const,
        outcome: 'accept',
        application: 'guarded',
      },
    }
    renderRoute('/library?lens=all&preview=case-1&field=description', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...authored,
        id: 'case-1',
        fields: [field],
      })),
    })
    const option = await screen.findByRole('radio', { name: /^Choose advised value:/ })
    expect(option).toHaveAttribute('aria-checked', 'true')
    expect(option).toHaveTextContent(
      outcome === 'verified' ? 'Written to your library and checked.' : 'No change needed',
    )
    expect(option).not.toHaveTextContent('This advice is out of date.')
    if (outcome === 'verified') expect(option).toBeDisabled()
    expect(
      screen.getByRole('radio', { name: 'Choose current value: Existing description.' }),
    ).toHaveAttribute('aria-checked', 'false')
    expect(
      screen.getByRole('radio', { name: 'Choose proposed value: A qualified description.' }),
    ).toHaveAttribute('aria-checked', 'false')
  },
)

it.each([
  { origin: 'human', current: true, outcome: null, recorded: true },
  { origin: 'human', current: false, outcome: null, recorded: false },
  { origin: 'human', current: false, outcome: 'verified', recorded: true },
  { origin: 'human', current: true, outcome: 'no_change_required', recorded: true },
  { origin: 'automatic_policy', current: true, outcome: null, recorded: false },
] as const)(
  'labels only valid authored owner selections as recorded: %j',
  async ({ origin, current, outcome, recorded }) => {
    const authored = readCaseDetail(descriptionAdviceFixture)
    const field = authored.fields.find((item) => item.destination === 'description')
    if (!field) throw new Error('description fixture requires its field')
    const advice = field.descriptionAdvice
    if (!advice?.candidate) throw new Error('description fixture requires its candidate')
    field.descriptionAdvice = {
      ...advice,
      current,
      application_outcome: outcome,
      selected_advice: {
        candidate: advice.candidate,
        binding: advice.binding,
        current,
        formatted: null,
        visible_text: advice.visible_text,
      },
      selection: {
        decision_id: `${origin === 'human' ? 'human' : 'automatic'}_decision_${'a'.repeat(64)}`,
        candidate_id: advice.candidate.candidate_id,
        binding: advice.binding,
        origin,
        resolved_policy_id: `resolved_policy_${'b'.repeat(64)}`,
        qualification_manifest_sha256: 'c'.repeat(64),
        idempotency_digest: 'd'.repeat(64),
        occurred_at: 10,
        destination: 'description' as const,
        outcome: 'accept',
        application: 'guarded',
      },
    }
    const http = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...authored,
        id: 'case-1',
        fields: [field],
      })),
    }
    const url = '/library?lens=all&preview=case-1&field=description'
    const first = renderRoute(url, http)
    await screen.findByRole('radio', { name: /^Choose advised value:/ })
    const rail = screen.getByRole('navigation', { name: 'Review fields' })
    expect(within(rail).getByRole('button', { name: /^Description/ })).toHaveAccessibleName(
      recorded ? 'Description Decided' : 'Description Automatic',
    )
    expect(Boolean(screen.queryByText('Choice recorded.'))).toBe(recorded)
    const user = userEvent.setup()
    for (const departure of ['Evidence', 'History']) {
      // On Library, History is under More (#1477, L1).
      if (departure === 'History')
        await user.click(screen.getByRole('button', { name: 'More for this work' }))
      await user.click(screen.getByRole('link', { name: departure }))
      await screen.findByRole('heading', { name: departure })
      await user.click(screen.getByRole('link', { name: 'Back to work' }))
      await screen.findByRole('radio', { name: /^Choose advised value:/ })
      expect(Boolean(screen.queryByText('Choice recorded.'))).toBe(recorded)
    }
    cleanup()
    const fresh = renderRoute(url, http)
    expect(fresh.queryClient).not.toBe(first.queryClient)
    await screen.findByRole('radio', { name: /^Choose advised value:/ })
    expect(Boolean(screen.queryByText('Choice recorded.'))).toBe(recorded)
  },
)

it.each(['human', 'automatic_policy'] as const)(
  'describes persisted authored external outcomes truthfully for %s',
  async (origin) => {
    for (const scenario of [
      {
        current: true,
        outcome: null,
        capability: 'allowed',
        heading: 'Choice recorded',
        detail: null,
      },
      {
        current: true,
        outcome: null,
        capability: 'unavailable',
        heading: 'Choice recorded · Not written',
        detail: 'No library connection is set up to write it.',
      },
      {
        current: true,
        outcome: null,
        capability: 'insufficient_permission',
        heading: 'Choice recorded · Paused',
        detail: 'Writing is paused because the connection lacks permission for it.',
      },
      {
        current: false,
        outcome: null,
        capability: 'allowed',
        heading: 'Earlier choice',
        detail: 'Activity shows whether it was written.',
      },
      {
        current: false,
        outcome: 'verified',
        capability: 'unavailable',
        heading: 'Written and checked',
        detail: 'Activity lists it.',
      },
      {
        current: false,
        outcome: 'no_change_required',
        capability: 'insufficient_permission',
        heading: 'No change needed',
        detail: 'Activity lists it.',
      },
    ] as const) {
      const authored = readCaseDetail(descriptionAdviceFixture)
      const field = authored.fields.find((item) => item.destination === 'description')
      if (!field?.descriptionAdvice?.candidate)
        throw new Error('description fixture requires candidate')
      const advice = field.descriptionAdvice
      field.effectCapability = scenario.capability
      field.descriptionAdvice = {
        ...advice,
        current: scenario.current,
        application_outcome: scenario.outcome,
        selected_advice: {
          candidate: field.descriptionAdvice.candidate,
          binding: advice.binding,
          current: scenario.current,
          formatted: null,
          visible_text: advice.visible_text,
        },
        selection: {
          decision_id: `${origin === 'human' ? 'human' : 'automatic'}_decision_${'a'.repeat(64)}`,
          candidate_id: field.descriptionAdvice.candidate.candidate_id,
          binding: advice.binding,
          origin,
          resolved_policy_id: `resolved_policy_${'b'.repeat(64)}`,
          qualification_manifest_sha256: 'c'.repeat(64),
          idempotency_digest: 'd'.repeat(64),
          occurred_at: 10,
          destination: 'description' as const,
          outcome: 'accept',
          application: 'guarded',
        },
      }
      renderRoute('/library?lens=all&preview=case-1&field=description', {
        ...createHttp(),
        getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
          ...authored,
          id: 'case-1',
          fields: [field],
        })),
      })
      const panel = await screen.findByLabelText('Writing to your library')
      expect(panel).toHaveTextContent(scenario.heading)
      if (scenario.detail === null) {
        // The advice card says where progress shows; the box says it once (L5).
        expect(panel).toHaveTextContent(/^Writing to your libraryChoice recorded$/u)
        expect(panel.querySelector('em')).toBeNull()
      } else {
        expect(panel).toHaveTextContent(scenario.detail)
      }
      expect(panel).not.toHaveTextContent('queues nothing')
      cleanup()
    }
  },
)

it.each([true, false])(
  'marks a held automatic authored description as chosen only after Resume (held: %s)',
  async (held) => {
    const authored = readCaseDetail(descriptionAdviceFixture)
    const field = authored.fields.find((item) => item.destination === 'description')
    if (!field?.descriptionAdvice?.candidate)
      throw new Error('description fixture requires candidate')
    const advice = field.descriptionAdvice
    const candidate = field.descriptionAdvice.candidate
    field.effectCapability = 'unavailable'
    field.humanDecision = null
    field.automaticDecision = null
    field.manualHold = held
    field.descriptionAdvice = {
      ...advice,
      current: true,
      application_outcome: null,
      selected_advice: {
        candidate,
        binding: advice.binding,
        current: true,
        formatted: formattedAdvice,
        visible_text: formattedVisible,
      },
      selection: {
        decision_id: `automatic_decision_${'a'.repeat(64)}`,
        candidate_id: candidate.candidate_id,
        binding: advice.binding,
        origin: 'automatic_policy',
        resolved_policy_id: `resolved_policy_${'b'.repeat(64)}`,
        qualification_manifest_sha256: 'c'.repeat(64),
        idempotency_digest: 'd'.repeat(64),
        occurred_at: 10,
        destination: 'description' as const,
        outcome: 'accept',
        application: 'guarded',
      },
    }
    renderRoute('/library?lens=all&preview=case-1&field=description', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...authored,
        id: 'case-1',
        fields: [field],
      })),
    })
    const choices = await screen.findAllByRole('radio', { name: /^Choose advised value:/ })
    // A held choice has no change under way, so there is no library card (#1519).
    const panel = screen.queryByLabelText('Writing to your library')
    const [choice] = choices
    expect(choices).toHaveLength(1)
    expect(choice).toHaveAttribute('aria-checked', String(!held))
    expect(choice?.closest('article')?.classList.contains('is-selected')).toBe(!held)
    expect(Boolean(screen.queryByText(/^Activity shows whether your library was changed\./))).toBe(
      !held,
    )
    expect(Boolean(panel?.textContent.includes('Choice recorded'))).toBe(!held)
    if (held) expect(panel).toBeNull()
    expect(Boolean(screen.queryByRole('button', { name: 'Resume automatic handling' }))).toBe(held)
    if (held)
      expect(
        screen.getByText('Your earlier choice still holds this field.', { exact: false }),
      ).toBeVisible()
  },
)

it.each(['ready', 'needs_review', 'stale', 'absent'] as const)(
  'does not infer external application from unselected %s advice',
  async (state) => {
    const authored = readCaseDetail(descriptionAdviceFixture)
    const field = authored.fields.find((item) => item.destination === 'description')
    if (!field?.descriptionAdvice?.candidate)
      throw new Error('description fixture requires candidate')
    field.effectCapability = 'allowed'
    if (state === 'absent') field.descriptionAdvice = null
    else
      field.descriptionAdvice = {
        ...field.descriptionAdvice,
        current: state !== 'stale',
        selection: null,
        candidate: {
          ...field.descriptionAdvice.candidate,
          output: {
            ...field.descriptionAdvice.candidate.output,
            disposition: state === 'needs_review' ? 'needs_review' : 'ready',
          },
        },
      }
    renderRoute('/library?lens=all&preview=case-1&field=description', {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...authored,
        id: 'case-1',
        fields: [field],
      })),
    })
    // An eligible field with no recorded change has no library card (#1519).
    await screen.findByRole('heading', { name: /description/iu })
    expect(screen.queryByLabelText('Writing to your library')).toBeNull()
    expect(
      screen.queryByText(/Eligible for a library update|Being eligible sends nothing/u),
    ).toBeNull()
  },
)

it.each(['requested', 'running', 'failed', 'limited', 'interrupted', 'succeeded'] as const)(
  'retains the recorded authored choice across %s retry and fresh route load',
  async (state) => {
    const { default: retries } = await import('./descriptionAdviceRetryFixture.json')
    const payload = {
      ...descriptionAdviceFixture,
      fields: descriptionAdviceFixture.fields.map((field) =>
        field.destination === 'description'
          ? { ...field, description_advice: retries[state] }
          : field,
      ),
    }
    const authored = readCaseDetail(payload)
    const field = authored.fields.find((item) => item.destination === 'description')
    if (!field?.descriptionAdvice?.selected_advice)
      throw new Error('selected retry fixture required')
    const http = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...authored,
        id: 'case-1',
        fields: [field],
      })),
    }
    for (let load = 0; load < 2; load++) {
      renderRoute('/library?lens=all&preview=case-1&field=description', http)
      const choices = await screen.findAllByRole('radio', { name: /^Choose advised value:/ })
      expect(choices).toHaveLength(state === 'succeeded' ? 2 : 1)
      expect(choices[0]).toHaveAttribute('aria-checked', 'true')
      expect(choices[0]).toBeDisabled()
      expect(screen.getByText('Choice recorded.')).toBeVisible()
      expect(field.effectCapability).toBe('unavailable')
      expect(screen.getByLabelText('Writing to your library')).toHaveTextContent(
        'Choice recorded · Not written',
      )
      expect(screen.getByLabelText('Writing to your library')).toHaveTextContent(
        'No library connection is set up to write it.',
      )
      if (state === 'requested' || state === 'running')
        expect(screen.getByText(/Preparing description advice/)).toBeVisible()
      if (state === 'failed') {
        expect(screen.getByText(/The description adviser is unavailable/)).toBeVisible()
        // Its Settings → Reviewer path links to that section (#1765).
        expect(screen.getByRole('link', { name: 'Settings → Reviewer' })).toHaveAttribute(
          'href',
          '/settings?group=reviewer',
        )
      }
      // Refused at the daily limit, it is asked for again by itself, so it
      // points at no setting and offers no retry (#2798).
      if (state === 'limited')
        expect(
          screen.getByText(
            /Mechanical Librarian reached its daily limit of description suggestions\. This suggestion is asked for again when the limit resets\.$/,
          ),
        ).toBeVisible()
      expect(screen.queryAllByRole('button', { name: 'Retry description advice' })).toHaveLength(
        state === 'requested' || state === 'running' || state === 'limited' ? 0 : 1,
      )
      if (state === 'succeeded') {
        expect(choices[1]).toBeEnabled()
        expect(choices[1]).toHaveAttribute('aria-checked', 'false')
      }
      cleanup()
    }
  },
)

it('shows a carried description choice on a case no advice attempt ran on', async () => {
  // The owner removed the description adviser after choosing, so the next
  // reading's case has the carried choice and no attempt (#2172).
  const { default: retries } = await import('./descriptionAdviceRetryFixture.json')
  const carried = {
    ...retries.failed,
    state: null,
    failure: null,
    engine: null,
    model: null,
    attempt_id: null,
    candidate: null,
    current: false,
    binding: retries.failed.selection.binding,
  }
  const payload = {
    ...descriptionAdviceFixture,
    fields: descriptionAdviceFixture.fields.map((field) =>
      field.destination === 'description' ? { ...field, description_advice: carried } : field,
    ),
  }
  const authored = readCaseDetail(payload)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field?.descriptionAdvice?.selected_advice) throw new Error('carried fixture required')
  expect(field.descriptionAdvice.attempt_id).toBeNull()
  renderRoute('/library?lens=all&preview=case-1&field=description', {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
      ...authored,
      id: 'case-1',
      fields: [field],
    })),
  })
  const choice = await screen.findByRole('radio', {
    name: 'Choose advised value: Authored synthetic description.',
  })
  expect(choice).toHaveAttribute('aria-checked', 'true')
  expect(choice).toBeDisabled()
  expect(choice).toHaveTextContent('Description adviser · Earlier choice')
  expect(choice).toHaveAccessibleDescription(/Your choice/u)
  expect(choice).toHaveAccessibleDescription(/Activity shows whether your library was changed\./u)
  expect(screen.queryByRole('button', { name: 'Retry description advice' })).toBeNull()
  expect(document.querySelector('.description-advice-preparation')).toBeNull()
})

it('keeps retained automatic advice reversible during a preservation-only retry', async () => {
  const { default: payload } = await import('./descriptionAdvicePreservationFixture.json')
  const authored = readCaseDetail(payload)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field?.descriptionAdvice?.selected_advice)
    throw new Error('Selected preservation fixture required')
  expect(field.preservationOnly).toBe(true)
  // Every source repeats the description, so the retained advice keeps the
  // adviser's text and Keep current available (#1905).
  expect(field.editable).toBe(true)
  expect(field.decisionActions).toEqual(['keep_current', 'accept'])
  expect(field.proposedValues).toEqual([])
  expect(field.descriptionAdvice.selection?.origin).toBe('automatic_policy')
  expect(field.descriptionAdvice.candidate).toBeNull()
  expect(field.descriptionAdvice.application_outcome).toBeNull()
  renderRoute('/library?lens=all&preview=case-1&field=description', {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
      ...authored,
      id: 'case-1',
      fields: [field],
    })),
  })
  const retained = await screen.findByRole('radio', {
    name: 'Choose advised value: Authored synthetic description.',
  })
  expect(retained).toBeDisabled()
  expect(retained).toHaveAttribute('aria-checked', 'true')
  expect(retained).toHaveTextContent('Description adviser · Earlier choice')
  expect(screen.getByRole('radio', { name: /^Choose current/u })).toBeEnabled()
  expect(screen.queryByRole('radio', { name: /^Choose proposed value/u })).toBeNull()
  expect(screen.getByText(/Preparing description advice/)).toBeVisible()
  expect(screen.queryByText('Choice recorded.')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Description Decided' })).toBeNull()
  expect(screen.getByRole('button', { name: /^Description/u })).toHaveAccessibleName(
    'Description Automatic',
  )
  expect(screen.getByLabelText('Writing to your library')).toHaveTextContent(
    'No library connection is set up to write it.',
  )
})

it('says advice the adviser was unsure of is never applied by Automatic', async () => {
  const { default: payload } = await import('./descriptionAdviceRepeatedFixture.json')
  const advice = readCaseDetail(payload).fields.find(
    (item) => item.destination === 'description',
  )?.descriptionAdvice
  if (!advice?.candidate) throw new Error('Repeated advice fixture required')
  expect(
    descriptionAdviceStatus({
      ...advice,
      candidate: {
        ...advice.candidate,
        output: { ...advice.candidate.output, disposition: 'needs_review' },
      },
    }),
  ).toBe('The adviser was unsure of this text, so Automatic never applies it.')
})

it('offers Keep current beside advice on a description every source repeats', async () => {
  const { default: payload } = await import('./descriptionAdviceRepeatedFixture.json')
  const authored = readCaseDetail(payload)
  const field = authored.fields.find((item) => item.destination === 'description')
  if (!field?.descriptionAdvice?.candidate) throw new Error('Repeated advice fixture required')
  expect(field.preservationOnly).toBe(true)
  expect(field.classification).toBe('owner_choosable')
  expect(field.needsAttention).toBe(false)
  expect(field.editable).toBe(true)
  expect(field.decisionActions).toEqual(['keep_current', 'accept'])
  expect(field.proposedValues).toEqual([])
  const reason =
    "Every source repeats your current description, so there is nothing to decide. You can still keep it or choose the adviser's text."
  expect(field.classificationReason).toBe(reason)
  const http = {
    ...createHttp(),
    getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
      ...authored,
      id: 'case-1',
      fields: [field],
    })),
  }
  renderRoute('/library?lens=all&preview=case-1&field=description', http)
  const advised = await screen.findByRole('radio', {
    name: 'Choose advised value: Authored synthetic description.',
  })
  expect(advised).toBeEnabled()
  expect(advised).toHaveAttribute('aria-checked', 'false')
  expect(screen.getByRole('button', { name: /^Description/u })).toHaveAccessibleName(
    'Description Optional',
  )
  expect(screen.getByText(reason)).toBeVisible()
  expect(screen.queryByRole('radio', { name: /^Choose proposed value/u })).toBeNull()
  const current = screen.getByRole('radio', { name: /^Choose current/u })
  expect(current).toBeEnabled()
  const user = userEvent.setup()
  await user.click(current)
  await waitFor(() => expect(http.recordDecision).toHaveBeenCalledOnce())
  expect(vi.mocked(http.recordDecision).mock.calls[0]?.[1]).toMatchObject({
    destination: 'description',
    outcome: 'keep_current',
  })
})

it.each([
  ['header-open', '', false],
  ['compact-open', '&preview=case-1', false],
  ['header-close', '&attention=open', true],
  ['rail-close', '&preview=case-1&attention=open', true],
] as const)(
  'composes the latest Library draft with explicit Attention %s',
  async (kind, extra, closing) => {
    const { router } = renderRoute(
      '/library?lens=all&q=before&cursor=library-page&attentionCursor=attention-page' + extra,
    )
    const query = await screen.findByRole('searchbox')
    await screen.findByRole('heading', { name: extra.includes('preview') ? 'A Book' : 'Works' })
    const user = userEvent.setup()
    if (closing)
      await waitFor(() => expect(screen.getByRole('heading', { name: 'Attention' })).toHaveFocus())
    await user.clear(query)
    await user.type(query, 'after ')
    const button =
      kind === 'rail-close'
        ? within(screen.getByRole('complementary', { name: 'Attention queue' })).getByRole(
            'button',
            { name: 'Close' },
          )
        : screen.getByRole('button', { name: 'Attention 1 work' })
    await user.click(button)
    await waitFor(() => {
      expect(router.state.location.search.q).toBe('after')
      expect(router.state.location.search.attention).toBe(closing ? undefined : 'open')
    })
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 200))
    })
    expect(query).toHaveValue('after ')
    expect(router.state.location.search.cursor).toBeUndefined()
    expect(router.state.location.search.attentionCursor).toBeUndefined()
  },
)

it('retains independent Library and Attention cursors for a drawer-only intent', async () => {
  const { router } = renderRoute(
    '/library?lens=all&q=before&cursor=library-page&attentionCursor=attention-page',
  )
  await screen.findByRole('heading', { name: 'Works' })
  await userEvent.setup().click(screen.getByRole('button', { name: /^Attention / }))
  await waitFor(() => expect(router.state.location.search.attention).toBe('open'))
  expect(router.state.location.search).toEqual({
    lens: 'all',
    q: 'before',
    cursor: 'library-page',
    attentionCursor: 'attention-page',
    attention: 'open',
  })
})

it('composes Attention after an already submitted search and retains newer rapid typing', async () => {
  const { router } = renderRoute('/library?lens=all&q=before&preview=case-1')
  await screen.findByRole('heading', { name: 'A Book' })
  const query = screen.getByRole('searchbox')
  const original = router.navigate.bind(router)
  let release!: () => void
  let replacements = 0
  const delayed = vi.spyOn(router, 'navigate').mockImplementation((options) => {
    if (options.from !== '/library' || ++replacements !== 1) return original(options)
    return new Promise((resolve, reject) => {
      release = () => {
        void original(options).then(resolve, reject)
      }
    })
  })
  fireEvent.change(query, { target: { value: 'submitted' } })
  await waitFor(() => expect(replacements).toBe(1))
  fireEvent.change(query, { target: { value: 'latest' } })
  await userEvent.setup().click(screen.getByRole('button', { name: 'Attention 1 work' }))
  fireEvent.change(query, { target: { value: 'newest' } })
  act(() => release())
  await waitFor(() =>
    expect(router.state.location.search).toEqual({
      lens: 'all',
      preview: 'case-1',
      q: 'newest',
      attention: 'open',
    }),
  )
  expect(query).toHaveValue('newest')
  delayed.mockRestore()
})

it('restores the combined search and drawer through real Back and Forward', async () => {
  const { router } = renderRoute('/library?lens=all&q=before')
  await screen.findByRole('heading', { name: 'Works' })
  const query = screen.getByRole('searchbox')
  fireEvent.change(query, { target: { value: 'after' } })
  await userEvent.setup().click(screen.getByRole('button', { name: /^Attention / }))
  await waitFor(() =>
    expect(router.state.location.search).toEqual({ lens: 'all', q: 'after', attention: 'open' }),
  )
  act(() => router.history.back())
  await waitFor(() => expect(router.state.location.search).toEqual({ lens: 'all', q: 'before' }))
  expect(query).toHaveValue('before')
  act(() => router.history.forward())
  await waitFor(() =>
    expect(router.state.location.search).toEqual({ lens: 'all', q: 'after', attention: 'open' }),
  )
  expect(query).toHaveValue('after')
})

it('abandons composed Attention and search when external same-route navigation wins', async () => {
  const { router } = renderRoute('/library?lens=all&q=before&preview=case-1')
  await screen.findByRole('heading', { name: 'A Book' })
  const query = screen.getByRole('searchbox')
  const original = router.navigate.bind(router)
  let release!: () => void
  let replacements = 0
  const delayed = vi.spyOn(router, 'navigate').mockImplementation((options) => {
    if (options.from !== '/library' || ++replacements !== 1) return original(options)
    return new Promise((resolve, reject) => {
      release = () => {
        void original(options).then(resolve, reject)
      }
    })
  })
  fireEvent.change(query, { target: { value: 'obsolete' } })
  await waitFor(() => expect(replacements).toBe(1))
  fireEvent.change(query, { target: { value: 'queued' } })
  await userEvent.setup().click(screen.getByRole('button', { name: 'Attention 1 work' }))
  await act(async () => {
    await original({
      to: '/library',
      search: { lens: 'needs_attention', q: 'external', preview: 'case-1' },
    })
  })
  await waitFor(() => expect(query).toHaveValue('external'))
  act(() => release())
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 200))
  })
  expect(router.state.location.search).toEqual({
    lens: 'needs_attention',
    q: 'external',
    preview: 'case-1',
  })
  expect(query).toHaveValue('external')
  delayed.mockRestore()
})

it('commits an explicitly cleared search together with Attention', async () => {
  const { router } = renderRoute('/library?lens=all&q=before&cursor=old&attentionCursor=older')
  await screen.findByRole('heading', { name: 'Works' })
  const query = screen.getByRole('searchbox')
  fireEvent.change(query, { target: { value: '' } })
  await userEvent.setup().click(screen.getByRole('button', { name: /^Attention / }))
  await waitFor(() =>
    expect(router.state.location.search).toEqual({ lens: 'all', attention: 'open' }),
  )
  expect(query).toHaveValue('')
})

// An empty queue says why. Under a search, Clear search shows the whole
// queue without closing it and leaves focus on its heading (#2224).
describe('an empty Attention queue', () => {
  const emptyItem = {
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
  }

  it('says no work matching the search needs a decision, and clears it in place', async () => {
    const http = createHttp()
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ q }) =>
      q === 'none' ? { total: 0, items: [] } : { total: 1, items: [emptyItem] },
    )
    const { router } = renderRoute('/library?lens=all&q=none&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    await routeSettled()
    expect(await within(rail).findByText('No works matching “none” need you.')).toBeVisible()
    await userEvent.setup().click(within(rail).getByRole('button', { name: 'Clear search' }))
    expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus()
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', attention: 'open' }),
    )
    expect(await within(rail).findByRole('button', { name: /^Title · .*, A Book$/u })).toBeVisible()
    expect(within(rail).queryByText(/need you\.$/u)).toBeNull()
    expect(within(rail).queryByRole('button', { name: 'Clear search' })).toBeNull()
    expect(screen.getByRole('searchbox')).toHaveValue('')
    await waitFor(() =>
      expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus(),
    )
  })

  // The owner may move on before the clear lands; neither the rail nor
  // Library's route-ready focus then takes focus from where they put it
  // (#2287).
  it('leaves focus where the owner moved it before the clear lands', async () => {
    const http = createHttp()
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ q }) =>
      q === 'none' ? { total: 0, items: [] } : { total: 1, items: [emptyItem] },
    )
    const { router } = renderRoute('/library?lens=all&q=none&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    await routeSettled()
    expect(await within(rail).findByText('No works matching “none” need you.')).toBeVisible()
    // The rail's opening reveal has taken focus to its heading.
    await waitFor(() =>
      expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus(),
    )
    fireEvent.click(within(rail).getByRole('button', { name: 'Clear search' }))
    const next = within(screen.getByRole('group', { name: 'Library views' })).getByRole('button', {
      name: 'Works',
    })
    next.focus()
    await waitFor(() =>
      expect(router.state.location.search).toEqual({ lens: 'all', attention: 'open' }),
    )
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 200))
    })
    expect(within(rail).getByRole('heading', { name: 'Attention' })).not.toHaveFocus()
    expect(next).toHaveFocus()
  })

  // A lens chosen while a typed search waits is a navigation of its own, so
  // focus goes on to the header, not kept on the lens (#2287).
  it('moves focus to the header when a lens is chosen while a typed search waits', async () => {
    const { router } = renderRoute('/library?lens=all')
    await waitFor(() => expect(document.querySelector('[data-route-focus]')).toHaveFocus())
    const box = screen.getByLabelText('Search title, author, identifier, library, or format')
    act(() => box.focus())
    fireEvent.change(box, { target: { value: 'clock' } })
    const lens = screen.getByRole('link', { name: 'Needs you' })
    act(() => lens.focus())
    fireEvent.click(lens)
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ lens: 'needs_attention' }),
    )
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 250))
    })
    expect(router.state.location.search.q).toBeUndefined()
    await waitFor(() => expect(document.querySelector('[data-route-focus]')).toHaveFocus())
  })

  it('says no work needs a decision, with nothing to clear, without a search', async () => {
    const http = createHttp()
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(async () => ({ total: 0, items: [] }))
    renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    expect(await within(rail).findByText('No works need you.')).toBeVisible()
    expect(within(rail).queryByRole('button', { name: 'Clear search' })).toBeNull()
  })

  it('says nothing when the read starts at a later, empty page', async () => {
    const http = createHttp()
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) =>
      cursor ? { total: 1, items: [] } : { total: 1, items: [emptyItem] },
    )
    renderRoute('/library?lens=all&attention=open&attentionCursor=c2', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    await waitFor(() =>
      expect(http.getAttention).toHaveBeenCalledWith(
        { q: undefined, cursor: 'c2' },
        expect.any(AbortSignal),
        'foreground',
      ),
    )
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50))
    })
    expect(within(rail).queryByText(/need you\.$/u)).toBeNull()
  })

  it('says nothing while a further page may still hold works', async () => {
    const http = createHttp()
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) =>
      cursor
        ? { total: 1, items: [emptyItem] }
        : { total: 1, items: [], nextCursor: 'attention-page-2' },
    )
    renderRoute('/library?lens=all&q=book&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    expect(await within(rail).findByRole('button', { name: 'Load more attention' })).toBeVisible()
    expect(within(rail).queryByText(/need you\.$/u)).toBeNull()
  })
})

// On a wide screen the first work is selected as the list arrives. An
// Attention press just before that selection lands still opens the queue.
it('keeps an Attention press made as the wide default selection lands', async () => {
  const previousMatchMedia = window.matchMedia
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query === '(min-width: 761px)',
    media: query,
    onchange: null,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
    dispatchEvent: vi.fn(() => true),
  }))
  onTestFinished(() => {
    vi.stubGlobal('matchMedia', previousMatchMedia)
  })
  const http = createHttp()
  let releaseLibrary: (value: LibraryView) => void = () => undefined
  http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(
    () =>
      new Promise((resolve) => {
        releaseLibrary = resolve
      }),
  )
  http.getAttention = vi.fn<ReviewHttp['getAttention']>(async () => ({ total: 1, items: [] }))
  const { router } = renderRoute('/library?lens=all', http)
  const toggle = await screen.findByRole('button', { name: /^Attention/u })
  await waitFor(() => expect(http.getLibrary).toHaveBeenCalled())
  // The press lands while the default selection's navigation is under way.
  const unsubscribe = router.subscribe('onBeforeNavigate', ({ toLocation }) => {
    if ((toLocation.search as { preview?: string }).preview !== 'case-1') return
    unsubscribe()
    fireEvent.click(toggle)
  })
  onTestFinished(unsubscribe)
  await act(async () => releaseLibrary(library))
  await waitFor(() =>
    expect(router.state.location.search).toEqual({
      lens: 'all',
      preview: 'case-1',
      attention: 'open',
    }),
  )
  expect(await screen.findByLabelText('Attention queue')).toBeVisible()
})

// A work the owner chooses is a later choice than an Attention press still on
// its way, so that press does not open the queue over it.
it('lets a chosen work cancel an Attention press still on its way', async () => {
  const previousMatchMedia = window.matchMedia
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: query === '(min-width: 761px)',
    media: query,
    onchange: null,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
    dispatchEvent: vi.fn(() => true),
  }))
  onTestFinished(() => {
    vi.stubGlobal('matchMedia', previousMatchMedia)
  })
  const http = createHttp()
  const work = library.works[0]
  if (!work) throw new Error('public work fixture required')
  http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(async () => ({
    ...library,
    works: [
      work,
      {
        ...work,
        id: 'case-2',
        reviewCaseId: 'case-2',
        workId: 'library_work_2',
        title: 'Another Book',
      },
    ],
  }))
  http.getAttention = vi.fn<ReviewHttp['getAttention']>(async () => ({ total: 1, items: [] }))
  const { router } = renderRoute('/library?lens=all', http)
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-1'))
  const toggle = screen.getByRole('button', { name: /^Attention/u })
  // The press lands while the owner's choice of another work is under way.
  const unsubscribe = router.subscribe('onBeforeNavigate', ({ toLocation }) => {
    if ((toLocation.search as { preview?: string }).preview !== 'case-2') return
    unsubscribe()
    fireEvent.click(toggle)
  })
  onTestFinished(unsubscribe)
  fireEvent.click(await screen.findByRole('button', { name: /^Another Book\./u }))
  await waitFor(() => expect(router.state.location.search.preview).toBe('case-2'))
  await act(() => new Promise((resolve) => setTimeout(resolve, 50)))
  expect(router.state.location.search).toEqual({ lens: 'all', preview: 'case-2' })
})

it.each([
  ['', 'Current title', 'default'],
  ['before', '', 'default'],
  ['', 'Current title', 'selection'],
  ['', 'Current title', 'back'],
] as const)(
  'preserves search ownership %s to %s with %s when the first wide page arrives',
  async (initialQuery, draft, action) => {
    const previousMatchMedia = window.matchMedia
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: query === '(min-width: 761px)',
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(() => true),
    }))
    onTestFinished(() => {
      vi.stubGlobal('matchMedia', previousMatchMedia)
    })
    let releaseInitial: (value: LibraryView) => void = () => undefined
    const http = createHttp()
    const work = library.works[0]
    if (!work) throw new Error('public work fixture required')
    const filtered = {
      ...library,
      works: [{ ...work, reviewCaseId: 'filtered-case', title: 'Filtered work' }],
    }
    let first = true
    // Only the initial URL's first page arrives late; with a search, the
    // library summary is a separate read and is not that page.
    http.getLibrary = vi.fn<ReviewHttp['getLibrary']>((search) => {
      if (!first || (search.q ?? '') !== initialQuery) return Promise.resolve(filtered)
      first = false
      return new Promise((resolve) => {
        releaseInitial = resolve
      })
    })
    http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async (id) => ({ ...detail, id }))
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const router = createApplicationRouter(
      http,
      queryClient,
      createMemoryHistory({
        initialEntries: [
          '/library?lens=all&q=prior&preview=prior-case',
          '/library?lens=all' + (initialQuery ? '&q=' + initialQuery : ''),
        ],
      }),
    )
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    )
    const selected: (string | undefined)[] = []
    const unsubscribe = router.subscribe('onResolved', () => {
      selected.push(router.state.location.search.preview)
    })
    onTestFinished(unsubscribe)
    const query = await screen.findByRole('searchbox')
    expect(screen.getByText('Loading works…')).toBeVisible()
    if (action === 'default') {
      const user = userEvent.setup()
      if (draft) await user.type(query, draft)
      else await user.clear(query)
      expect(query).toHaveValue(draft)
      await act(async () => releaseInitial(library))
      await waitFor(() => expect(router.state.location.search.q).toBe(draft || undefined))
      expect(query).toHaveValue(draft)
      expect(query).toHaveFocus()
      expect(query).toHaveProperty('selectionStart', draft.length)
      await waitFor(() => expect(router.state.location.search.preview).toBe('filtered-case'))
      expect(selected).not.toContain('case-1')
      return
    }
    vi.useFakeTimers()
    try {
      fireEvent.change(query, { target: { value: draft } })
      expect(query).toHaveValue(draft)
      await act(async () => releaseInitial(library))
      await vi.waitFor(
        () => expect(screen.getByRole('button', { name: /^A Book\./ })).toBeVisible(),
        { interval: 0 },
      )
      // Selection and Back must precede the pending draft's debounce deadline.
      expect(router.state.location.search.q).toBeUndefined()
      expect(router.state.location.search.preview).toBeUndefined()
      if (action === 'selection') fireEvent.click(screen.getByRole('button', { name: /^A Book\./ }))
      else act(() => router.history.back())
      await vi.waitFor(
        () =>
          expect(router.state.location.search.preview).toBe(
            action === 'selection' ? 'case-1' : 'prior-case',
          ),
        { interval: 0 },
      )
      await act(() => vi.advanceTimersByTimeAsync(150))
      expect(router.state.location.search.q).toBe(action === 'selection' ? undefined : 'prior')
      expect(query).toHaveValue(action === 'selection' ? '' : 'prior')
      expect(router.state.location.search.preview).toBe(
        action === 'selection' ? 'case-1' : 'prior-case',
      )
    } finally {
      vi.useRealTimers()
    }
  },
)

it('pages selected-field observations and retries without creating a choice', async () => {
  const user = userEvent.setup()
  const http = createHttp()
  http.getEvidence = vi
    .fn<ReviewHttp['getEvidence']>()
    .mockResolvedValueOnce({
      items: [
        {
          destinations: ['isbn'],
          language: null,
          observation: 'ISBN: 9780000000002',
          role: 'external_observation',
          source: 'Open Library',
        },
      ],
      missingLineageCount: 0,
      sourceLedger: [],
      nextCursor: 'page-two',
    })
    .mockRejectedValueOnce(new Error('temporary read failure'))
    .mockResolvedValueOnce({
      items: [
        {
          destinations: ['title'],
          language: null,
          observation: 'Title: contradicted retained fact',
          role: 'external_observation',
          source: 'Open Library',
        },
      ],
      missingLineageCount: 0,
      sourceLedger: [],
    })
  renderRoute('/library?lens=all&preview=case-1&field=title', http)
  const region = await screen.findByRole('region', { name: 'Other source values' })
  const more = await within(region).findByRole('button', { name: 'Show more source values' })
  // The button says more can be shown; no line beside it repeats that (#1765).
  expect(more.closest('p')).toHaveTextContent(/^Show more source values$/u)
  await user.click(more)
  await user.click(await within(region).findByRole('button', { name: 'Try again' }))
  expect(await within(region).findByText('contradicted retained fact')).toBeVisible()
  expect(within(region).queryByText('Title: contradicted retained fact')).toBeNull()
  expect(within(region).queryByText('ISBN: 9780000000002')).toBeNull()
  expect(within(region).queryByRole('button')).toBeNull()
  expect(http.getEvidence).toHaveBeenLastCalledWith(
    'case-1',
    'page-two',
    expect.any(AbortSignal),
    expect.anything(),
  )
  expect(http.recordDecision).not.toHaveBeenCalled()
})

it('counts linked corroborating authorities once and keeps observations separate', async () => {
  const user = userEvent.setup()
  const field = detail.fields[0]
  if (!field) throw new Error('title field required')
  const http = createHttp()
  http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
    ...detail,
    fields: [
      {
        ...field,
        choiceContexts: [
          {
            alternativeId: null,
            selection: 'current',
            limitations: [],
            rationale: 'Retained current title.',
            recommendation: 'no_recommendation',
            recommendationReason: 'No recommendation.',
            evidence: [
              {
                source: 'Open Library',
                language: null,
                observation: 'Title: Old title',
                role: 'external_corroboration',
              },
              {
                source: 'Open Library',
                language: null,
                observation: 'Edition title: Old title',
                role: 'external_corroboration',
              },
              {
                source: 'Unnamed source',
                language: null,
                observation: 'Title: Other title',
                role: 'external_observation',
              },
              {
                source: 'EPUB metadata',
                language: null,
                observation: 'Title: Old title',
                role: 'local_presence',
              },
            ],
          },
        ],
      },
    ],
  }))
  renderRoute('/library?lens=all&preview=case-1&field=title', http)
  await user.click(await screen.findByRole('button', { name: /^Evidence for Current value:/u }))
  expect(screen.getByText('1 source confirms this choice.')).toBeVisible()
  expect(screen.getByText(wholeText('Title: Other title'))).toBeVisible()
  expect(screen.getByText('Reports this value')).toBeVisible()
  expect(http.recordDecision).not.toHaveBeenCalled()
})

it('names a language observation as Detail does, in choice evidence and recorded observations (#1286 L1)', async () => {
  const user = userEvent.setup()
  const field = detail.fields[0]
  if (!field) throw new Error('title field required')
  const http = createHttp()
  http.getCaseDetail = vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
    ...detail,
    fields: [
      {
        ...field,
        destination: 'language' as const,
        choiceContexts: [
          {
            alternativeId: null,
            selection: 'current',
            limitations: [],
            rationale: 'Retained current language.',
            recommendation: 'no_recommendation',
            recommendationReason: 'No recommendation.',
            evidence: [
              {
                source: 'Audiobookshelf record',
                language: 'pt-BR',
                observation: 'Language: pt-BR',
                role: 'local_presence',
              },
            ],
          },
        ],
      },
    ],
  }))
  http.getEvidence = vi.fn<ReviewHttp['getEvidence']>(async () => ({
    items: [
      {
        destinations: ['language'],
        language: 'zh-Hant',
        observation: 'Language: zh-Hant. Not offered as a choice.',
        role: 'external_observation',
        source: 'Open Library',
      },
      {
        destinations: ['language'],
        language: 'UND',
        observation: 'Language: UND. Not offered as a choice. The language is not known.',
        role: 'local_presence',
        source: 'Opening pages',
      },
    ],
    missingLineageCount: 0,
    sourceLedger: [],
  }))
  renderRoute('/library?lens=all&preview=case-1&field=language', http)
  await user.click(await screen.findByRole('button', { name: /^Evidence for Current value:/u }))
  expect(screen.getByText(wholeText('Language: Brazilian Portuguese (pt-BR)'))).toBeVisible()
  expect(screen.queryByText(wholeText('Language: pt-BR'))).toBeNull()
  // Under the Language heading the source values drop their "Language: " prefix.
  const region = await screen.findByRole('region', { name: 'Other source values' })
  expect(
    await within(region).findByText('Traditional Chinese (zh-Hant). Not offered as a choice.'),
  ).toBeVisible()
  expect(
    within(region).getByText('UND. Not offered as a choice. The language is not known.'),
  ).toBeVisible()
})

describe('library provider throttling notice (#1282)', () => {
  const noon = new Date(2026, 9, 23, 12, 0)
  const seconds = (date: Date) => Math.floor(date.getTime() / 1000)
  // The time and its meridiem never wrap apart (#1282 R3 F8).
  const clock = (date: Date) =>
    new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit', hourCycle: 'h23' })
      .format(date)
      .replace(/\s/g, '\u00a0')
  const entry = (overrides: Partial<ProviderThrottleEntry> = {}): ProviderThrottleEntry => ({
    library: 'Synthetic ebooks',
    adapter: 'google_books',
    state: 'waiting',
    reasons: ['burst_throttled'],
    deferred: 214,
    next_retry_at: null,
    remedy: null,
    // Waiting a day since long ago, so the default entry needs the owner and
    // shows in the notice; a routine wait says `notice_at: null` (#1494).
    notice_at: 1,
    untried: false,
    ...overrides,
  })
  const throttled = (
    entries: ProviderThrottleEntry[],
    retry: ProviderThrottlingView['retry'] = 'available',
  ): PreparationView => ({
    ...idlePreparation,
    schema_version: 'review-preparation-v3',
    recovery_required: false,
    active: false,
    actionable: false,
    paused: false,
    libraries: [],
    provider_throttling: { generation: 4, retry, entries, answered: [] },
  })
  const notice = async () => {
    const existing = screen.queryByRole('region', { name: 'Source lookups' })
    if (existing) return existing
    fireEvent.click(await screen.findByRole('button', { name: /View source details/ }))
    return screen.findByRole('region', { name: 'Source lookups' })
  }
  const container = () => document.querySelector<HTMLElement>('.source-lookups')
  const freezeNoon = () => {
    vi.useFakeTimers({ toFake: ['Date'], now: noon })
    onTestFinished(() => {
      vi.useRealTimers()
    })
  }

  it.each(['focused', 'elsewhere', 'never focused'] as const)(
    'hands off a cleared source cue only when it held focus: %s',
    async (placement) => {
      let current = throttled([entry()])
      const http = { ...createHttp(), getPreparation: vi.fn(async () => current) }
      const { queryClient } = renderRoute('/library?lens=all', http)
      const cue = await screen.findByRole('button', { name: /View source details/ })
      const elsewhere = screen.getByRole('link', { name: 'Activity' })
      if (placement !== 'never focused') cue.focus()
      if (placement !== 'focused') elsewhere.focus()
      current = throttled([entry({ deferred: 215 })])
      await act(() => queryClient.invalidateQueries({ queryKey: ['review-preparation'] }))
      await waitFor(() => expect(cue).toHaveTextContent('215 lookups delayed'))
      expect(placement === 'focused' ? cue : elsewhere).toHaveFocus()
      current = throttled([])
      await act(() => queryClient.invalidateQueries({ queryKey: ['review-preparation'] }))
      await waitFor(() =>
        expect(screen.queryByRole('button', { name: /View source details/ })).toBeNull(),
      )
      if (placement === 'focused')
        expect(document.querySelector('#main-content [data-route-focus]')).toHaveFocus()
      else expect(elsewhere).toHaveFocus()
    },
  )

  it('offers Retry now only while some library has lookups waiting (#2111)', async () => {
    freezeNoon()
    const keyless = entry({ remedy: 'add_api_key', deferred: 0 })
    let current = throttled([keyless])
    const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => current) }
    const { queryClient } = renderRoute('/library?lens=all', http)
    const shown = await notice()
    // The source still says why its next lookups wait, and how to fix it.
    expect(shown).toHaveTextContent('Limiting requests. Retry due now.')
    expect(within(shown).getByRole('link', { name: 'Add a Google Books API key' })).toBeVisible()
    expect(within(shown).queryByRole('button', { name: 'Retry now' })).toBeNull()
    expect(shown).not.toHaveTextContent('Retries the waiting lookups')
    // Retry now acts on every library, so lookups waiting in a routine entry
    // the notice does not list bring it back.
    current = throttled([
      keyless,
      entry({ library: 'Second shelf', adapter: 'open_library', deferred: 5, notice_at: null }),
    ])
    await act(() => queryClient.invalidateQueries({ queryKey: ['review-preparation'] }))
    expect(await within(shown).findByRole('button', { name: 'Retry now' })).toBeVisible()
    expect(within(shown).getAllByRole('listitem')).toHaveLength(2)
  })

  it('states each library and source once with its reason, count, timing and remedy', async () => {
    freezeNoon()
    const today = new Date(2026, 9, 23, 13, 30)
    const tomorrow = new Date(2026, 9, 24, 9, 0)
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () =>
        throttled([
          entry({ next_retry_at: seconds(today), remedy: 'add_api_key' }),
          entry({
            adapter: 'hardcover',
            state: 'dormant',
            reasons: ['authentication'],
            deferred: 1,
            remedy: 'check_api_key',
          }),
          entry({
            library: 'Synthetic audiobooks with a long library name',
            adapter: 'open_library',
            state: 'exhausted',
            reasons: ['transient'],
            deferred: 10_000,
          }),
          entry({
            library: 'Second shelf',
            reasons: ['quota_exhausted'],
            deferred: 3,
            next_retry_at: seconds(tomorrow),
          }),
          entry({ adapter: 'itunes_search', state: 'checking', reasons: ['rate_limited'] }),
          entry({ adapter: 'audnexus', reasons: [], next_retry_at: seconds(noon) - 60 }),
          entry({ adapter: 'inventaire', reasons: ['configuration'], deferred: 2 }),
          // Routine waits: automatic retries run and nothing needs the owner yet.
          entry({ adapter: 'audible_catalog', notice_at: null }),
          entry({ library: 'Second shelf', adapter: 'hardcover', notice_at: seconds(noon) + 1 }),
        ]),
      ),
    }
    renderRoute('/library?lens=all', http)
    const items = await within(await notice()).findAllByRole('listitem')
    expect(within(await notice()).getByText(/Audible/u)).toBeVisible()
    expect(within(await notice()).getByText(/Hardcover · Second shelf/u)).toBeVisible()
    const day = new Intl.DateTimeFormat(undefined, {
      weekday: 'short',
      day: 'numeric',
      month: 'short',
    }).format(tomorrow)
    expect(
      items
        .filter((item) => item.classList.contains('needs-you'))
        .map(
          (item) =>
            `${item.querySelector('strong')?.textContent ?? ''}: ${item.querySelector('span')?.textContent ?? ''}`,
        ),
    ).toEqual([
      `Google Books · Synthetic ebooks: Limiting requests. 214 lookups waiting. Next automatic retry ${clock(today)}.`,
      'Hardcover · Synthetic ebooks: Refused the API key. 1 lookup waiting. Retried once the source answers another lookup. Otherwise fix the source, then retry.',
      `Open Library · Synthetic audiobooks with a long library name: Did not answer. ${(10_000).toLocaleString()} lookups waiting. No automatic retry remains.`,
      `Google Books · Second shelf: Request quota used up. 3 lookups waiting. Next automatic retry ${day}, ${clock(tomorrow)}.`,
      'iTunes · Synthetic ebooks: Limiting requests. 214 lookups waiting. Retrying now.',
      'Audnexus · Synthetic ebooks: 214 lookups waiting. Retry due now.',
      'Inventaire · Synthetic ebooks: Settings need checking. 2 lookups waiting. Retry due now.',
    ])
    // Only the first two entries carry a remedy, each one link to Metadata sources.
    expect(
      items
        .filter((item) => item.classList.contains('needs-you'))
        .map((item) =>
          within(item)
            .queryAllByRole('link')
            .map((link) => [link.textContent, link.getAttribute('href')]),
        ),
    ).toEqual([
      [['Add a Google Books API key', '/settings?group=providers']],
      [['Check the source\u2019s API key', '/settings?group=providers']],
      [],
      [],
      [],
      [],
      [],
    ])
    expect(screen.getByRole('button', { name: 'Retry now' })).toBeVisible()
  })

  it.each([
    [
      'managed_by_file',
      'To retry, raise provider_recovery_generation by one in /data/config.json and restart Mechanical Librarian.',
    ],
    ['unavailable', null],
  ] as const)('offers no Retry now when retry is %s', async (retry, instruction) => {
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => throttled([entry()], retry)),
    }
    renderRoute('/library?lens=all', http)
    const region = await notice()
    await within(region).findByRole('listitem')
    expect(within(region).queryByRole('button')).toBeNull()
    if (instruction) expect(within(region).getByText(instruction)).toBeVisible()
    else expect(region.querySelector('.provider-throttle-file')).toBeNull()
  })

  it('omits an empty cue and opens sources when the first entry arrives', async () => {
    let current: PreparationView = { ...throttled([]), provider_throttling: null }
    const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => current) }
    const { queryClient } = renderRoute('/library?lens=all', http)
    await waitFor(() => expect(http.getPreparation).toHaveBeenCalled())
    expect(screen.queryByRole('button', { name: /View source details/ })).toBeNull()
    current = throttled([])
    await act(() => queryClient.invalidateQueries({ queryKey: ['review-preparation'] }))
    expect(screen.queryByRole('button', { name: /View source details/ })).toBeNull()
    current = throttled([entry()])
    await act(() => queryClient.invalidateQueries({ queryKey: ['review-preparation'] }))
    const cue = await screen.findByRole('button', { name: /214 lookups delayed/ })
    expect(await notice()).toBeVisible()
    await waitFor(() =>
      expect(screen.getByRole('heading', { name: 'Source lookups' })).toHaveFocus(),
    )
    fireEvent.keyDown(screen.getByRole('heading', { name: 'Source lookups' }), { key: 'Escape' })
    expect(cue).toHaveFocus()
  })

  it('re-renders a passed wait as due without another preparation read, on one timer (#1282 R3 F1)', async () => {
    const real = { setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout }
    vi.useFakeTimers({
      toFake: ['Date', 'setTimeout', 'clearTimeout'],
      now: noon,
      shouldAdvanceTime: true,
    })
    // Recorded by hand: the configured mock restoration would reinstate a
    // spied fake timer for every later test.
    const fake = { setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout }
    const scheduled: (readonly [number, unknown])[] = []
    const cleared: unknown[] = []
    globalThis.setTimeout = ((...args: Parameters<typeof setTimeout>) => {
      const id = fake.setTimeout(...args)
      scheduled.push([args[1] ?? 0, id])
      return id
    }) as typeof setTimeout
    globalThis.clearTimeout = (id: Parameters<typeof clearTimeout>[0]) => {
      cleared.push(id)
      fake.clearTimeout(id)
    }
    onTestFinished(() => {
      vi.useRealTimers()
      Object.assign(globalThis, real)
    })
    // A wait ahead reads as its clock time, never relative, so it stays true
    // while the page is open (#1286); each item names its own wait.
    const soon = new Date(noon.getTime() + 90_000)
    const later = new Date(noon.getTime() + 600_000)
    let current = throttled([
      entry({ next_retry_at: seconds(soon) }),
      entry({ adapter: 'inventaire', next_retry_at: seconds(later) }),
    ])
    const http: ReviewHttp = { ...createHttp(), getPreparation: vi.fn(async () => current) }
    const { queryClient } = renderRoute('/library?lens=all', http)
    const items = await within(await notice()).findAllByRole('listitem')
    expect(items[0]).toHaveTextContent(`Next automatic retry ${clock(soon)}.`)
    expect(items[1]).toHaveTextContent(`Next automatic retry ${clock(later)}.`)
    // One timer, to the earliest wait still ahead; the query cache's own
    // five-minute collection timers are the only other long ones.
    const timers = () => scheduled.filter(([delay]) => delay > 60_000 && delay !== 300_000)
    expect(timers().map(([delay]) => delay > 80_000 && delay <= 90_000)).toEqual([true])
    const reads = vi.mocked(http.getPreparation).mock.calls.length
    await act(() => vi.advanceTimersByTimeAsync(91_000))
    expect(items[0]).toHaveTextContent('214 lookups waiting. Retry due now.')
    expect(items[1]).toHaveTextContent(`Next automatic retry ${clock(later)}.`)
    expect(vi.mocked(http.getPreparation).mock.calls.length).toBe(reads)
    // The next timer runs to the next wait; a change replaces it.
    const [, second] = timers().at(-1) ?? []
    current = throttled([entry({ adapter: 'inventaire', next_retry_at: seconds(later) + 600 })])
    await act(() => queryClient.invalidateQueries({ queryKey: ['review-preparation'] }))
    await waitFor(() => expect(cleared).toContain(second))
    const [, third] = timers().at(-1) ?? []
    expect(third).not.toBe(second)
    cleanup()
    expect(cleared).toContain(third)
  })

  it('keeps routine waits out of the notice and raises a day-long wait on time without a read (#1494)', async () => {
    const real = { setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout }
    vi.useFakeTimers({
      toFake: ['Date', 'setTimeout', 'clearTimeout'],
      now: noon,
      shouldAdvanceTime: true,
    })
    onTestFinished(() => {
      vi.useRealTimers()
      Object.assign(globalThis, real)
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => ({
        ...throttled([
          entry({ notice_at: null }),
          entry({ adapter: 'inventaire', notice_at: seconds(noon) + 90 }),
        ]),
        libraries: [
          {
            scan_id: null,
            connection: 'primary',
            library: 'Synthetic ebooks',
            library_id: 'library-1',
            state: 'completed' as const,
            checked: 4,
            total: 4,
            ready: 4,
            blocked: 0,
            recorded: 0,
            not_matched: 0,
            rescan_requested: false,
            discovery_failure: null,
            next_scan_at: null,
            stages: [],
          },
        ],
      })),
    }
    renderRoute('/library?lens=all', http)
    // Routine: no notice region, and the masthead icon carries the wait.
    const icon = await screen.findByRole('button', {
      name: 'Preparation idle. Source lookups are waiting to retry.',
    })
    expect(screen.queryByRole('region', { name: 'Source lookups waiting to retry' })).toBeNull()
    const reads = vi.mocked(http.getPreparation).mock.calls.length
    await act(() => vi.advanceTimersByTimeAsync(91_000))
    const items = await within(await notice()).findAllByRole('listitem')
    expect(items.map((item) => item.querySelector('strong')?.textContent)).toEqual([
      'Inventaire · Synthetic ebooks',
      'Google Books · Synthetic ebooks',
    ])
    expect(icon).toHaveAccessibleName(
      'Preparation idle. A source needs you. Source lookups are waiting to retry.',
    )
    expect(vi.mocked(http.getPreparation).mock.calls.length).toBe(reads)
  })

  it('says what Retry now did in the notice it was pressed in, once the raised generation arrives (#1494)', async () => {
    const user = userEvent.setup()
    let current = throttled([entry({ remedy: 'add_api_key' })])
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => current),
      retryProviderRecovery: vi.fn(async () => settingsView()),
    }
    const { queryClient } = renderRoute('/library?lens=all', http)
    const region = await notice()
    const status = within(region).getByRole('status')
    current = {
      ...throttled([entry({ remedy: 'add_api_key', state: 'checking' })]),
      provider_throttling: {
        generation: 5,
        retry: 'available',
        entries: [entry({ remedy: 'add_api_key', state: 'checking' })],
        answered: [],
      },
    }
    await user.click(within(region).getByRole('button', { name: 'Retry now' }))
    await waitFor(() => expect(status).toHaveTextContent('Every waiting lookup is retrying now.'))
    // Pending is not done: no tick (#1494).
    expect(status).not.toHaveAttribute('data-outcome')
    current = {
      ...throttled([]),
      provider_throttling: {
        generation: 5,
        retry: 'available',
        entries: [],
        answered: [{ library: entry().library, adapter: entry().adapter }],
      },
    }
    await act(() => queryClient.invalidateQueries({ queryKey: ['review-preparation'] }))
    await waitFor(() =>
      expect(status).toHaveTextContent('Retried. Every waiting lookup got an answer.'),
    )
    expect(status).toHaveAttribute('data-outcome', 'recovered')
    // The notice emptied, but its status line is the same mounted region.
    expect(container()?.querySelector('[role="status"]')).toBe(status)
  })

  it('marks no outcome that says Retry now did not work (#1494)', async () => {
    const user = userEvent.setup()
    let current = throttled([entry({ remedy: 'add_api_key' })])
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => current),
      retryProviderRecovery: vi.fn(async () => settingsView()),
    }
    renderRoute('/library?lens=all', http)
    const region = await notice()
    const status = within(region).getByRole('status')
    current = {
      ...throttled([entry({ remedy: 'add_api_key' })]),
      provider_throttling: {
        generation: 5,
        retry: 'available',
        entries: [entry({ remedy: 'add_api_key' })],
        answered: [],
      },
    }
    await user.click(within(region).getByRole('button', { name: 'Retry now' }))
    await waitFor(() => expect(status).toHaveTextContent(/^Retried\. .+ again\.$/))
    expect(status).not.toHaveAttribute('data-outcome')
  })

  it('hands the Retry now settings to the Settings cache from Library (#1282 R3 F2)', async () => {
    const user = userEvent.setup()
    const saved = settingsView()
    const raised = {
      ...saved,
      document: { ...saved.document, revision: 9, provider_recovery_generation: 5 },
    }
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => throttled([entry()])),
      retryProviderRecovery: vi.fn(async () => raised),
    }
    const { queryClient } = renderRoute('/library?lens=all', http)
    await user.click(await within(await notice()).findByRole('button', { name: 'Retry now' }))
    await waitFor(() => expect(queryClient.getQueryData(['settings'])).toEqual(raised))
  })

  it('answers Retry now beside its control, success and refusal marked apart (#1282 R3 F6)', async () => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => throttled([entry()])),
      retryProviderRecovery: vi
        .fn<ReviewHttp['retryProviderRecovery']>()
        .mockResolvedValueOnce(settingsView())
        .mockRejectedValueOnce(new ApiError(409, 'provider_recovery_stale')),
    }
    renderRoute('/library?lens=all', http)
    const region = await notice()
    const button = await within(region).findByRole('button', { name: 'Retry now' })
    const status = within(region).getByRole('status')
    const alert = within(region).getByRole('alert')
    // Both are mounted, empty, in the Retry now block and after the control.
    const block = button.closest('.source-lookups')
    for (const outcome of [status, alert]) {
      expect(outcome).toBeEmptyDOMElement()
      expect(outcome.closest('.source-lookups')).toBe(block)
      expect(
        button.compareDocumentPosition(outcome) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy()
    }
    expect(within(region).getByRole('list').compareDocumentPosition(status)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    )
    await user.click(button)
    await waitFor(() => expect(status).toHaveTextContent('Every waiting lookup is retrying now.'))
    expect(status).toHaveClass('source-lookups-outcome')
    await user.click(button)
    await waitFor(() => expect(alert).toHaveTextContent('Retry now was already pressed elsewhere.'))
    expect(alert).toHaveClass('source-lookups-outcome')
    expect(status).toBeEmptyDOMElement()
  })

  it('sends one Retry now per press while pending and announces success in the mounted region', async () => {
    const user = userEvent.setup()
    let release: (value: ReturnType<typeof settingsView>) => void = () => undefined
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => throttled([entry()])),
      retryProviderRecovery: vi.fn(
        () =>
          new Promise<ReturnType<typeof settingsView>>((resolve) => {
            release = resolve
          }),
      ),
    }
    renderRoute('/library?lens=all', http)
    const region = await notice()
    const status = await within(region).findByRole('status')
    const button = await within(region).findByRole('button', { name: 'Retry now' })
    await user.click(button)
    expect(button).toHaveAttribute('aria-disabled', 'true')
    expect(button).toHaveAttribute('aria-busy', 'true')
    expect(button).toHaveTextContent('Retrying…')
    await user.click(button)
    await user.keyboard('{Enter}')
    expect(http.retryProviderRecovery).toHaveBeenCalledOnce()
    expect(http.retryProviderRecovery).toHaveBeenCalledWith(4)
    const reads = vi.mocked(http.getPreparation).mock.calls.length
    await act(async () => release(settingsView()))
    await waitFor(() => expect(status).toHaveTextContent('Every waiting lookup is retrying now.'))
    expect(within(region).getByRole('status')).toBe(status)
    await waitFor(() =>
      expect(vi.mocked(http.getPreparation).mock.calls.length).toBeGreaterThan(reads),
    )
    expect(button).not.toHaveAttribute('aria-disabled')
    expect(button).toHaveFocus()
  })

  it.each([
    [new ApiError(409, 'provider_recovery_stale'), 'Retry now was already pressed elsewhere.'],
    [
      new ApiError(409, 'settings_managed_by_file'),
      'To retry, raise provider_recovery_generation by one in /data/config.json and restart Mechanical Librarian.',
    ],
    [
      new ApiError(409, 'settings_stale'),
      'Settings changed elsewhere. Check the notice, then press Retry now again.',
    ],
    [
      new ApiError(503, 'settings_unavailable'),
      'No answer came back. Check whether the lookups are retrying before pressing Retry now again.',
    ],
    [
      // A 2xx the decoder refused (#1689).
      new UncertainMutationError({
        operation: 'POST /api/v1/provider-recovery/retry',
        responseStatus: 200,
        at: '/secrets',
        reason: 'required',
      }),
      'No answer came back. Check whether the lookups are retrying before pressing Retry now again.',
    ],
  ])('alerts a refused Retry now (%s) and refreshes the notice', async (error, copy) => {
    const user = userEvent.setup()
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => throttled([entry()])),
      retryProviderRecovery: vi.fn(async () => {
        throw error
      }),
    }
    renderRoute('/library?lens=all', http)
    const region = await notice()
    const alert = await within(region).findByRole('alert')
    const reads = () => vi.mocked(http.getPreparation).mock.calls.length
    await waitFor(() => expect(reads()).toBeGreaterThan(0))
    const before = reads()
    await user.click(await within(region).findByRole('button', { name: 'Retry now' }))
    await waitFor(() => expect(alert).toHaveTextContent(copy))
    expect(within(region).getByRole('status')).toBeEmptyDOMElement()
    await waitFor(() => expect(reads()).toBeGreaterThan(before))
  })

  it('moves focus to the route, never the body, when the notice empties under the pressed control', async () => {
    const user = userEvent.setup()
    let current = throttled([entry()])
    const http: ReviewHttp = {
      ...createHttp(),
      getPreparation: vi.fn(async () => current),
      retryProviderRecovery: vi.fn(async () => {
        current = throttled([])
        return settingsView()
      }),
    }
    renderRoute('/library?lens=all', http)
    const region = await notice()
    const button = await within(region).findByRole('button', { name: 'Retry now' })
    await user.click(button)
    await waitFor(() => expect(within(region).queryByRole('button')).toBeNull())
    expect(document.activeElement).not.toBe(document.body)
    expect(within(region).getByRole('status')).toHaveFocus()
    await user.keyboard('{Escape}')
    expect(screen.getByRole('button', { name: 'Preparation idle' })).toHaveFocus()
    expect(within(region).getByRole('status')).toHaveTextContent(
      'Every waiting lookup is retrying now.',
    )
  })
})

describe('Library counts, search scope and grouped Attention (#1284)', () => {
  const counted = (attention: number, all: number): LibraryView => ({
    ...library,
    counts: {
      attention,
      all,
      clear: all - attention,
      notMatched: 0,
      failed: 0,
      flagged: 0,
      new: 0,
    },
  })
  const badge = () => document.querySelector('.attention-toggle strong')
  const worksStatus = () => document.querySelector('.library-works-heading [role="status"]')
  // What the status shows, without the lens words it gives screen readers only.
  const shownStatus = () =>
    [...(worksStatus()?.childNodes ?? [])]
      .filter((node) => !(node instanceof Element && node.classList.contains('sr-only')))
      .map((node) => node.textContent)
      .join('')
  const railItem = (
    id: string,
    destination: TargetDestination,
    title: string,
    workAttentionCount: number,
  ) => ({
    id,
    destination,
    title,
    authors: ['Synthetic Writer'],
    library: 'Books',
    mediaKind: 'epub' as const,
    notices: [],
    provenance: [],
    workAttentionCount,
  })
  const writesOff = () =>
    activity({
      configured_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [
            { consented: false, destination: 'title' as const, prepared: 2, state: 'allowed' },
          ],
        },
      ],
      waiting: {
        applying: 0,
        awaiting_permission: 2,
        awaiting_preparation: 0,
        held_for_recovery: 0,
        retrying: 0,
        scheduled: 0,
      },
    })

  it('groups both numbers of a searched Attention count above 999 (#1335)', async () => {
    const http = createHttp()
    http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(async () => counted(1100, 2026))
    renderRoute('/library?lens=needs_attention&attention=open&q=needle', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    expect(
      await within(rail).findByText('Matching: 1,100 of 1,100 works needing you'),
    ).toBeVisible()
    await waitFor(() =>
      expect(worksStatus()).toHaveTextContent(/^Found 1,100 of 1,100 works needing you$/u),
    )
  })

  it('V1: a search narrows only the list and the rail, never the badge or its denominators', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(async (search) =>
      search.q ? counted(1, 1) : counted(3, 5),
    )
    const { router } = renderRoute('/library?lens=needs_attention&attention=open', http)
    await waitFor(() => expect(worksStatus()).toHaveTextContent(/^5 works$/u))
    expect(badge()).toHaveTextContent(/^3 works$/u)
    expect(screen.getByRole('button', { name: 'Attention 3 works' })).toBeVisible()
    const rail = screen.getByRole('complementary', { name: 'Attention queue' })
    expect(within(rail).getByText('3 works need you')).toBeVisible()
    // Opening the rail moves focus to its heading; type only once it has settled there.
    await waitFor(() =>
      expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus(),
    )

    await user.type(screen.getByRole('searchbox'), 'needle')
    await waitFor(() => expect(router.state.location.search.q).toBe('needle'))
    await waitFor(() =>
      expect(worksStatus()).toHaveTextContent(/^Found 1 of 3 works needing you$/u),
    )
    expect(shownStatus()).toBe('Found 1 of 3 works')
    expect(badge()).toHaveTextContent(/^3 works$/u)
    expect(
      within(screen.getByRole('complementary', { name: 'Attention queue' })).getByText(
        'Matching: 1 of 3 works needing you',
      ),
    ).toBeVisible()

    await user.clear(screen.getByRole('searchbox'))
    await waitFor(() => expect(router.state.location.search.q).toBeUndefined())
    await waitFor(() => expect(worksStatus()).toHaveTextContent(/^5 works$/u))
    expect(badge()).toHaveTextContent(/^3 works$/u)
    // The summary is the unsearched lens=all read, read once and never with q.
    const summaryCalls = vi
      .mocked(http.getLibrary)
      .mock.calls.filter(([search]) => search.lens === 'all')
    expect(summaryCalls.map(([search]) => search)).toEqual([{ lens: 'all' }])
  })

  it.each([
    ['all', 'Found 4 of 10 works', 'Found 4 of 10 works'],
    ['needs_attention', 'Found 1 of 3 works', 'Found 1 of 3 works needing you'],
    ['no_attention_needed', 'Found 2 of 5 works', 'Found 2 of 5 works settled'],
    ['not_matched', 'Found 1 of 2 works', 'Found 1 of 2 works not matched'],
  ] as const)(
    'a search under the %s lens counts that lens and names it to screen readers (#1425)',
    async (lens, shown, announced) => {
      const http = createHttp()
      http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(async (search) => ({
        ...library,
        lens: search.lens,
        counts: search.q
          ? { attention: 1, all: 4, clear: 2, notMatched: 1, failed: 0, flagged: 0, new: 0 }
          : { attention: 3, all: 10, clear: 5, notMatched: 2, failed: 0, flagged: 0, new: 0 },
      }))
      renderRoute(`/library?lens=${lens}&q=needle`, http)
      await waitFor(() =>
        expect(worksStatus()).toHaveTextContent(new RegExp(`^${announced}$`, 'u')),
      )
      expect(shownStatus()).toBe(shown)
    },
  )

  it('a lens search without the library summary still names its lens (#1425)', async () => {
    const http = createHttp()
    http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(async (search) =>
      search.q ? counted(1, 4) : Promise.reject(new Error('synthetic summary failure')),
    )
    renderRoute('/library?lens=needs_attention&q=needle', http)
    await waitFor(() => expect(worksStatus()).toHaveTextContent(/^Found 1 work needing you$/u))
    expect(shownStatus()).toBe('Found 1 work')
  })

  it('V1: singular forms name one work', async () => {
    const http = createHttp()
    http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(async () => counted(1, 1))
    renderRoute('/library?lens=all&attention=open', http)
    await waitFor(() => expect(worksStatus()).toHaveTextContent(/^1 work$/u))
    expect(badge()).toHaveTextContent(/^1 work$/u)
    expect(screen.getByText('1 work needs you')).toBeVisible()
  })

  it('V2: Attention lists each work once with its fields as rows, and Load more continues a work', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const workA = railItem('case-1', 'title', 'Work A', 2)
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) =>
      cursor === 'attention-page-2'
        ? {
            total: 5,
            items: [
              railItem('case-2', 'authors', 'Work B', 2),
              railItem('case-3', 'title', 'Work C', 1),
            ],
          }
        : {
            total: 5,
            items: [
              workA,
              { ...workA, destination: 'description' as const },
              railItem('case-2', 'title', 'Work B', 2),
            ],
            nextCursor: 'attention-page-2',
          },
    )
    renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    await waitFor(() => expect(rail.querySelectorAll('.attention-work-group')).toHaveLength(2))
    const groups = [...rail.querySelectorAll<HTMLElement>('.attention-work-group')]
    expect(rail.querySelectorAll('button.attention-queue-item')).toHaveLength(3)
    expect(within(rail).getAllByText('Work A')).toHaveLength(1)
    expect(within(rail).getAllByText('Synthetic Writer')).toHaveLength(2)
    expect(groups.map((group) => group.querySelector('.attention-position')?.textContent)).toEqual([
      '1',
      '2',
    ])
    expect(
      groups.map((group) => group.querySelector('.attention-work-count')?.textContent),
    ).toEqual(['2 fields', '2 fields'])
    const rows = within(groups[0] ?? rail).getAllByRole('button')
    expect(rows.map((row) => row.querySelector('.attention-queue-copy b')?.textContent)).toEqual([
      'Title · Needs you',
      'Description · Needs you',
    ])
    // Each row's name says which work it belongs to, so the same field in two
    // works is told apart in a screen reader's list of buttons (#1361).
    expect(rows.map((row) => row.getAttribute('aria-describedby'))).toEqual([null, null])
    expect(rows).toHaveLength(2)
    expect(rows[0]).toHaveAccessibleName('Title · Needs you, Work A')
    expect(rows[1]).toHaveAccessibleName('Description · Needs you, Work A')

    await user.click(screen.getByRole('button', { name: 'Load more attention' }))
    await waitFor(() => expect(rail.querySelectorAll('.attention-work-group')).toHaveLength(3))
    const workB = within(rail).getAllByRole('button', { name: /, Work B$/u })
    expect(workB.map((row) => row.querySelector('b')?.textContent)).toEqual([
      'Title · Needs you',
      'Authors · Needs you',
    ])
    expect(workB[0]?.closest('.attention-work-group')).toBe(
      workB[1]?.closest('.attention-work-group'),
    )
    expect(within(rail).getAllByText('Work B')).toHaveLength(1)
    expect(rail.querySelectorAll('button.attention-queue-item')).toHaveLength(5)
  })

  it('M2: Load more moves focus to the first row it added, even inside an existing work', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let release: () => void = () => undefined
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) =>
      cursor === 'attention-page-2'
        ? new Promise((resolve) => {
            release = () => {
              resolve({
                total: 3,
                items: [
                  railItem('case-2', 'authors', 'Work B', 2),
                  railItem('case-3', 'title', 'Work C', 1),
                ],
              })
            }
          })
        : {
            total: 3,
            items: [
              railItem('case-1', 'title', 'Work A', 1),
              railItem('case-2', 'title', 'Work B', 2),
            ],
            nextCursor: 'attention-page-2',
          },
    )
    renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    const more = await within(rail).findByRole('button', { name: 'Load more attention' })
    // Opening the rail focuses its heading a frame later; the owner reaches Load more after that.
    await waitFor(() =>
      expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus(),
    )
    more.focus()
    await user.keyboard('{Enter}')
    // While the page loads the control keeps focus, and a second press is ignored.
    await waitFor(() => expect(more).toHaveAttribute('aria-disabled', 'true'))
    expect(more).toHaveFocus()
    await user.keyboard('{Enter}')
    release()
    const added = await within(rail).findByRole('button', { name: /^Authors/u })
    await waitFor(() => expect(added).toHaveFocus())
    expect(added).toHaveAccessibleName('Authors · Needs you, Work B')
    expect(
      vi
        .mocked(http.getAttention)
        .mock.calls.filter(([read]) => read.cursor === 'attention-page-2'),
    ).toHaveLength(1)
    await user.tab()
    expect(document.activeElement).not.toBe(document.body)
    expect(document.activeElement).toBe(
      within(rail).getByRole('button', { name: 'Title · Needs you, Work C' }),
    )
  })

  it('CR-b: Load more still loads the next page when each page lands at once', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const page = (name: string, nextCursor?: string) => ({
      total: 3,
      items: [railItem(`case-${name}`, 'title' as const, `Work ${name}`, 1)],
      ...(nextCursor ? { nextCursor } : {}),
    })
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(({ cursor }) =>
      Promise.resolve(
        cursor === 'attention-page-3'
          ? page('C')
          : cursor === 'attention-page-2'
            ? page('B', 'attention-page-3')
            : page('A', 'attention-page-2'),
      ),
    )
    renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    await waitFor(() =>
      expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus(),
    )
    await user.click(await within(rail).findByRole('button', { name: 'Load more attention' }))
    await within(rail).findByRole('button', { name: 'Title · Needs you, Work B' })
    await user.click(within(rail).getByRole('button', { name: 'Load more attention' }))
    await within(rail).findByRole('button', { name: 'Title · Needs you, Work C' })
    expect(vi.mocked(http.getAttention).mock.calls.map(([read]) => read.cursor)).toEqual([
      undefined,
      'attention-page-2',
      'attention-page-3',
    ])
  })

  it('CR-d: Load more still loads the next page after a refetch cancels it', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let secondPages = 0
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) => {
      if (cursor !== 'attention-page-2')
        return {
          total: 2,
          items: [railItem('case-1', 'title', 'Work A', 1)],
          nextCursor: 'attention-page-2',
        }
      secondPages += 1
      // The first request for page 2 is still loading when the refetch cancels it.
      if (secondPages === 1) return new Promise(() => undefined)
      return { total: 2, items: [railItem('case-2', 'title', 'Work B', 1)] }
    })
    const { queryClient } = renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    await waitFor(() =>
      expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus(),
    )
    const more = within(rail).getByRole('button', { name: 'Load more attention' })
    await user.click(more)
    await waitFor(() => expect(more).toHaveAttribute('aria-disabled', 'true'))
    await queryClient.invalidateQueries({ queryKey: ['attention'] })
    await waitFor(() => expect(more).not.toHaveAttribute('aria-disabled'))
    await user.click(more)
    await within(rail).findByRole('button', { name: 'Title · Needs you, Work B' })
    expect(secondPages).toBe(2)
  })

  it('CR-a: Load more leaves focus in the search field the owner moved to', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    let release: () => void = () => undefined
    http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) =>
      cursor === 'attention-page-2'
        ? new Promise((resolve) => {
            release = () => {
              resolve({ total: 2, items: [railItem('case-2', 'title', 'Work B', 1)] })
            }
          })
        : {
            total: 2,
            items: [railItem('case-1', 'title', 'Work A', 1)],
            nextCursor: 'attention-page-2',
          },
    )
    renderRoute('/library?lens=all&attention=open', http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    await waitFor(() =>
      expect(within(rail).getByRole('heading', { name: 'Attention' })).toHaveFocus(),
    )
    await user.click(within(rail).getByRole('button', { name: 'Load more attention' }))
    const search = screen.getByRole('searchbox')
    await user.click(search)
    await user.keyboard('Work')
    release()
    await within(rail).findByRole('button', { name: 'Title · Needs you, Work B' })
    expect(search).toHaveFocus()
  })

  it.each([
    ['with a later page', true, 'Work 1 of 2 loaded'],
    ['fully loaded', false, 'Work 1 of 2'],
  ] as const)(
    'V2: shows no Queue position for a selected work %s',
    async (_name, more, position) => {
      const user = userEvent.setup()
      const http = createHttp()
      http.getAttention = vi.fn<ReviewHttp['getAttention']>(async () => ({
        total: 2,
        items: [railItem('case-1', 'title', 'A Book', 1), railItem('case-2', 'title', 'Work B', 1)],
        ...(more ? { nextCursor: 'attention-page-2' } : {}),
      }))
      renderRoute('/library?lens=all&attention=open', http)
      await user.click(await screen.findByRole('button', { name: /^Title · .*, A Book$/u }))
      await screen.findByRole('heading', { level: 2, name: 'A Book' })
      expect(screen.queryByText('Queue position')).toBeNull()
      expect(screen.queryByText(position)).toBeNull()
      await user.click(screen.getByRole('button', { name: /^Attention/u }))
      expect(await screen.findByRole('button', { name: /^Title · .*, A Book$/u })).toHaveAttribute(
        'aria-current',
        'true',
      )
      expect(screen.getByRole('button', { name: 'Title · Needs you, Work B' })).toHaveAttribute(
        'aria-current',
        'false',
      )
    },
  )

  it('V3: no count reads zero before its source resolves', async () => {
    let release: ((value: LibraryView) => void) | undefined
    const view = writesOff()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivityConsent: vi.fn(async () => consentOf(view)),
      getLibrary: vi.fn(
        () =>
          new Promise<LibraryView>((resolve) => {
            release = resolve
          }),
      ),
    }
    renderRoute('/library?lens=all&attention=open', http)
    expect(
      await screen.findByRole('heading', { name: 'Counting works in Library… Writes are off' }),
    ).toBeVisible()
    expect(badge()).toHaveTextContent(/^…$/u)
    expect(worksStatus()).toHaveTextContent(/^Loading count…$/u)
    expect(screen.getByText('Counting works…')).toBeVisible()
    expect(document.body.textContent).not.toMatch(/\b0 works?\b/u)
    await act(async () => release?.(counted(2, 5)))
    expect(
      await screen.findByRole('heading', { name: '5 works are in Library. Writes are off' }),
    ).toBeVisible()
    expect(badge()).toHaveTextContent(/^2 works$/u)
  })

  it('V3: a failed summary omits its figure rather than printing zero', async () => {
    const view = writesOff()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivityConsent: vi.fn(async () => consentOf(view)),
      getLibrary: vi.fn(async () => Promise.reject(new Error('synthetic library failure'))),
    }
    renderRoute('/library?lens=all', http)
    expect(await screen.findByRole('heading', { name: 'Writes are off' })).toBeVisible()
    expect(screen.getByRole('button', { name: 'Attention' })).toBeVisible()
    expect(badge()).toBeNull()
    expect(worksStatus()).toHaveTextContent(/^Count unavailable$/u)
  })

  it('states a lapse in the write notice even with nothing prepared (#1370)', async () => {
    const lapsed = activity({
      configured_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [
            { consented: false, destination: 'title' as const, prepared: 0, state: 'allowed' },
          ],
        },
      ],
      lapsed_consents: [
        { connection: 'primary', library: 'fiction', reason: 'library_unresolved' },
      ],
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivityConsent: vi.fn(async () => consentOf(lapsed)),
      getLibrary: vi.fn(async () => counted(0, 5)),
      // The lapse names the library as Settings does, not by its slug.
      getSettings: vi.fn(async () => ({
        ...settingsView(),
        document: {
          ...settingsView().document,
          libraries: settingsView().document.libraries.map((library) => ({
            ...library,
            name: 'fiction',
            display_name: 'Fiction Shelf',
          })),
        },
      })),
    }
    renderRoute('/library?lens=all', http)

    const heading = await screen.findByRole('heading', {
      name: '5 works are in Library. Writes are off',
    })
    await waitFor(() =>
      expect(heading.closest('.cm-library-handoff')).toHaveTextContent(
        'Write permission for Fiction Shelf lapsed because the active policy does not cover that library.',
      ),
    )
    expect(screen.getByRole('link', { name: 'Review write permissions' })).toBeVisible()
  })

  it.each([false, true])(
    'states a lapse beside kept permission with an empty queue (paused: %s, #1370)',
    async (paused) => {
      const view = activity({
        paused,
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        configured_libraries: ['fiction', 'history'].map((library) => ({
          connection: 'primary',
          library,
          prepared: null,
        })),
        capabilities: ['fiction', 'history'].map((library) => ({
          connection: 'primary',
          library,
          state: 'allowed',
          destinations: [
            {
              consented: library === 'fiction',
              destination: 'title' as const,
              prepared: 0,
              state: 'allowed',
            },
          ],
        })),
        lapsed_consents: [{ connection: 'primary', library: 'history', reason: 'policy_changed' }],
      })
      const http: ReviewHttp = {
        ...createHttp(),
        getActivityConsent: vi.fn(async () => consentOf(view)),
        getLibrary: vi.fn(async () => counted(0, 5)),
      }
      renderRoute('/library?lens=all', http)

      // Writes are enabled only for the library that kept permission (#1370).
      const heading = await screen.findByRole('heading', {
        name: `5 works are in Library. Writes are ${paused ? 'paused' : 'on'} for fiction`,
      })
      expect(heading.closest('.cm-library-handoff')).not.toHaveTextContent(
        '0 prepared changes wait',
      )
      expect(heading).not.toHaveTextContent(paused ? 'Writes are on' : 'Writes are paused')
      expect(heading.closest('.cm-library-handoff')).toHaveTextContent(
        'Write permission for history lapsed because it was given under a policy that is no longer active.',
      )
      expect(screen.getByRole('link', { name: 'Review write permissions' })).toBeVisible()
    },
  )

  it.each([
    [
      true,
      '5 works are in Library. Writes are paused',
      '2 prepared changes wait until you resume writes.',
      'Writes paused',
    ],
    [
      false,
      '5 works are in Library. Writes are on',
      '2 prepared changes are ready to write.',
      'Writes on',
    ],
  ])(
    'says prepared changes wait for Resume writes only while paused (paused: %s, #2260)',
    async (paused, title, line, button) => {
      const view = activity({
        paused,
        configured_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        enabled_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        capabilities: [
          {
            connection: 'primary',
            library: 'fiction',
            state: 'allowed',
            destinations: [
              { consented: true, destination: 'title' as const, prepared: 2, state: 'allowed' },
            ],
          },
        ],
        waiting: {
          applying: 0,
          awaiting_permission: 0,
          awaiting_preparation: 0,
          held_for_recovery: 0,
          retrying: 0,
          scheduled: 2,
        },
      })
      const http: ReviewHttp = {
        ...createHttp(),
        getActivityConsent: vi.fn(async () => consentOf(view)),
        getLibrary: vi.fn(async () => counted(0, 5)),
      }
      renderRoute('/library?lens=all', http)

      const heading = await screen.findByRole('heading', { name: title })
      const notice = heading.closest<HTMLElement>('.cm-library-handoff')
      if (!notice) throw new Error('the heading renders inside the notice')
      expect(notice).toHaveTextContent(line)
      // The disabled button says what the heading says (#2260).
      expect(within(notice).getByRole('button', { name: button })).toBeDisabled()
      expect(
        within(notice).queryByRole('button', { name: paused ? 'Writes on' : 'Writes paused' }),
      ).toBeNull()
    },
  )

  it.each([
    [true, false],
    [false, false],
    [false, true],
  ])(
    'reads changes scheduled before a lapse as off while no library holds permission (paused: %s, held: %s, #1370)',
    async (paused, held) => {
      const view = activity({
        paused,
        configured_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
        enabled_libraries: held
          ? [{ connection: 'primary', library: 'fiction', prepared: null }]
          : [],
        capabilities: [
          {
            connection: 'primary',
            library: 'fiction',
            state: 'allowed',
            destinations: [
              { consented: held, destination: 'title' as const, prepared: 2, state: 'allowed' },
            ],
          },
        ],
        lapsed_consents: [{ connection: 'primary', library: 'fiction', reason: 'policy_changed' }],
        waiting: {
          applying: 0,
          awaiting_permission: 0,
          awaiting_preparation: 0,
          held_for_recovery: 0,
          retrying: 0,
          scheduled: 2,
        },
      })
      const http: ReviewHttp = {
        ...createHttp(),
        getActivityConsent: vi.fn(async () => consentOf(view)),
        getLibrary: vi.fn(async () => counted(0, 5)),
      }
      renderRoute('/library?lens=all', http)

      if (held) {
        // A library that still holds permission writes them (control).
        const heading = await screen.findByRole('heading', {
          name: '5 works are in Library. Writes are on for fiction',
        })
        const notice = heading.closest<HTMLElement>('.cm-library-handoff')
        if (!notice) throw new Error('the heading renders inside the notice')
        expect(within(notice).getByRole('button', { name: 'Writes on' })).toBeDisabled()
        return
      }
      const heading = await screen.findByRole('heading', {
        name: '5 works are in Library. Writes are off',
      })
      const notice = heading.closest<HTMLElement>('.cm-library-handoff')
      if (!notice) throw new Error('the heading renders inside the notice')
      expect(within(notice).getByRole('link', { name: 'Review write permissions' })).toBeVisible()
      expect(notice).not.toHaveTextContent('Writes are on')
      expect(notice).not.toHaveTextContent('ready to write')
      expect(within(notice).queryByRole('button')).toBeNull()
    },
  )

  it('reads a lapse beside a consented but suspended library as off, naming it held (#1286 L2)', async () => {
    const view = activity({
      configured_libraries: ['fiction', 'history'].map((library) => ({
        connection: 'primary',
        library,
        prepared: null,
      })),
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'not_ready',
          destinations: [
            {
              consented: true,
              destination: 'title' as const,
              prepared: 0,
              state: 'unexpected_effect_behavior',
            },
          ],
        },
        {
          connection: 'primary',
          library: 'history',
          state: 'allowed',
          destinations: [
            { consented: false, destination: 'title' as const, prepared: 0, state: 'allowed' },
          ],
        },
      ],
      lapsed_consents: [{ connection: 'primary', library: 'history', reason: 'policy_changed' }],
    })
    const http: ReviewHttp = {
      ...createHttp(),
      getActivityConsent: vi.fn(async () => consentOf(view)),
      getLibrary: vi.fn(async () => counted(0, 5)),
    }
    renderRoute('/library?lens=all', http)

    // Permission kept for a library whose every destination is suspended
    // writes nothing, so the lapse beside it does not read as writes enabled.
    const heading = await screen.findByRole('heading', {
      name: '5 works are in Library. Writes are off. Writes to fiction are held',
    })
    const notice = heading.closest('.cm-library-handoff')
    expect(notice).not.toHaveTextContent('Writes are on')
    expect(notice).toHaveTextContent(
      'Write permission for history lapsed because it was given under a policy that is no longer active.',
    )
  })

  it('announces a lapse once, by its Settings name (#1370)', async () => {
    const view = activity({
      configured_libraries: [{ connection: 'primary', library: 'fiction', prepared: null }],
      capabilities: [
        {
          connection: 'primary',
          library: 'fiction',
          state: 'allowed',
          destinations: [
            { consented: false, destination: 'title' as const, prepared: 0, state: 'allowed' },
          ],
        },
      ],
      lapsed_consents: [{ connection: 'primary', library: 'fiction', reason: 'policy_changed' }],
    })
    let settle: (value: Awaited<ReturnType<ReviewHttp['getSettings']>>) => void = () => undefined
    const http: ReviewHttp = {
      ...createHttp(),
      getActivityConsent: vi.fn(async () => consentOf(view)),
      getLibrary: vi.fn(async () => counted(0, 5)),
      getSettings: vi.fn(
        () =>
          new Promise<Awaited<ReturnType<ReviewHttp['getSettings']>>>((resolve) => {
            settle = resolve
          }),
      ),
    }
    // Every text the polite live region ever carries, in order.
    const said: string[] = []
    const observer = new MutationObserver(() => {
      const text = document.querySelector('.cm-library-handoff')?.textContent ?? ''
      if (text.includes('lapsed') && said.at(-1) !== text) said.push(text)
    })
    observer.observe(document.body, { subtree: true, childList: true, characterData: true })
    renderRoute('/library?lens=all', http)

    await waitFor(() => expect(http.getSettings).toHaveBeenCalled())
    expect(document.querySelector('.cm-library-handoff')).toBeNull()
    act(() =>
      settle({
        ...settingsView(),
        document: {
          ...settingsView().document,
          libraries: settingsView().document.libraries.map((library) => ({
            ...library,
            name: 'fiction',
            display_name: 'Fiction Shelf',
          })),
        },
      }),
    )
    await screen.findByText(/Write permission for Fiction Shelf lapsed/)
    observer.disconnect()
    expect(said).toHaveLength(1)
    expect(said[0]).not.toContain('for fiction lapsed')
  })

  it.each([
    ['', 'Count unavailable'],
    ['&q=needle', 'Matching: 1 work needing you'],
  ] as const)('V3: a failed summary never leaves the rail counting (%s)', async (query, copy) => {
    const http = createHttp()
    http.getLibrary = vi.fn<ReviewHttp['getLibrary']>(async (search) =>
      search.q ? counted(1, 1) : Promise.reject(new Error('synthetic summary failure')),
    )
    renderRoute(`/library?lens=all&attention=open${query}`, http)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    await waitFor(() => expect(rail.querySelector('header p')).toHaveTextContent(copy))
    expect(badge()).toBeNull()
  })

  const settledTitle = (): CaseDetailView => {
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('completion fixture requires a title field')
    return {
      ...detail,
      fields: [
        {
          ...titleField,
          needsAttention: false,
          humanDecision: {
            actor: 'owner',
            application: 'apply' as const,
            application_reason: null,
            decision_id: 'decision-filtered',
            destination: 'title' as const,
            occurred_at: 1,
            outcome: 'keep_current',
            proposal_id: titleField.proposalId,
            review_case_id: 'case-1',
            selected_value: null,
            target_fingerprint: titleField.targetFingerprint,
          },
        },
      ],
    }
  }
  const completeUnderSearch = async (
    entry: string,
    summary: (decided: boolean) => Promise<LibraryView>,
    attention?: (
      decided: boolean,
      search: AttentionSearch,
    ) => ReturnType<ReviewHttp['getAttention']>,
  ) => {
    const user = userEvent.setup()
    let decided = false
    let current = detail
    const titleField = detail.fields[0]
    if (!titleField) throw new Error('completion fixture requires a title field')
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn(async (search: LibrarySearch) =>
        search.q ? counted(decided ? 0 : 1, 1) : summary(decided),
      ),
      getAttention: vi.fn(async (search: AttentionSearch) =>
        attention
          ? attention(decided, search)
          : decided
            ? { total: 0, items: [] }
            : { total: 1, items: [railItem('case-1', 'title', 'A Book', 1)] },
      ),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => current),
      recordDecision: vi.fn(async () => {
        decided = true
        current = settledTitle()
        return {
          confirmation: { status: 'confirmed' as const, case: current },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner' as const,
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-filtered',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: titleField.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: titleField.targetFingerprint,
        }
      }),
    }
    renderRoute(entry, http)
    await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
    const complete = (await screen.findByRole('heading', { name: 'Review complete' })).closest(
      'article',
    )
    if (!complete) throw new Error('completion boundary is required')
    return complete.querySelector('footer')
  }

  it.each([
    [3, 'No other work matching this search needs you. 2 more works need you outside this search.'],
    [2, 'No other work matching this search needs you. 1 more work needs you outside this search.'],
    [1, 'No other work needs you.'],
  ] as const)(
    'V4: completing a search with %i library-wide works states what remains outside it',
    async (before, copy) => {
      const footer = await completeUnderSearch(
        '/library?lens=all&q=needle&preview=case-1&field=title',
        async (decided) => counted(decided ? before - 1 : before, 4),
      )
      await waitFor(() => expect(footer).toHaveTextContent(new RegExp(`^${copy}$`, 'u')))
    },
  )

  it('V4: a remainder skewed below zero is clamped', async () => {
    const footer = await completeUnderSearch(
      '/library?lens=all&q=needle&preview=case-1&field=title',
      async () => counted(0, 4),
    )
    await waitFor(() => expect(footer).toHaveTextContent(/^No other work needs you\.$/u))
  })

  it('V4: a pending summary leaves the remainder unstated', async () => {
    const footer = await completeUnderSearch(
      '/library?lens=all&q=needle&preview=case-1&field=title',
      () => new Promise<LibraryView>(() => undefined),
    )
    await waitFor(() =>
      expect(footer).toHaveTextContent(/^No other work matching this search needs you\.$/u),
    )
  })

  it('V4: without a search the completion footer is unchanged', async () => {
    const footer = await completeUnderSearch(
      '/library?lens=needs_attention&preview=case-1&field=title',
      async (decided) => counted(decided ? 2 : 3, 4),
    )
    await waitFor(() => expect(footer).toHaveTextContent(/^No other work needs you\.$/u))
  })

  it('V4: the next work offers a reload, not another try, when it meets a newer build', async () => {
    const footer = await completeUnderSearch(
      '/library?lens=all&q=needle&preview=case-1&field=title',
      async (decided) => counted(decided ? 0 : 1, 4),
      async (decided) => {
        if (decided) throw new BuildMismatchError()
        return { total: 1, items: [railItem('case-1', 'title', 'A Book', 1)] }
      },
    )
    if (!footer) throw new Error('completion footer is required')
    const lead = await within(footer).findByText('The next work was not loaded.', {
      exact: false,
    })
    expect(lead).toBeVisible()
    expect(lead).not.toHaveAttribute('role')
    expect(within(footer).getByRole('button', { name: 'Reload' })).toBeVisible()
    expect(
      within(footer).queryByText(
        'The next work could not be loaded. If trying again does not help, restart Mechanical Librarian.',
      ),
    ).toBeNull()
    expect(within(footer).queryByRole('button', { name: 'Try again' })).toBeNull()
  })

  it('V4: the next work keeps its retry when it fails for another reason', async () => {
    const footer = await completeUnderSearch(
      '/library?lens=all&q=needle&preview=case-1&field=title',
      async (decided) => counted(decided ? 0 : 1, 4),
      async (decided) => {
        if (decided) throw new ApiError(503, 'unavailable')
        return { total: 1, items: [railItem('case-1', 'title', 'A Book', 1)] }
      },
    )
    if (!footer) throw new Error('completion footer is required')
    expect(
      await within(footer).findByText(
        'The next work could not be loaded. If trying again does not help, restart Mechanical Librarian.',
      ),
    ).toBeVisible()
    expect(within(footer).getByRole('button', { name: 'Try again' })).toBeVisible()
    expect(within(footer).queryByRole('button', { name: 'Reload' })).toBeNull()
  })

  it.each([
    ['first page', 'mismatch'],
    ['first page', 'next work'],
    ['next page', 'mismatch'],
    ['next page', 'next work'],
  ] as const)(
    'V4: the %s next work retry hands focus to what replaced it after a %s (#1742)',
    async (path, outcome) => {
      let reads = 0
      const footer = await completeUnderSearch(
        '/library?lens=all&q=needle&preview=case-1&field=title',
        async (decided) => counted(decided ? 0 : 1, 4),
        async (decided, search) => {
          const decidedItem = railItem('case-1', 'title', 'A Book', 1)
          if (!decided) return { total: 1, items: [decidedItem] }
          // The next-page path reads the first page, then fails on the next.
          if (path === 'next page' && !search.cursor)
            return { total: 2, nextCursor: 'next', items: [decidedItem] }
          reads += 1
          if (reads === 1) throw new ApiError(503, 'unavailable')
          if (outcome === 'mismatch') throw new BuildMismatchError()
          return { total: 1, items: [railItem('case-2', 'title', 'Another Book', 1)] }
        },
      )
      if (!footer) throw new Error('completion footer is required')
      await userEvent
        .setup()
        .click(await within(footer).findByRole('button', { name: 'Try again' }))
      const target =
        outcome === 'mismatch'
          ? await within(footer).findByRole('button', { name: 'Reload' })
          : await within(footer).findByRole('button', { name: 'Review next work' })
      await waitFor(() => expect(target).toHaveFocus())
      expect(document.body).not.toHaveFocus()
    },
  )

  it('V5: the default landing and the summary share one request', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    renderRoute('/library?lens=all', http)
    await waitFor(() => expect(worksStatus()).toHaveTextContent(/^1 work$/u))
    expect(http.getLibrary).toHaveBeenCalledOnce()
    cleanup()

    const lensed = createHttp()
    const { router } = renderRoute('/library?lens=needs_attention', lensed)
    await waitFor(() => expect(worksStatus()).toHaveTextContent(/^1 work$/u))
    expect(vi.mocked(lensed.getLibrary).mock.calls.map(([search]) => search)).toEqual(
      expect.arrayContaining([
        { lens: 'all' },
        expect.objectContaining({ lens: 'needs_attention' }),
      ]),
    )
    expect(lensed.getLibrary).toHaveBeenCalledTimes(2)
    await user.type(screen.getByRole('searchbox'), 'needle')
    await waitFor(() => expect(router.state.location.search.q).toBe('needle'))
    await waitFor(() => expect(lensed.getLibrary).toHaveBeenCalledTimes(3))
    expect(vi.mocked(lensed.getLibrary).mock.calls[2]?.[0]).toMatchObject({
      lens: 'needs_attention',
      q: 'needle',
    })
  })

  it('V7: one toolbar, with the same children, whether or not a work is selected', async () => {
    const user = userEvent.setup()
    const view = writesOff()
    const http: ReviewHttp = {
      ...createHttp(),
      getActivityConsent: vi.fn(async () => consentOf(view)),
    }
    renderRoute('/library?lens=all', http)
    await screen.findByRole('heading', { name: '1 work is in Library. Writes are off' })
    const header = document.querySelector('header[aria-label="Library controls"]')
    const toggle = screen.getByRole('button', { name: 'Attention 1 work' })
    const children = () => [...(header?.children ?? [])].map((child) => child.className)
    const before = children()
    expect(before).toEqual([
      'library-title',
      'attention-toggle',
      'review-keys-toggle',
      'review-keys-dialog',
      expect.stringContaining('cm-library-handoff'),
    ])
    expect(header).toHaveAttribute('data-route-focus', 'true')
    expect(document.querySelector('.compact-workspace-back')).toBeNull()

    await user.click(screen.getByRole('button', { name: /^A Book\./u }))
    await screen.findByRole('heading', { level: 2, name: 'A Book' })
    expect(document.querySelector('header[aria-label="Library controls"]')).toBe(header)
    expect(children()).toEqual(before)
    expect(screen.getByRole('button', { name: 'Attention 1 work' })).toBe(toggle)
    expect(header).not.toHaveAttribute('data-route-focus')
    expect(document.querySelector('.library-workspace')?.firstElementChild).toBe(
      screen.getByRole('button', { name: 'Back to works' }),
    )

    await user.click(toggle)
    const rail = await screen.findByRole('complementary', { name: 'Attention queue' })
    expect(toggle).toBeInTheDocument()
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(screen.queryByRole('button', { name: 'Back to works' })).toBeNull()
    expect(children()).toEqual(before)
    await user.click(within(rail).getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(toggle).toHaveAttribute('aria-expanded', 'false'))
    await waitFor(() => expect(document.activeElement).not.toBe(document.body))
    expect(screen.getByRole('button', { name: 'Back to works' })).toBeVisible()
  })
})

// A field decision shows the question, the values and what is specific to
// that question, nothing else (#1519).
describe('a focused field decision (#1519)', () => {
  const base = detail.fields[0]
  if (!base) throw new Error('workspace fixture requires a title field')
  const local = {
    source: 'Audiobookshelf record',
    language: null,
    observation: 'Title: Old title',
    role: 'local_presence',
  } as const
  const focused = (overrides: Partial<typeof base> = {}): typeof base => ({
    ...base,
    proposedValues: [
      { kind: 'text', value: 'New title' },
      { kind: 'text', value: 'Newer title' },
    ],
    choiceContexts: [
      {
        alternativeId: null,
        selection: 'current',
        rationale: '',
        recommendation: 'no_recommendation',
        recommendationReason: '',
        limitations: [],
        evidence: [local],
      },
      {
        alternativeId: 'alternative-new',
        selection: 'proposed',
        rationale: 'Hardcover, Open Library',
        recommendation: 'recommended',
        recommendationReason: 'Your settings choose this value.',
        limitations: [],
        evidence: [
          {
            source: 'Hardcover',
            language: null,
            observation: 'Title: New title',
            role: 'external_corroboration',
          },
          {
            source: 'Open Library',
            language: null,
            observation: 'Title: New title',
            role: 'external_corroboration',
          },
        ],
      },
      {
        alternativeId: 'alternative-newer',
        selection: 'proposed',
        rationale: '',
        recommendation: 'no_recommendation',
        recommendationReason: '',
        limitations: [],
        evidence: [],
      },
    ],
    ...overrides,
  })
  const open = (field: typeof base, http: Partial<ReviewHttp> = {}) => {
    const routeHttp = {
      ...createHttp(),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async () => ({
        ...detail,
        fields: [field],
      })),
      ...http,
    }
    renderRoute(`/library?lens=all&preview=case-1&field=${field.destination}`, routeHttp)
    return routeHttp
  }

  it('shows each value with its known sources and nothing generic', async () => {
    open(focused())
    const current = await screen.findByRole('radio', { name: 'Choose current value: Old title' })
    const sourced = screen.getByRole('radio', { name: 'Choose proposed value: New title' })
    const unsourced = screen.getByRole('radio', { name: 'Choose proposed value: Newer title' })
    // Each card's text opens with its key number, which is hidden from its name (#1337).
    expect(current).toHaveTextContent(/^1Old title$/u)
    // "Keep current value" heads the current side; the proposed side keeps its own header.
    const currentList = current.closest('.current-choice-list')
    expect(currentList?.querySelector(':scope > header')).toHaveTextContent(/^Keep current value$/u)
    expect(currentList).not.toContainElement(sourced)
    // The current radio is the only one on its side, and the first in the group.
    if (!(currentList instanceof HTMLElement)) throw new Error('the current side is missing')
    expect(within(currentList).getAllByRole('radio')).toEqual([current])
    const group = current.closest<HTMLElement>('[role="radiogroup"]')
    if (!group) throw new Error('the choice radiogroup is missing')
    expect(within(group).getAllByRole('radio')).toEqual([current, sourced, unsourced])
    expect(
      sourced.closest('.proposed-choice-list')?.querySelector(':scope > header strong'),
    ).toHaveTextContent(/^Choose a new value$/u)
    expect(sourced).toHaveTextContent(
      /^2RecommendedNew titleHardcover, Open LibraryYour settings choose this value\.$/u,
    )
    expect(unsourced).toHaveTextContent(/^3Newer title$/u)
    expect(screen.queryByText(/^Alternative \d/u)).toBeNull()
    expect(screen.queryByText(/This alternative|retained evidence|No recommendation/iu)).toBeNull()
    expect(screen.getByRole('button', { name: 'Evidence for proposed value: New title' })).toBe(
      sourced.parentElement?.querySelector('.choice-evidence-toggle'),
    )
  })

  it('shows no current side for a field that cannot keep its current value', async () => {
    open(focused({ decisionActions: ['accept'] }))
    const sourced = await screen.findByRole('radio', { name: 'Choose proposed value: New title' })
    const group = sourced.closest<HTMLElement>('[role="radiogroup"]')
    if (!group) throw new Error('the choice radiogroup is missing')
    expect(within(group).getAllByRole('radio')).toHaveLength(2)
    expect(document.querySelector('.current-choice-list')).toBeNull()
    expect(screen.queryByText('Keep current value')).toBeNull()
    expect(screen.queryByRole('radio', { name: /^Choose current value/u })).toBeNull()
    expect(sourced.closest('.proposed-choice-list')).not.toBeNull()
  })

  it('states only the specific reason under the question', async () => {
    open(
      focused({
        classification: 'manual_fallback',
        classificationCause: 'automatic_abstained',
        classificationReason: 'This field needs your choice.',
        automaticWithheldReason: 'The sources disagree about the series.',
      }),
    )
    const heading = await screen.findByRole('heading', {
      name: 'Which title should this work use?',
    })
    const header = heading.closest('header')
    if (!header) throw new Error('the decision header is missing')
    expect(header.querySelectorAll('p')).toHaveLength(1)
    expect(within(header).getByText('The sources disagree about the series.')).toBeVisible()
    expect(within(header).queryByText('This field needs your choice.')).toBeNull()
    expect(screen.queryByText(/Automatic handling abstained|^Selecting an outcome/u)).toBeNull()
  })

  it('says the sources disagree for an unresolved choice, without a compare line', async () => {
    open(focused({ disposition: 'unresolved_choice', classificationReason: '' }))
    const heading = await screen.findByRole('heading', {
      name: 'Which title should this work use?',
    })
    const header = heading.closest('header')
    if (!header) throw new Error('the decision header is missing')
    expect(within(header).getByText('The sources disagree.')).toBeVisible()
    expect(header).not.toHaveTextContent('Compare them yourself.')
  })

  it('states a condition, not the generic review line, when nothing was withheld', async () => {
    open(
      focused({
        notices: ['no_safe_bibliographic_combination', 'insufficient_independent_corroboration'],
      }),
    )
    const heading = await screen.findByRole('heading', {
      name: 'Which title should this work use?',
    })
    const header = heading.closest('header')
    if (!header) throw new Error('the decision header is missing')
    expect(header.querySelectorAll('p')).toHaveLength(1)
    expect(
      within(header).getByText('No combination of these details can be chosen for you.'),
    ).toBeVisible()
    expect(screen.queryByText('This field needs your choice.')).toBeNull()
    // The box keeps only the conditions the line does not already state.
    const box = screen.getByRole('complementary', { name: 'Notice' })
    expect(box).not.toHaveTextContent('No combination of these details')
    expect(box).toHaveTextContent('Not enough independent sources agree on this value')
  })

  it('keeps the language respelling notice beside another withheld reason', async () => {
    // The respelling notice is what says the choice only changes the spelling
    // (#1496), whatever else the server says withheld it (#1593).
    const reason = 'The sources disagree.'
    open(focused({ notices: ['language_display_name'], automaticWithheldReason: reason }))
    expect(await screen.findByText(reason)).toBeVisible()
    expect(screen.getByLabelText('Notice')).toHaveTextContent(
      /Accepting only changes how it is written/u,
    )
  })

  // The server names the condition its reason states, so a reworded sentence
  // on either side neither repeats nor drops a condition (#1802).
  const headerLines = async (name: string) => {
    const heading = await screen.findByRole('heading', { name })
    const header = heading.closest('header')
    if (!header) throw new Error('the decision header is missing')
    return header.querySelectorAll('p')
  }

  it('leaves out the condition a reworded reason states, by its code', async () => {
    open(
      focused({
        notices: ['isbn_title_material_conflict'],
        automaticWithheldReason: 'Reworded: the work and title sources conflict.',
        automaticWithheldCondition: 'isbn_title_material_conflict',
      }),
    )
    const lines = await headerLines('Which title should this work use?')
    expect(lines).toHaveLength(1)
    expect(lines[0]).toHaveTextContent('Reworded: the work and title sources conflict.')
    expect(screen.queryByRole('complementary', { name: 'Notice' })).toBeNull()
    expect(screen.queryByText(/The sources disagree about the work or title/u)).toBeNull()
  })

  it('keeps a condition the reason does not state, even in the same words', async () => {
    // Negative control: the sentence matches the label, but the server names
    // no condition, so the box keeps it.
    open(
      focused({
        notices: ['isbn_title_material_conflict'],
        automaticWithheldReason:
          'The sources disagree about the work or title. Choose the title yourself.',
        automaticWithheldCondition: null,
      }),
    )
    await headerLines('Which title should this work use?')
    expect(screen.getByRole('complementary', { name: 'Notice' })).toHaveTextContent(
      'The sources disagree about the work or title. Choose the title yourself',
    )
  })

  it('names a reworded unoffered dissent once', async () => {
    open(
      focused({
        destination: 'description',
        notices: ['competing_evidence'],
        currentValue: 'Not set in Audiobookshelf',
        currentRaw: null,
        proposedValues: [{ kind: 'text', value: 'A voyage reveals a hidden city.' }],
        choiceContexts: [
          {
            alternativeId: null,
            selection: 'current',
            rationale: '',
            recommendation: 'no_recommendation',
            recommendationReason: '',
            limitations: [],
            evidence: [],
          },
          {
            alternativeId: 'alternative-description',
            selection: 'proposed',
            rationale: 'Source description.',
            recommendation: 'no_recommendation',
            recommendationReason: '',
            limitations: [],
            evidence: [],
          },
        ],
        automaticWithheldReason: 'Reworded unoffered line.',
        automaticWithheldCondition: 'competing_evidence',
      }),
    )
    expect(await screen.findByText('Reworded unoffered line.')).toBeVisible()
    expect(screen.queryByText(/Another source gave a value that is not offered here/u)).toBeNull()
    expect(screen.queryByRole('complementary', { name: 'Notice' })).toBeNull()
  })

  it('keeps a subtitle condition beside a reason that does not state it', async () => {
    // Negative control: a reason the server names no condition for leaves the
    // subtitle notice in its box (#1818).
    const reason = 'No value was chosen for you, and no more specific reason is known.'
    open(
      focused({
        destination: 'subtitle',
        notices: ['subtitle_segment_provider_dissent'],
        automaticWithheldReason: reason,
        automaticWithheldCondition: null,
      }),
    )
    expect(await screen.findByText(reason)).toBeVisible()
    expect(screen.getByRole('complementary', { name: 'Notice' })).toHaveTextContent(
      'Another source gives a different subtitle. Choose the subtitle yourself',
    )
  })

  // A subtitle field Automatic held back for a reason that is also its
  // comparison condition states that fact once, under its question, paused
  // or not (#1818).
  it.each(
    [
      {
        code: 'subtitle_segment_provider_dissent' as const,
        reason: 'The sources disagree with splitting the title this way.',
        notice: 'Another source gives a different subtitle',
      },
      {
        code: 'subtitle_segment_decorated_consensus' as const,
        reason: 'The sources do not support splitting this text into a subtitle.',
        notice: 'The part after the colon reads as part of the title',
      },
    ].flatMap((value) => [
      { ...value, paused: false },
      { ...value, paused: true },
    ]),
  )(
    'states a held-back subtitle fact once for $code, paused $paused',
    async ({ code, reason, notice, paused }) => {
      const shown = paused ? `Changes made for you are paused for this field. ${reason}` : reason
      open(
        focused({
          destination: 'subtitle',
          notices: [code],
          automaticWithheldReason: shown,
          automaticWithheldCondition: code,
        }),
      )
      const lines = await headerLines('Which subtitle should this work use?')
      expect(lines).toHaveLength(1)
      expect(lines[0]).toHaveTextContent(shown)
      expect(screen.queryByRole('complementary', { name: 'Notice' })).toBeNull()
      expect(screen.queryByText(new RegExp(notice, 'u'))).toBeNull()
    },
  )

  it('does not repeat a paused reason as a comparison condition', async () => {
    const reason =
      'Changes made for you are paused for this field. The sources disagree about the work or title. Choose the title yourself.'
    open(
      focused({
        notices: ['isbn_title_material_conflict'],
        automaticWithheldReason: reason,
        automaticWithheldCondition: 'isbn_title_material_conflict',
      }),
    )
    const lines = await headerLines('Which title should this work use?')
    expect(lines).toHaveLength(1)
    expect(lines[0]).toHaveTextContent(reason)
    expect(screen.queryByRole('complementary', { name: 'Notice' })).toBeNull()
  })

  // A settled field no source offered a different value for has nothing to
  // compare, so its notice is not stated; its Evidence reads as the choices'
  // link (#2012). A field with offered values keeps its notice, as in "states
  // a condition, not the generic review line, when nothing was withheld".
  it('states no comparison condition where no source offered a different value (#2012)', async () => {
    open(
      focused({
        decisionActions: [],
        needsAttention: false,
        proposedValues: [],
        notices: ['no_safe_bibliographic_combination'],
        automaticWithheldReason: null,
        automaticWithheldCondition: null,
        choiceContexts: focused().choiceContexts.filter(
          (context) => context.selection === 'current',
        ),
      }),
    )
    expect(
      await screen.findByText('No source offered a different value.', {
        selector: '.decision-context',
      }),
    ).toBeVisible()
    expect(screen.queryByRole('complementary', { name: 'Notice' })).toBeNull()
    expect(screen.queryByText('No combination of these details can be chosen for you.')).toBeNull()
    const current = screen.getByRole('region', { name: 'Title current value' })
    expect(within(current).getByRole('button', { name: 'Evidence' })).toHaveClass(
      'choice-evidence-toggle',
    )
    expect(document.querySelector('.context-evidence-toggle')).toBeNull()
  })

  it('shows a recorded outcome’s Evidence as the choices’ link (#2012)', async () => {
    open(
      focused({
        decisionActions: [],
        editable: false,
        needsAttention: false,
        navigationRole: 'resolved',
        humanDecision: {
          actor: 'owner',
          application: 'apply',
          application_reason: null,
          decision_id: 'decision-title',
          destination: 'title',
          occurred_at: 2,
          outcome: 'keep_current',
          proposal_id: base.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: base.targetFingerprint,
        },
      }),
    )
    const recorded = await screen.findByRole('region', { name: 'Title recorded outcome' })
    expect(within(recorded).getByRole('button', { name: 'Evidence' })).toHaveClass(
      'choice-evidence-toggle',
    )
    expect(document.querySelector('.context-evidence-toggle')).toBeNull()
  })

  it('leaves out Other source values when the field has none', async () => {
    const http = open(focused())
    await screen.findByRole('radio', { name: 'Choose current value: Old title' })
    await waitFor(() => expect(http.getEvidence).toHaveBeenCalled())
    await act(() => Promise.resolve())
    expect(screen.queryByRole('region', { name: 'Other source values' })).toBeNull()
    expect(screen.queryByText(/No additional facts|These retained facts/u)).toBeNull()
  })

  it('shows Other source values when the field has some', async () => {
    open(focused(), {
      getEvidence: vi.fn<ReviewHttp['getEvidence']>(async () => ({
        items: [
          {
            destinations: ['title'],
            language: null,
            observation: 'Title: Another title',
            role: 'external_observation',
            source: 'Open Library',
          },
        ],
        missingLineageCount: 0,
        sourceLedger: [],
      })),
    })
    const region = await screen.findByRole('region', { name: 'Other source values' })
    // Under the Title heading a source value drops its "Title: " prefix.
    expect(within(region).getByText('Another title')).toBeVisible()
    expect(within(region).queryByText('Title: Another title')).toBeNull()
    expect(within(region).queryByText(/These retained facts/u)).toBeNull()
  })

  it("shows a description's formatting under Other source values", async () => {
    open(focused({ destination: 'description', currentValue: 'Existing description.' }), {
      getEvidence: vi.fn<ReviewHttp['getEvidence']>(async () => ({
        items: [
          {
            destinations: ['description'],
            language: null,
            observation: 'Description: First line<br>Second <b>line</b>',
            role: 'external_observation',
            source: 'Open Library',
          },
        ],
        missingLineageCount: 0,
        sourceLedger: [],
      })),
    })
    const region = await screen.findByRole('region', { name: 'Other source values' })
    const value = region.querySelector('.evidence-values .description-formatted')
    expect(value?.innerHTML).toBe('First line<br>Second <strong>line</strong>')
    expect(region).not.toHaveTextContent('<b>')
  })

  it('reads a source description cut at 160 characters, and only one cut there', async () => {
    const cut = `<p>${'w'.repeat(149)} <b>bold…`
    const short = '<p>An <b>unfinished…'
    open(focused({ destination: 'description', currentValue: 'Existing description.' }), {
      getEvidence: vi.fn<ReviewHttp['getEvidence']>(async () => ({
        items: [cut, short].map((text) => ({
          destinations: ['description'],
          language: null,
          observation: `Description: ${text}`,
          role: 'external_observation' as const,
          source: 'Open Library',
        })),
        missingLineageCount: 0,
        sourceLedger: [],
      })),
    })
    const region = await screen.findByRole('region', { name: 'Other source values' })
    const values = region.querySelectorAll('.evidence-values > li')
    expect(values[0]?.querySelector('.description-formatted')?.innerHTML).toBe(
      `<p>${'w'.repeat(149)} <strong>bold…</strong></p>`,
    )
    // A short value ending in `…` was written that way: its open markup shows as written.
    expect(values[1]?.querySelector('.description-formatted')).toBeNull()
    expect(values[1]).toHaveTextContent(short)
  })

  it('keeps markup in another field’s Other source values as text', async () => {
    open(focused(), {
      getEvidence: vi.fn<ReviewHttp['getEvidence']>(async () => ({
        items: [
          {
            destinations: ['title'],
            language: null,
            observation: 'Title: A <b>bold</b> title',
            role: 'external_observation',
            source: 'Open Library',
          },
        ],
        missingLineageCount: 0,
        sourceLedger: [],
      })),
    })
    const region = await screen.findByRole('region', { name: 'Other source values' })
    expect(within(region).getByText('A <b>bold</b> title')).toBeVisible()
    expect(region.querySelector('strong, .description-formatted')).toBeNull()
  })

  it('shows Other source values when they could not be read', async () => {
    open(focused(), {
      getEvidence: vi.fn<ReviewHttp['getEvidence']>(async () => {
        throw new Error('observations unavailable')
      }),
    })
    const region = await screen.findByRole('region', { name: 'Other source values' })
    expect(within(region).getByRole('button', { name: 'Try again' })).toBeVisible()
  })

  it('offers a reload, not Try again, when source values meet a newer build', async () => {
    open(focused(), {
      getEvidence: vi.fn<ReviewHttp['getEvidence']>(async () => {
        throw new BuildMismatchError()
      }),
    })
    const region = await screen.findByRole('region', { name: 'Other source values' })
    const lead = await within(region).findByText('Source values were not loaded.', {
      exact: false,
    })
    expect(lead).toBeVisible()
    expect(lead).not.toHaveAttribute('role')
    expect(within(region).getByRole('button', { name: 'Reload' })).toBeVisible()
    expect(within(region).queryByText(/Source values could not be loaded\./u)).toBeNull()
    expect(within(region).queryByRole('button', { name: 'Try again' })).toBeNull()
  })

  it.each(['mismatch', 'success', 'held read'] as const)(
    'moves focus to what replaces the source values Try again after a %s (#1742)',
    async (outcome) => {
      const user = userEvent.setup()
      let reads = 0
      let release: () => void = () => undefined
      open(focused(), {
        getEvidence: vi.fn<ReviewHttp['getEvidence']>(async () => {
          reads += 1
          if (reads === 1) throw new ApiError(503, 'unavailable')
          if (outcome === 'mismatch') throw new BuildMismatchError()
          if (outcome === 'held read')
            await new Promise<void>((resolve) => {
              release = resolve
            })
          return {
            items: [
              {
                destinations: ['title'],
                language: null,
                observation: 'Title: Another title',
                role: 'external_observation',
                source: 'Open Library',
              },
            ],
            missingLineageCount: 0,
            sourceLedger: [],
          }
        }),
      })
      const region = await screen.findByRole('region', { name: 'Other source values' })
      await user.click(await within(region).findByRole('button', { name: 'Try again' }))
      if (outcome === 'held read') {
        // A first-page retry keeps the section, and its heading, while it reads.
        await within(region).findByText('Loading source values…')
        expect(region).toBeInTheDocument()
        expect(within(region).getByRole('heading', { name: 'Other source values' })).toHaveFocus()
        expect(document.body).not.toHaveFocus()
        release()
        await within(region).findByText('Another title')
      }
      const target =
        outcome === 'mismatch'
          ? await within(region).findByRole('button', { name: 'Reload' })
          : await within(region).findByRole('heading', { name: 'Other source values' })
      await waitFor(() => expect(target).toHaveFocus())
      expect(document.body).not.toHaveFocus()
    },
  )

  it('moves focus to the field question when a successful source values Try again leaves none to show (#1742)', async () => {
    const user = userEvent.setup()
    let reads = 0
    open(focused(), {
      getEvidence: vi.fn<ReviewHttp['getEvidence']>(async () => {
        reads += 1
        if (reads === 1) throw new ApiError(503, 'unavailable')
        // Every observation belongs to another field, so the section goes (#1519).
        return {
          items: [
            {
              destinations: ['cover'],
              language: null,
              observation: 'Cover: front',
              role: 'external_observation',
              source: 'Open Library',
            },
          ],
          missingLineageCount: 0,
          sourceLedger: [],
        }
      }),
    })
    const region = await screen.findByRole('region', { name: 'Other source values' })
    await user.click(await within(region).findByRole('button', { name: 'Try again' }))
    await waitFor(() =>
      expect(screen.queryByRole('region', { name: 'Other source values' })).toBeNull(),
    )
    await waitFor(() =>
      expect(document.querySelector('.decision-canvas .decision-question')).toHaveFocus(),
    )
    expect(document.body).not.toHaveFocus()
  })

  it('keeps Show more source values focusable while it reads (#1742)', async () => {
    const user = userEvent.setup()
    let release: () => void = () => undefined
    const item = (observation: string) => ({
      destinations: ['title' as const],
      language: null,
      observation,
      role: 'external_observation' as const,
      source: 'Open Library',
    })
    open(focused(), {
      getEvidence: vi.fn<ReviewHttp['getEvidence']>(async (_caseId, cursor) => {
        if (!cursor)
          return {
            items: [item('Title: Another title')],
            missingLineageCount: 0,
            sourceLedger: [],
            nextCursor: 'page-two',
          }
        await new Promise<void>((resolve) => {
          release = resolve
        })
        return { items: [item('Title: A later title')], missingLineageCount: 0, sourceLedger: [] }
      }),
    })
    const region = await screen.findByRole('region', { name: 'Other source values' })
    const more = await within(region).findByRole('button', { name: 'Show more source values' })
    await user.click(more)
    const loading = await within(region).findByRole('button', { name: 'Loading more…' })
    expect(loading).toBe(more)
    expect(loading).not.toBeDisabled()
    expect(loading).toHaveAttribute('aria-disabled', 'true')
    expect(loading).toHaveFocus()
    await act(async () => release())
    // The last page removes Load more; focus moves to the first observation it added.
    const added = await within(region).findByText('A later title')
    await waitFor(() => expect(added.closest('li')).toHaveFocus())
  })

  it('shows the external-library card only for a recorded change', async () => {
    open(focused({ effectCapability: 'allowed' }))
    await screen.findByRole('radio', { name: 'Choose current value: Old title' })
    expect(screen.queryByLabelText('Writing to your library')).toBeNull()
    cleanup()
    const decided = focused({
      classification: 'human_recorded',
      classificationCause: 'human_decided',
      classificationReason: 'You decided this field. You can change it here.',
      effectCapability: 'allowed',
      needsAttention: false,
      humanDecision: {
        actor: 'owner',
        application: 'apply',
        application_reason: null,
        decision_id: 'decision-title',
        destination: 'title',
        occurred_at: 1,
        outcome: 'accept',
        proposal_id: base.proposalId,
        review_case_id: 'case-1',
        selected_value: { kind: 'text', value: 'New title' },
        target_fingerprint: base.targetFingerprint,
      },
    })
    open(decided)
    const card = await screen.findByLabelText('Writing to your library')
    expect(card).toHaveTextContent(
      "Writing to your libraryChange recordedActivity shows this change's progress.",
    )
    cleanup()
    open({
      ...decided,
      humanDecision: decided.humanDecision && {
        ...decided.humanDecision,
        outcome: 'keep_current',
        selected_value: null,
      },
    })
    await screen.findByRole('radio', { name: 'Choose current value: Old title' })
    expect(screen.queryByLabelText('Writing to your library')).toBeNull()
  })
})

// A finished run's box says where Library stands now (#1335): beside the row's
// button, never in it, until the owner dismisses the run.
describe('Library progress in the finished run box', () => {
  const runId = `preparation_run_${'5'.repeat(64)}`
  const finished = (
    state: 'completed_clean' | 'completed_with_failures',
    recovery = false,
  ): PreparationView => {
    const base = terminalPreparation(runId)
    return {
      ...base,
      recovery_required: recovery,
      presentation: { ...base.presentation, state },
    }
  }
  const progressLine = () => document.querySelector<HTMLElement>('.preparation-summary-progress')

  it.each(['completed_clean', 'completed_with_failures'] as const)(
    'shows the line with lens links and Open in Activity after %s',
    async (state) => {
      const user = userEvent.setup()
      const http = createHttp()
      http.getPreparation = vi.fn(async () => finished(state))
      http.getLibraryProgress = vi.fn(async () => ({
        totals: {
          all: 2026,
          attention: 174,
          clear: 1840,
          notMatched: 9,
          failed: 3,
          flagged: 0,
          new: 0,
        },
        libraries: [],
        fields: [],
      }))
      const { router } = renderRoute('/library?lens=all', http)
      const summary = await screen.findByRole('button', {
        name:
          state === 'completed_clean'
            ? /^Preparation complete(?! with)/u
            : /Preparation completed/u,
      })
      await waitFor(() =>
        expect(progressLine()).toHaveTextContent(
          '1,840 of 2,026 works settled · 174 need you · 3 could not finish · 9 not matched',
        ),
      )
      const line = progressLine()
      if (!line) throw new Error('no progress line')
      // Beside the row's button, never inside it; the button's name is its own.
      expect(summary.contains(line)).toBe(false)
      expect(summary.parentElement).toBe(line.parentElement)
      expect(within(summary).queryAllByRole('link')).toEqual([])
      expect(summary).toHaveAccessibleName(expect.not.stringMatching(/settled/u) as string)
      expect(
        within(line)
          .getAllByRole('link')
          .map((link) => [link.textContent, link.getAttribute('href')]),
      ).toEqual([
        ['1,840 of 2,026 works settled', '/library?lens=no_attention_needed'],
        ['174 need you', '/library?lens=needs_attention'],
        ['3 could not finish', '/library?lens=preparation_failed'],
        ['9 not matched', '/library?lens=not_matched'],
        [
          'Open in Activity',
          '/activity?eventType=all&rangeDays=30&page=1&pageSize=25#activity-library-progress',
        ],
      ])
      // The row's button still selects the run.
      await user.click(summary)
      expect(summary).toHaveAttribute('aria-current', 'true')
      expect(router.state.location.search).toMatchObject({ preparation: runId })
      // A lens link lands on its lens.
      await user.click(within(line).getByRole('link', { name: '174 need you' }))
      await waitFor(() =>
        expect(router.state.location.search).toMatchObject({ lens: 'needs_attention' }),
      )
    },
  )

  it('focuses the Activity card when Open in Activity arrives with the counts read', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getPreparation = vi.fn(async () => finished('completed_clean'))
    const { router } = renderRoute('/library?lens=all', http)
    await waitFor(() => expect(progressLine()).toHaveTextContent('0 of 1 work settled'))
    const line = progressLine()
    if (!line) throw new Error('no progress line')
    // The run's box has read the counts, so Activity's card mounts with them.
    await user.click(within(line).getByRole('link', { name: 'Open in Activity' }))
    expect(await screen.findByRole('region', { name: 'Library progress' })).toBeVisible()
    expect(router.state.location.hash).toBe('activity-library-progress')
    await waitFor(() => expect(document.getElementById('activity-library-progress')).toHaveFocus())
    // Route-ready focus has had its frames and leaves the card focused.
    await new Promise((resolve) => window.setTimeout(resolve, 150))
    expect(document.getElementById('activity-library-progress')).toHaveFocus()
  })

  it('groups the Works count beside the heading the same way', async () => {
    const http = createHttp()
    http.getLibrary = vi.fn(async () => ({
      ...library,
      counts: {
        all: 2026,
        attention: 174,
        clear: 1840,
        notMatched: 9,
        failed: 3,
        flagged: 0,
        new: 0,
      },
    }))
    renderRoute('/library?lens=all', http)
    expect(
      await screen.findByText('2,026 works · 9 not matched · 3 could not finish'),
    ).toBeVisible()
  })

  it.each([
    ['running', false],
    ['starting', false],
    ['blocked', false],
    ['completed_clean', true],
  ] as const)(
    'leaves the line out while the run is %s (restart needed: %s)',
    async (state, recovery) => {
      const http = createHttp()
      const base = finished('completed_clean', recovery)
      http.getPreparation = vi.fn(async () => ({
        ...base,
        active: state !== 'completed_clean',
        presentation: base.presentation && {
          ...base.presentation,
          state,
          completed_at: state === 'completed_clean' ? 101 : null,
        },
      }))
      renderRoute('/library?lens=all', http)
      await screen.findByRole('button', {
        name: /^(Preparation|Preparing)/u,
      })
      await screen.findByRole('button', { name: /^A Book\./u })
      expect(progressLine()).toBeNull()
      // The box holds the run's button alone.
      expect(document.querySelector('.preparation-summary-box')?.children).toHaveLength(1)
      expect(http.getLibraryProgress).not.toHaveBeenCalled()
    },
  )

  it('keeps the run button the same element, with focus, as runs finish and start', async () => {
    const http = createHttp()
    const done = finished('completed_clean')
    const running = (runId: string): PreparationView => ({
      ...done,
      active: true,
      actionable: false,
      presentation: done.presentation && {
        ...done.presentation,
        run_id: runId,
        state: 'running',
        completed_at: null,
        dismissible: false,
      },
    })
    const first = running(runId)
    http.getPreparation = vi.fn(async () => first)
    const { queryClient } = renderRoute('/library?lens=all', http)
    const button = await screen.findByRole('button', { name: /^Preparing libraries/u })
    button.focus()
    // The run finishes: the same button gains the line beside it.
    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...first,
        active: false,
        actionable: true,
        presentation: first.presentation && {
          ...first.presentation,
          state: 'completed_clean',
          completed_at: 120,
          dismissible: true,
        },
      })
    })
    await waitFor(() => expect(progressLine()).toHaveTextContent('0 of 1 work settled'))
    expect(screen.getByRole('button', { name: /^Preparation complete(?! with)/u })).toBe(button)
    expect(button).toHaveFocus()
    // A new run starts: still the same button, and the line goes.
    act(() => {
      queryClient.setQueryData(['review-preparation'], running(`preparation_run_${'6'.repeat(64)}`))
    })
    await screen.findByRole('button', { name: /^Preparing libraries/u })
    expect(screen.getByRole('button', { name: /^Preparing libraries/u })).toBe(button)
    expect(button).toHaveFocus()
    expect(progressLine()).toBeNull()
  })

  it('hides the line while a new run runs and brings it back when that run finishes', async () => {
    const http = createHttp()
    http.getPreparation = vi.fn(async () => finished('completed_clean'))
    const { queryClient } = renderRoute('/library?lens=all', http)
    await waitFor(() => expect(progressLine()).toHaveTextContent('0 of 1 work settled'))
    const done = finished('completed_clean')
    const running: PreparationView = {
      ...done,
      active: true,
      actionable: false,
      presentation: done.presentation && {
        ...done.presentation,
        run_id: `preparation_run_${'6'.repeat(64)}`,
        state: 'running',
        completed_at: null,
        dismissible: false,
      },
    }
    act(() => {
      queryClient.setQueryData(['review-preparation'], running)
    })
    await screen.findByRole('button', { name: /^Preparing libraries/u })
    expect(progressLine()).toBeNull()
    act(() => {
      queryClient.setQueryData(['review-preparation'], {
        ...running,
        active: false,
        actionable: true,
        presentation: running.presentation && {
          ...running.presentation,
          state: 'completed_with_failures',
          completed_at: 120,
          dismissible: true,
        },
      })
    })
    await waitFor(() => expect(progressLine()).toHaveTextContent('0 of 1 work settled'))
  })

  it('goes with the run when the owner dismisses it in the run detail', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    const dismissed: PreparationView = { ...finished('completed_clean'), presentation: null }
    http.getPreparation = vi
      .fn<ReviewHttp['getPreparation']>()
      .mockResolvedValueOnce(finished('completed_clean'))
      .mockResolvedValue(dismissed)
    http.dismissPreparation = vi.fn(async () => dismissed)
    renderRoute('/library?lens=all', http)
    await waitFor(() => expect(progressLine()).toHaveTextContent('0 of 1 work settled'))
    await user.click(screen.getByRole('button', { name: /^Preparation complete(?! with)/u }))
    await user.click(await screen.findByRole('button', { name: 'Dismiss preparation' }))
    await waitFor(() => expect(http.dismissPreparation).toHaveBeenCalled())
    await waitFor(() => expect(progressLine()).toBeNull())
    expect(screen.queryByRole('button', { name: /^Preparation complete(?! with)/u })).toBeNull()
  })

  it('says the counts could not be loaded, and Try again reads them again', async () => {
    const user = userEvent.setup()
    const http = createHttp()
    http.getPreparation = vi.fn(async () => finished('completed_with_failures'))
    http.getLibraryProgress = vi
      .fn<ReviewHttp['getLibraryProgress']>()
      .mockRejectedValueOnce(new ApiError(503, 'unavailable'))
      .mockResolvedValue({
        totals: { all: 3, attention: 1, clear: 2, notMatched: 0, failed: 0, flagged: 0, new: 0 },
        libraries: [],
        fields: [],
      })
    renderRoute('/library?lens=all', http)
    await waitFor(() =>
      expect(progressLine()).toHaveTextContent('Library counts could not be loaded. Try again'),
    )
    const line = progressLine()
    if (!line) throw new Error('no progress line')
    await user.click(within(line).getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(line).toHaveTextContent('2 of 3 works settled · 1 needs you'))
    expect(http.getLibraryProgress).toHaveBeenCalledTimes(2)
    await waitFor(() => expect(line).toHaveFocus())
  })

  it('keeps Try again and its focus while the page reads the counts again (#2330)', async () => {
    const http = createHttp()
    http.getPreparation = vi.fn(async () => finished('completed_with_failures'))
    let answer: ((view: LibraryProgressView) => void) | undefined
    http.getLibraryProgress = vi
      .fn<ReviewHttp['getLibraryProgress']>()
      .mockRejectedValueOnce(new ApiError(503, 'unavailable'))
      .mockImplementation(
        () =>
          new Promise((resolve) => {
            answer = resolve
          }),
      )
    const { queryClient } = renderRoute('/library?lens=all', http)
    await waitFor(() =>
      expect(progressLine()).toHaveTextContent('Library counts could not be loaded. Try again'),
    )
    const line = progressLine()
    if (!line) throw new Error('no progress line')
    const retry = within(line).getByRole('button', { name: 'Try again' })
    retry.focus()
    void queryClient.invalidateQueries({ queryKey: ['library', 'progress'] })
    await waitFor(() => expect(answer).toBeDefined())
    await new Promise((settled) => setTimeout(settled, 20))
    expect(retry).toHaveFocus()
    expect(line).toHaveTextContent('Library counts could not be loaded. Try again')
    act(() => {
      answer?.({
        totals: { all: 3, attention: 1, clear: 2, notMatched: 0, failed: 0, flagged: 0, new: 0 },
        libraries: [],
        fields: [],
      })
    })
    await waitFor(() => expect(line).toHaveTextContent('2 of 3 works settled · 1 needs you'))
    expect(line).toHaveFocus()
  })

  it('leaves the line out on an earlier build, where the page offers Reload', async () => {
    const http = createHttp()
    http.getPreparation = vi.fn(async () => finished('completed_clean'))
    http.getLibraryProgress = vi.fn(async () => {
      throw new BuildMismatchError()
    })
    renderRoute('/library?lens=all', http)
    await screen.findByRole('button', { name: /^Preparation complete(?! with)/u })
    await waitFor(() => expect(http.getLibraryProgress).toHaveBeenCalled())
    await waitFor(() => expect(document.querySelector('.preparation-summary-box')).not.toBeNull())
    expect(progressLine()).toBeNull()
  })
})

describe('Looks wrong (#1334)', () => {
  const firstWork = library.works[0]
  if (!firstWork) throw new Error('library fixture has a work')
  const flaggedWork: LibraryWorkView = {
    ...firstWork,
    title: 'THE EXAMPLE STORY',
    valueFlags: [
      { destination: 'title', rule: 'title_all_capitals' },
      { destination: 'narrators', rule: 'credit_label' },
    ],
  }
  const page =
    (works: readonly LibraryWorkView[], flagged: number) =>
    async (search: LibrarySearch): Promise<LibraryView> => ({
      ...library,
      lens: search.lens,
      counts: { ...library.counts, all: 2026, notMatched: 3, failed: 9, flagged },
      works,
    })

  it('puts Looks wrong after All in the lens row and reads it from the URL', async () => {
    const getLibrary = vi.fn(page([flaggedWork], 37))
    renderRoute('/library?lens=flagged', { ...createHttp(), getLibrary })
    const lenses = within(await screen.findByRole('navigation', { name: 'Library lenses' }))
    expect(lenses.getAllByRole('link').map((link) => link.textContent)).toEqual([
      'All',
      'Looks wrong',
      'Needs you',
      'Settled',
      'Not matched',
      'Could not finish',
    ])
    expect(lenses.getByRole('link', { name: 'Looks wrong' })).toHaveAttribute(
      'aria-current',
      'true',
    )
    await waitFor(() =>
      expect(getLibrary).toHaveBeenCalledWith(
        expect.objectContaining({ lens: 'flagged' }),
        expect.anything(),
        expect.anything(),
      ),
    )
  })

  const worksCount = async () => {
    const header = (await screen.findByRole('heading', { name: 'Works' })).parentElement
    if (!header) throw new Error('the Works heading has a header')
    return within(header).getByRole('status')
  }

  it('adds the works that look wrong to the Works count only when there is one', async () => {
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary: vi.fn(page([], 1234)) })
    const status = await worksCount()
    await waitFor(() =>
      expect(status).toHaveTextContent(
        /^2,026 works · 3 not matched · 9 could not finish · 1,234 look wrong$/u,
      ),
    )
  })

  it('leaves the Works count alone when nothing looks wrong', async () => {
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary: vi.fn(page([], 0)) })
    const status = await worksCount()
    await waitFor(() =>
      expect(status).toHaveTextContent(/^2,026 works · 3 not matched · 9 could not finish$/u),
    )
  })

  it('says "1 looks wrong" for one work, and never lets a dot start a wrapped line', async () => {
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary: vi.fn(page([], 1)) })
    const status = await worksCount()
    await waitFor(() =>
      expect(status).toHaveTextContent(
        /^2,026 works · 3 not matched · 9 could not finish · 1 looks wrong$/u,
      ),
    )
    // Each dot is held to the part before it by a no-break space, so a narrow
    // column breaks after the dot, never before it.
    expect(status.textContent).not.toMatch(/ ·/u)
    expect(status.textContent.match(/\u00a0· /gu)).toHaveLength(3)
  })

  it('names each finding on its own line and in the row description', async () => {
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary: vi.fn(page([flaggedWork], 1)) })
    const row = await screen.findByRole('button', { name: /^THE EXAMPLE STORY\./u })
    const line = row.querySelector(`#value-flags-${flaggedWork.id}`)
    // Each line ends with a full stop only assistive technology reads, so
    // the findings are heard one at a time rather than run together.
    expect([...(line?.children ?? [])].map((finding) => finding.textContent)).toEqual([
      'Title is in capitals.',
      "A narrator's name starts with a credit label.",
    ])
    for (const finding of line?.children ?? [])
      expect(finding.lastElementChild).toHaveClass('sr-only')
    expect(row.getAttribute('aria-describedby')?.split(' ')).toContain(
      `value-flags-${flaggedWork.id}`,
    )
    expect(row).toHaveAccessibleDescription(
      "Title is in capitals.A narrator's name starts with a credit label.",
    )
  })

  it('gives a row with no finding no line and no description for one', async () => {
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary: vi.fn(page([firstWork], 0)) })
    const row = await screen.findByRole('button', { name: /^A Book\./u })
    expect(row.querySelector('[id^="value-flags-"]')).toBeNull()
    expect(row).not.toHaveAttribute('aria-describedby')
  })

  it('says No works here. for an empty Looks wrong lens', async () => {
    renderRoute('/library?lens=flagged', { ...createHttp(), getLibrary: vi.fn(page([], 0)) })
    expect(await screen.findByText('No works here.')).toBeVisible()
  })

  it('names the lens in the search status words', async () => {
    renderRoute('/library?lens=flagged&q=example', {
      ...createHttp(),
      getLibrary: vi.fn(page([flaggedWork], 1)),
    })
    const status = await worksCount()
    await waitFor(() => expect(status).toHaveTextContent(/^Found 1 of 1 work looking wrong$/u))
  })

  it('keeps Looks wrong through opening a work and going Back', async () => {
    const user = userEvent.setup()
    const { router } = renderRoute('/library?lens=flagged', {
      ...createHttp(),
      getLibrary: vi.fn(page([flaggedWork], 1)),
    })
    await user.click(await screen.findByRole('button', { name: /^THE EXAMPLE STORY\./u }))
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ lens: 'flagged', preview: 'case-1' }),
    )
    await act(async () => router.history.back())
    await waitFor(() => expect(router.state.location.search).toEqual({ lens: 'flagged' }))
    expect(screen.getByRole('link', { name: 'Looks wrong' })).toHaveAttribute(
      'aria-current',
      'true',
    )
  })
})

describe('New since the last visit (#1351)', () => {
  const firstWork = library.works[0]
  if (!firstWork) throw new Error('library fixture has a work')
  const listing = { packages: 7, reports: 9, works: 2 }
  const page =
    (works: readonly LibraryWorkView[], fresh: number, found = fresh) =>
    async (search: LibrarySearch): Promise<LibraryView> => ({
      ...library,
      lens: search.lens,
      listing,
      counts: { ...library.counts, all: 2026, flagged: 4, new: search.q ? found : fresh },
      works,
    })
  const lensRow = async () =>
    within(await screen.findByRole('navigation', { name: 'Library lenses' }))
  const worksCount = async () => {
    const header = (await screen.findByRole('heading', { name: 'Works' })).parentElement
    if (!header) throw new Error('Works heading has a header')
    return within(header).getByRole('status')
  }
  const rest = ['Needs you', 'Settled', 'Not matched', 'Could not finish']

  it('puts New after All, ahead of Looks wrong, with its count, while works are new', async () => {
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary: vi.fn(page([firstWork], 2)) })
    const lenses = await lensRow()
    const fresh = await lenses.findByRole('link', { name: 'New, 2 works' })
    expect(lenses.getAllByRole('link').map((link) => link.textContent)).toEqual([
      'All',
      'New2',
      'Looks wrong',
      ...rest,
    ])
    expect(fresh.querySelector('.lens-count')).toHaveTextContent(/^2$/u)
    expect(fresh).not.toHaveAttribute('aria-current')
    // Nothing else on Library says so: the lens is the whole of it.
    expect(await worksCount()).toHaveTextContent(/^2,026 works · 4 look wrong$/u)
  })

  it('counts one new work in the singular and groups a large count', async () => {
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary: vi.fn(page([firstWork], 1)) })
    expect(await (await lensRow()).findByRole('link', { name: 'New, 1 work' })).toBeVisible()
    cleanup()
    renderRoute('/library?lens=new', {
      ...createHttp(),
      getLibrary: vi.fn(page([firstWork], 1204)),
    })
    const fresh = await (await lensRow()).findByRole('link', { name: 'New, 1,204 works' })
    expect(fresh).toHaveTextContent(/^New1,204$/u)
    await waitFor(async () =>
      expect(await worksCount()).toHaveTextContent(/^1,204 new works since your last visit$/u),
    )
  })

  it('leaves New out of the lens row while nothing is new', async () => {
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary: vi.fn(page([firstWork], 0)) })
    const lenses = await lensRow()
    expect(await worksCount()).toHaveTextContent(/^2,026 works · 4 look wrong$/u)
    expect(lenses.getAllByRole('link').map((link) => link.textContent)).toEqual([
      'All',
      'Looks wrong',
      ...rest,
    ])
  })

  it('lists the new works under their count when New is chosen', async () => {
    const user = userEvent.setup()
    const getLibrary = vi.fn(page([firstWork], 2))
    const { router } = renderRoute('/library?lens=all', { ...createHttp(), getLibrary })
    await user.click(await (await lensRow()).findByRole('link', { name: 'New, 2 works' }))
    await waitFor(() => expect(router.state.location.search).toEqual({ lens: 'new' }))
    await waitFor(async () =>
      expect(await worksCount()).toHaveTextContent(/^2 new works since your last visit$/u),
    )
    expect(getLibrary).toHaveBeenCalledWith(
      expect.objectContaining({ lens: 'new' }),
      expect.anything(),
      expect.anything(),
    )
    expect((await lensRow()).getByRole('link', { name: 'New, 2 works' })).toHaveAttribute(
      'aria-current',
      'true',
    )
    expect(screen.getByRole('button', { name: /^A Book\./u })).toBeVisible()
  })

  it('says one new work in the singular', async () => {
    renderRoute('/library?lens=new', { ...createHttp(), getLibrary: vi.fn(page([firstWork], 1)) })
    await waitFor(async () =>
      expect(await worksCount()).toHaveTextContent(/^1 new work since your last visit$/u),
    )
  })

  it('names the lens in the search status words, and its empty search', async () => {
    renderRoute('/library?lens=new&q=book', {
      ...createHttp(),
      getLibrary: vi.fn(page([firstWork], 2, 1)),
    })
    const status = await worksCount()
    await waitFor(() =>
      expect(status).toHaveTextContent(/^Found 1 of 2 works new since your last visit$/u),
    )
    expect(status.querySelector('.sr-only')).toHaveTextContent('new since your last visit')
    cleanup()
    renderRoute('/library?lens=new&q=absent', {
      ...createHttp(),
      getLibrary: vi.fn(page([], 2, 0)),
    })
    expect(await screen.findByText('No works match this search.')).toBeVisible()
  })

  it('keeps a New address open with nothing new: the lens, no count, its own empty line', async () => {
    const { router } = renderRoute('/library?lens=new', {
      ...createHttp(),
      getLibrary: vi.fn(page([], 0)),
    })
    expect(await screen.findByText('Nothing new since your last visit.')).toBeVisible()
    expect(screen.queryByText('No works here.')).toBeNull()
    const lenses = await lensRow()
    const fresh = lenses.getByRole('link', { name: 'New' })
    expect(fresh).toHaveAttribute('aria-current', 'true')
    expect(fresh.querySelector('.lens-count')).toBeNull()
    expect(lenses.getAllByRole('link').map((link) => link.textContent)).toEqual([
      'All',
      'New',
      'Looks wrong',
      ...rest,
    ])
    expect(await worksCount()).toHaveTextContent(/^2,026 works · 4 look wrong$/u)
    expect(router.state.location.search).toEqual({ lens: 'new' })
  })

  it('says nothing is new when an open New list empties after the gap', async () => {
    let fresh = 2
    const getLibrary = vi.fn((search: LibrarySearch) =>
      page(fresh ? [firstWork] : [], fresh)(search),
    )
    const { queryClient } = renderRoute('/library?lens=new', { ...createHttp(), getLibrary })
    expect(await screen.findByRole('button', { name: /^A Book\./u })).toBeVisible()
    fresh = 0
    await act(() => queryClient.invalidateQueries({ queryKey: ['library'] }))
    expect(await screen.findByText('Nothing new since your last visit.')).toBeVisible()
    expect(screen.queryByText('No works here.')).toBeNull()
    // Every other lens keeps the shared empty line.
    cleanup()
    renderRoute('/library?lens=flagged', { ...createHttp(), getLibrary: vi.fn(page([], 0)) })
    expect(await screen.findByText('No works here.')).toBeVisible()
  })

  it.each([
    ['leaves the row still when only a lens padding is under the fade', 1.8, 0],
    ['scrolls the row as usual when more than the padding is under it', 10, 10],
  ])('%s', async (_name, under, scrolled) => {
    renderRoute('/library?lens=all', { ...createHttp(), getLibrary: vi.fn(page([firstWork], 2)) })
    const lenses = await lensRow()
    const looksWrong = await lenses.findByRole('link', { name: 'Looks wrong' })
    const row = screen.getByRole('navigation', { name: 'Library lenses' })
    let left = 0
    Object.defineProperty(row, 'scrollLeft', {
      configurable: true,
      get: () => left,
      set: (value: number) => (left = value),
    })
    Object.defineProperty(row, 'clientWidth', { configurable: true, value: 254 })
    Object.defineProperty(row, 'scrollWidth', { configurable: true, value: 520 })
    // A 254 px row with 32 px fades; Looks wrong ends `under` px inside the end fade.
    vi.spyOn(row, 'getBoundingClientRect').mockReturnValue({
      left: 0,
      right: 254,
      width: 254,
    } as DOMRect)
    vi.spyOn(looksWrong, 'getBoundingClientRect').mockReturnValue({
      left: 130,
      right: 222 + under,
      width: 92 + under,
    } as DOMRect)
    const computed = window.getComputedStyle.bind(window)
    // A computed declaration is read-only, so the row and lens get stand-ins
    // holding only what the reveal reads.
    vi.spyOn(window, 'getComputedStyle').mockImplementation((node, pseudo) => {
      if (node === row) return { scrollPaddingInlineStart: '32px' } as CSSStyleDeclaration
      if (node === looksWrong)
        return { paddingInlineStart: '8.8px', paddingInlineEnd: '8.8px' } as CSSStyleDeclaration
      return computed(node, pseudo)
    })
    onTestFinished(() => void vi.restoreAllMocks())
    act(() => looksWrong.focus())
    expect(left).toBe(scrolled)
    expect(row.dataset.more).toBe(scrolled ? 'both' : 'end')
  })

  it('watches a New lens that arrives after the row was first laid out', async () => {
    const observed = new Set<Element>()
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe(node: Element) {
          observed.add(node)
        }
        unobserve = vi.fn()
        disconnect() {
          observed.clear()
        }
      },
    )
    onTestFinished(() => void vi.unstubAllGlobals())
    let fresh = 0
    const getLibrary = vi.fn((search: LibrarySearch) => page([firstWork], fresh)(search))
    const { queryClient } = renderRoute('/library?lens=all', { ...createHttp(), getLibrary })
    const lenses = await lensRow()
    await waitFor(() => expect(observed).toContain(lenses.getByRole('link', { name: 'All' })))
    fresh = 2
    await act(() => queryClient.invalidateQueries({ queryKey: ['library'] }))
    const arrived = await lenses.findByRole('link', { name: 'New, 2 works' })
    await waitFor(() => expect(observed).toContain(arrived))
  })

  it('tells the server Library is in use, and how far New listed only from New', async () => {
    const http = { ...createHttp(), getLibrary: vi.fn(page([firstWork], 2)) }
    const user = userEvent.setup()
    renderRoute('/library?lens=all', http)
    const fresh = await (await lensRow()).findByRole('link', { name: 'New, 2 works' })
    await waitFor(() => expect(http.recordLibraryVisit).toHaveBeenCalledTimes(1))
    expect(http.recordLibraryVisit).toHaveBeenLastCalledWith(null)
    await user.click(fresh)
    await waitFor(() => expect(http.recordLibraryVisit).toHaveBeenCalledTimes(2))
    expect(http.recordLibraryVisit).toHaveBeenLastCalledWith(listing)
    // Leaving New and coming back to the same listing says nothing more.
    await user.click((await lensRow()).getByRole('link', { name: 'All' }))
    await waitFor(async () =>
      expect(await worksCount()).toHaveTextContent(/^2,026 works · 4 look wrong$/u),
    )
    expect(http.recordLibraryVisit).toHaveBeenCalledTimes(2)
  })

  it('keeps the visit going while the owner reviews covers', async () => {
    const http = createHttp()
    let now = 1_000_000
    vi.spyOn(Date, 'now').mockImplementation(() => now)
    onTestFinished(() => void vi.restoreAllMocks())
    renderRoute('/library?lens=all&view=covers', http)
    await waitFor(() => expect(http.recordLibraryVisit).toHaveBeenCalledTimes(1))
    expect(http.recordLibraryVisit).toHaveBeenLastCalledWith(null)
    now += 300_000
    fireEvent.pointerDown(window)
    await waitFor(() => expect(http.recordLibraryVisit).toHaveBeenCalledTimes(2))
    expect(http.recordLibraryVisit).toHaveBeenLastCalledWith(null)
  })

  it('says nothing to the server from a screen that is not Library', async () => {
    const http = createHttp()
    renderRoute('/activity', http)
    await screen.findByRole('navigation', { name: 'Primary workspace' })
    await waitFor(() => expect(http.getActivity).toHaveBeenCalled())
    await userEvent.setup().keyboard('{Tab}')
    expect(http.recordLibraryVisit).not.toHaveBeenCalled()
  })
})

describe('the open work, read first and once (#2117)', () => {
  const titleField = detail.fields[0]
  if (!titleField) throw new Error('detail fixture requires a title field')
  const firstWork = library.works[0]
  if (!firstWork) throw new Error('library fixture requires a work')
  const queueItem = (id: string, title: string) => ({
    id,
    destination: 'title' as const,
    title,
    authors: [],
    library: 'Books',
    mediaKind: 'epub' as const,
    notices: [],
    provenance: [],
    workAttentionCount: 1,
  })
  const secondDetail: CaseDetailView = {
    ...detail,
    id: 'case-2',
    title: 'Second work',
    fields: [{ ...titleField, currentValue: 'Second title', currentRaw: 'Second title' }],
  }
  const decided: CaseDetailView = {
    ...detail,
    fields: [
      {
        ...titleField,
        needsAttention: false,
        humanDecision: {
          actor: 'owner',
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-first',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'keep_current',
          proposal_id: titleField.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: titleField.targetFingerprint,
        },
      },
    ],
  }
  // Two works, both asking about their title, the first one open.
  const twoWorks = (): ReviewHttp => {
    let first = detail
    return {
      ...createHttp(),
      getLibrary: vi.fn<ReviewHttp['getLibrary']>(async () => ({
        ...library,
        counts: { ...library.counts, attention: 2, all: 2 },
        works: [
          firstWork,
          {
            ...firstWork,
            id: 'case-2',
            reviewCaseId: 'case-2',
            workId: 'library_work_2',
            title: 'Second work',
            detailUrl: '/review/case-2',
          },
        ],
      })),
      getAttention: vi.fn<ReviewHttp['getAttention']>(async () => ({
        total: 2,
        items: [queueItem('case-1', 'A Book'), queueItem('case-2', 'Second work')],
      })),
      getCaseDetail: vi.fn<ReviewHttp['getCaseDetail']>(async (id) =>
        id === 'case-2' ? secondDetail : first,
      ),
      recordDecision: vi.fn<ReviewHttp['recordDecision']>(async () => {
        first = decided
        return {
          confirmation: { status: 'confirmed' as const, case: decided },
          invalidation_sequences: [],
          schema_version: 'human-decision-ack-v2' as const,
          actor: 'owner',
          application: 'apply' as const,
          application_reason: null,
          decision_id: 'decision-first',
          destination: 'title' as const,
          occurred_at: 1,
          outcome: 'keep_current' as const,
          proposal_id: titleField.proposalId,
          review_case_id: 'case-1',
          selected_value: null,
          target_fingerprint: titleField.targetFingerprint,
        }
      }),
    }
  }
  const detailReads = (http: ReviewHttp, id: string) =>
    vi.mocked(http.getCaseDetail).mock.calls.filter(([read]) => read === id)
  // The owner stops for longer than the idle bound: the bridge's clock jumps.
  const ownerGoesIdle = () => {
    const real = performance.now.bind(performance)
    let offset = 0
    const clock = vi.spyOn(performance, 'now').mockImplementation(() => real() + offset)
    onTestFinished(() => clock.mockRestore())
    return () => {
      offset += ownerIdleMilliseconds + 1_000
    }
  }
  const settle = () =>
    act(async () => {
      await new Promise((resolve) => setTimeout(resolve, coalesceMilliseconds + 80))
    })

  it('asks for the open work before Library and shows its choice while Library and Attention wait', async () => {
    const held = (_search: unknown, signal: AbortSignal | undefined) =>
      new Promise<never>((_resolve, reject) => {
        signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
      })
    const http: ReviewHttp = {
      ...createHttp(),
      getLibrary: vi.fn<ReviewHttp['getLibrary']>(held),
      getAttention: vi.fn<ReviewHttp['getAttention']>(held),
    }
    renderRoute('/library?lens=all&preview=case-1&field=title', http)

    expect(
      await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
    ).toBeVisible()
    const [detailStarted] = vi.mocked(http.getCaseDetail).mock.invocationCallOrder
    const [libraryStarted] = vi.mocked(http.getLibrary).mock.invocationCallOrder
    expect(detailStarted).toBeDefined()
    expect(libraryStarted).toBeDefined()
    expect(detailStarted).toBeLessThan(libraryStarted ?? 0)
    expect(http.getCaseDetail).toHaveBeenCalledWith('case-1', expect.any(AbortSignal), 'foreground')
    expect(screen.getByText('Loading works…')).toBeVisible()
  })

  it.each([
    {
      navigation: 'an Attention row',
      open: async (user: ReturnType<typeof userEvent.setup>) => {
        const rail = await screen.findByLabelText('Attention queue')
        await user.click(within(rail).getByRole('button', { name: /, Second work$/u }))
      },
    },
    {
      navigation: 'Review next work',
      open: async (user: ReturnType<typeof userEvent.setup>) => {
        await user.click(screen.getByRole('button', { name: 'Review next work' }))
      },
    },
    {
      navigation: 'a Works row',
      open: async (user: ReturnType<typeof userEvent.setup>) => {
        await user.click(screen.getByRole('button', { name: /^Second work\./u }))
      },
    },
  ])(
    'reads the work $navigation opens once, even after the owner was idle',
    async ({ navigation, open }) => {
      const user = userEvent.setup()
      const http = twoWorks()
      const updates = createLiveStream()
      const goIdle = ownerGoesIdle()
      renderRoute('/library?lens=all&preview=case-1&field=title&attention=open', http, updates)
      const choice = await screen.findByRole('radio', { name: 'Choose current value: Old title' })
      expect(await screen.findByRole('button', { name: /^Second work\./u })).toBeVisible()
      if (navigation === 'Review next work') {
        await user.click(choice)
        expect(await screen.findByRole('button', { name: 'Review next work' })).toBeVisible()
      }
      await settle()
      // Preparation publishes while the owner is away; the tab defers it.
      goIdle()
      act(() => updates.announce({ sequence: 1, subject: null, topic: 'library' }))

      await open(user)
      expect(
        await screen.findByRole('radio', { name: 'Choose current value: Second title' }),
      ).toBeVisible()
      await settle()
      await settle()
      expect(detailReads(http, 'case-2')).toHaveLength(1)
      // The owner's return still reads what was deferred while they were away.
      expect(vi.mocked(http.getLibrary).mock.calls.length).toBeGreaterThan(1)
    },
  )

  it('warms the work Review next work would open, and opens it without another read', async () => {
    const user = userEvent.setup()
    const http = twoWorks()
    const { router } = renderRoute('/library?lens=all&preview=case-1&field=title', http)
    await user.click(await screen.findByRole('radio', { name: 'Choose current value: Old title' }))
    await waitFor(() =>
      expect(http.getCaseDetail).toHaveBeenCalledWith(
        'case-2',
        expect.any(AbortSignal),
        'background',
      ),
    )
    await user.click(await screen.findByRole('button', { name: 'Review next work' }))
    expect(
      await screen.findByRole('radio', { name: 'Choose current value: Second title' }),
    ).toBeVisible()
    expect(router.state.location.search.preview).toBe('case-2')
    await settle()
    expect(detailReads(http, 'case-2')).toHaveLength(1)
  })

  it('does not show a warmed work a case frame has since changed, and reads it on opening', async () => {
    const user = userEvent.setup()
    const http = twoWorks()
    const updates = createLiveStream()
    const { queryClient } = renderRoute(
      '/library?lens=all&preview=case-1&field=title',
      http,
      updates,
    )
    expect(
      await screen.findByRole('radio', { name: 'Choose current value: Old title' }),
    ).toBeVisible()
    await waitFor(() => expect(queryClient.getQueryData(['review-case', 'case-2'])).toBeDefined())
    act(() => updates.announce({ sequence: 2, subject: 'case-2', topic: 'case' }))
    await settle()
    expect(
      queryClient.getQueryCache().find({ queryKey: ['review-case', 'case-2'] }),
    ).toBeUndefined()

    let release: (value: CaseDetailView) => void = () => undefined
    vi.mocked(http.getCaseDetail).mockImplementation((id) =>
      id === 'case-2'
        ? new Promise((resolve) => {
            release = resolve
          })
        : Promise.resolve(detail),
    )
    await user.click(screen.getByRole('button', { name: /^Second work\./u }))
    expect(await screen.findByText('Loading selected work…')).toBeVisible()
    expect(screen.queryByRole('radio', { name: 'Choose current value: Second title' })).toBeNull()
    await act(async () => release(secondDetail))
    expect(
      await screen.findByRole('radio', { name: 'Choose current value: Second title' }),
    ).toBeVisible()
  })
})

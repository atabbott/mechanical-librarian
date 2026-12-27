import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { UseNavigateResult, useRouter } from '@tanstack/react-router'
import { act, renderHook, waitFor } from '@testing-library/react'
import { createElement } from 'react'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'

import { ApiError } from '../src/api/http'
import type { LibrarySearch, PreparationView, ReviewHttp } from '../src/api/http'
import {
  librarySearchIdentity,
  usePreparationChange,
  usePreparationDismissal,
} from '../src/libraryPreparation'
import type { PreparationPresentation } from '../src/libraryPreparation'
import { createHttp, idlePreparation } from './fixtures'

it('reads one search as the same whatever order its fields are in', () => {
  expect(librarySearchIdentity({ q: 'moon', lens: 'all' })).toBe(
    librarySearchIdentity({ lens: 'all', q: 'moon' }),
  )
})

describe('when the run’s status line plays a change (#1516)', () => {
  beforeEach(() => vi.useFakeTimers())
  afterEach(() => vi.useRealTimers())

  // Only the run and its state count here.
  const run = (state: PreparationPresentation['state']) =>
    ({ run_id: 'run-1', state }) as PreparationPresentation
  interface Shown {
    presentation: PreparationPresentation | null
    selected: boolean
  }
  const mount = (initialProps: Shown) =>
    renderHook(
      ({ presentation, selected }: Shown) => usePreparationChange(presentation, false, selected),
      { initialProps },
    )
  const pass = (milliseconds: number) =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(milliseconds)
    })

  it('plays nothing for the state it first reads', async () => {
    const view = mount({ presentation: null, selected: false })
    view.rerender({ presentation: run('running'), selected: true })
    await pass(1)
    expect(view.result.current).toBe(false)
  })

  it('plays nothing for a change reported before the run is opened', async () => {
    const view = mount({ presentation: run('running'), selected: false })
    view.rerender({ presentation: run('blocked'), selected: false })
    await pass(1)
    view.rerender({ presentation: run('blocked'), selected: true })
    expect(view.result.current).toBe(false)
  })

  it('gives a second change its full time', async () => {
    const view = mount({ presentation: run('running'), selected: true })
    view.rerender({ presentation: run('blocked'), selected: true })
    await pass(300)
    view.rerender({ presentation: run('running'), selected: true })
    await pass(300)
    expect(view.result.current).toBe(true)
    await pass(200)
    expect(view.result.current).toBe(false)
  })
})

describe('dismissing a run and the address it was opened at', () => {
  const runId = 'run-1'
  // A Library history entry: the router writes one key under both names.
  const entry = (search: LibrarySearch, key = 'entry-1') => ({
    href: '/library',
    search,
    state: { key, __TSR_key: key },
  })
  const pressedAt = entry({ lens: 'all', q: 'moon', preparation: runId })

  const mount = ({
    dismissPreparation = async () => idlePreparation,
    cleanup = async () => undefined,
  }: {
    dismissPreparation?: ReviewHttp['dismissPreparation']
    cleanup?: () => Promise<void>
  } = {}) => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const starts = new Set<() => void>()
    const router = {
      state: { location: pressedAt },
      subscribe: (event: string, listener: () => void) => {
        if (event === 'onBeforeNavigate') starts.add(listener)
        return () => starts.delete(listener)
      },
    }
    interface Cleanup {
      replace: boolean
      search: (current: LibrarySearch) => LibrarySearch
    }
    const navigate = vi.fn<(options: Cleanup) => Promise<void>>(cleanup)
    const http = { ...createHttp(), dismissPreparation: vi.fn(dismissPreparation) }
    const view = renderHook(
      ({ location }: { location: typeof pressedAt }) =>
        usePreparationDismissal({
          http,
          queryClient,
          router: router as unknown as ReturnType<typeof useRouter>,
          navigate: navigate as unknown as UseNavigateResult<'/library'>,
          adoptDismissal: () => true,
          preparation: location.search.preparation,
          locationRevision: location.state.__TSR_key,
          searchIdentity: librarySearchIdentity(location.search),
        }),
      {
        initialProps: { location: pressedAt },
        wrapper: ({ children }: { children: ReactNode }) =>
          createElement(QueryClientProvider, { client: queryClient }, children),
      },
    )
    return {
      http,
      navigate,
      queryClient,
      view,
      /** The owner sets off for another address, which has yet to load. */
      setOff: () => {
        for (const listener of starts) listener()
      },
      arrive: (location: typeof pressedAt) => {
        router.state.location = location
        view.rerender({ location })
      },
    }
  }
  const held = () => {
    let release!: (value: PreparationView) => void
    const answer = new Promise<PreparationView>((resolve) => {
      release = resolve
    })
    return { answer, release: () => act(async () => release(idlePreparation)) }
  }

  it('drops only the dismissed run from the address, in place of that entry', async () => {
    const { navigate, view } = mount()
    act(() => view.result.current.dismiss(runId))
    await waitFor(() => expect(navigate).toHaveBeenCalledTimes(1))
    const cleanup = navigate.mock.calls[0]?.[0]
    // Back does not return to the run that was dismissed.
    expect(cleanup?.replace).toBe(true)
    expect(cleanup?.search(pressedAt.search)).toEqual({ lens: 'all', q: 'moon' })
    // A run chosen since keeps its place.
    const later: LibrarySearch = { lens: 'all', preparation: 'run-2' }
    expect(cleanup?.search(later)).toEqual(later)
  })

  it('leaves the address alone once the owner has set off for another', async () => {
    const { answer, release } = held()
    const { navigate, setOff, view } = mount({ dismissPreparation: () => answer })
    act(() => view.result.current.dismiss(runId))
    setOff()
    await release()
    await waitFor(() => expect(view.result.current.dismissing).toBe(false))
    expect(navigate).not.toHaveBeenCalled()
  })

  it('leaves the run to the page once the owner has moved with it', async () => {
    const { answer, release } = held()
    const { arrive, navigate, setOff, view } = mount({ dismissPreparation: () => answer })
    act(() => view.result.current.dismiss(runId))
    setOff()
    arrive(entry({ lens: 'needs_attention', preparation: runId }, 'entry-2'))
    await release()
    await waitFor(() => expect(view.result.current.dismissing).toBe(false))
    expect(navigate).not.toHaveBeenCalled()
    expect(view.result.current.cleaningUp(runId)).toBe(false)
  })

  it.each([
    ['another lens', entry({ lens: 'needs_attention', preparation: runId }, 'entry-2')],
    ['an earlier entry with the same search', entry(pressedAt.search, 'entry-0')],
  ])('owns the run’s cleanup until the owner moves to %s', async (_name, location) => {
    const { arrive, navigate, setOff, view } = mount({
      cleanup: () => new Promise(() => undefined),
    })
    act(() => view.result.current.dismiss(runId))
    await waitFor(() => expect(navigate).toHaveBeenCalledTimes(1))
    expect(view.result.current.cleaningUp(runId)).toBe(true)
    setOff()
    arrive(location)
    expect(view.result.current.cleaningUp(runId)).toBe(false)
  })

  it('reads only the preparation again after an unconfirmed dismissal', async () => {
    const { queryClient, view } = mount({
      dismissPreparation: () => Promise.reject(new ApiError(503, 'persistence')),
    })
    queryClient.setQueryData(['review-preparation'], idlePreparation)
    queryClient.setQueryData(['library'], {})
    act(() => view.result.current.dismiss(runId))
    await waitFor(() => expect(view.result.current.uncertain(runId)).toBe(true))
    expect(queryClient.getQueryState(['review-preparation'])?.isInvalidated).toBe(true)
    expect(queryClient.getQueryState(['library'])?.isInvalidated).toBe(false)
  })
})

const run = (state: string) => ({ run_id: 'run-1', state }) as PreparationPresentation

const reported = () => {
  vi.useFakeTimers()
  const hook = renderHook(
    ({ state, selected }: { state: string; selected: boolean }) =>
      usePreparationChange(run(state), false, selected),
    { initialProps: { state: 'running', selected: true } },
  )
  onTestFinished(() => {
    hook.unmount()
    vi.useRealTimers()
  })
  return hook
}
const pass = (milliseconds: number) => act(() => vi.advanceTimersByTimeAsync(milliseconds))

it('plays a reported change once and ends it', async () => {
  const hook = reported()
  expect(hook.result.current).toBe(false)
  hook.rerender({ state: 'paused', selected: true })
  await pass(100)
  expect(hook.result.current).toBe(true)
  await pass(400)
  expect(hook.result.current).toBe(false)
})

it('does not play a change again when its run is closed during it and reopened (#2760)', async () => {
  const hook = reported()
  hook.rerender({ state: 'paused', selected: true })
  await pass(100)
  expect(hook.result.current).toBe(true)

  hook.rerender({ state: 'paused', selected: false })
  await pass(60_000)
  hook.rerender({ state: 'paused', selected: true })
  expect(hook.result.current).toBe(false)
  await pass(60_000)
  expect(hook.result.current).toBe(false)

  hook.rerender({ state: 'finished', selected: true })
  await pass(100)
  expect(hook.result.current).toBe(true)
})

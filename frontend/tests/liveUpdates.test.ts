import {
  invalidateBackgroundQueries,
  invalidateForegroundQueries,
  mountBackgroundWork,
  prefetchBackgroundQuery,
} from '../src/queryWork'
import {
  InfiniteQueryObserver,
  QueryClient,
  QueryObserver,
  onlineManager,
} from '@tanstack/react-query'
import { describe, expect, it, onTestFinished, vi } from 'vitest'

import {
  coalesceMilliseconds,
  idlePreparationRefreshMilliseconds,
  invalidationKeys,
  libraryRefreshMilliseconds,
  ownerIdleMilliseconds,
  preparationInvalidationDebtKey,
  startLiveInvalidation,
} from '../src/liveInvalidation'
import { createLiveUpdateStream, readLiveUpdate } from '../src/liveUpdates'
import type { LiveUpdate } from '../src/liveUpdates'
import { createLiveStream } from './fixtures'
import {
  beginDecisionEcho,
  endDecisionEcho,
  settleDecisionEcho,
  submitDecisionCase,
} from '../src/decisionEcho'

// These harnesses own a complete query lifetime, separately from its stream bridge.
const startOwnedLiveInvalidation = (...args: Parameters<typeof startLiveInvalidation>) => {
  const disposeOwner = mountBackgroundWork(args[1], args[2])
  const stopStream = startLiveInvalidation(...args)
  return () => {
    stopStream()
    disposeOwner()
  }
}

const CASE = `review_case_${'a'.repeat(64)}`

const collectionHarness = (
  warm = false,
  key: readonly string[] = ['library', 'all'],
  injectClock = true,
) => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.mount()
  const reads: {
    resolve: (value: string) => void
    reject: (error: Error) => void
    signal: AbortSignal
  }[] = []
  const timers = new Map<number, () => void>()
  const delays = new Map<number, number>()
  let timerId = 0
  let visible = true
  let clock = 0
  let visibilityListener: () => void = () => undefined
  const listeners = new Set<(update: LiveUpdate) => void>()
  const stop = startOwnedLiveInvalidation(
    {
      state: 'live',
      subscribe(listener) {
        listeners.add(listener)
        return () => listeners.delete(listener)
      },
      observeState: () => () => undefined,
      close: () => undefined,
    },
    client,
    {
      schedule: (run, delay) => {
        timers.set(++timerId, run)
        delays.set(timerId, delay)
        return timerId
      },
      cancel: (id) => {
        timers.delete(id)
      },
      visible: () => visible,
      observeVisibility: (listener) => {
        visibilityListener = listener
        return () => undefined
      },
      observeActivity: () => () => undefined,
      ...(injectClock ? { now: () => clock } : {}),
    },
  )
  const options = {
    queryKey: key,
    staleTime: Infinity,
    ...(warm ? { initialData: 'old' } : {}),
    queryFn: ({ signal }: { signal: AbortSignal }) =>
      new Promise<string>((resolve, reject) => {
        reads.push({ resolve, reject, signal })
      }),
  }
  const observer = new QueryObserver(client, options)
  let unsubscribe = observer.subscribe(() => undefined)
  if (warm) void observer.refetch()
  const query = client.getQueryCache().find({ queryKey: key, exact: true })
  if (!query) throw new Error('collection query was not constructed')
  const close = () => {
    stop()
    unsubscribe()
    client.unmount()
    client.clear()
  }
  onTestFinished(close)
  return {
    client,
    reads,
    timers,
    query,
    stop,
    options,
    emit: (topic: 'library' | 'resync' = 'library') => {
      for (const listener of listeners) listener({ sequence: 1, subject: null, topic })
    },
    send: (update: LiveUpdate) => {
      for (const listener of listeners) listener(update)
    },
    flush: () => {
      const pending = [...timers.values()]
      timers.clear()
      for (const run of pending) run()
    },
    /** Run only the timers due within the ordinary coalescing. */
    flushCoalesced: () => {
      for (const [id, run] of [...timers]) {
        if ((delays.get(id) ?? 0) > coalesceMilliseconds) continue
        timers.delete(id)
        run()
      }
    },
    /** The delays of the timers still waiting to run. */
    pendingDelays: () => [...timers.keys()].map((id) => delays.get(id)),
    /** Let the bridge's clock pass, e.g. beyond the Library refresh bound. */
    elapse: (milliseconds: number) => {
      clock += milliseconds
    },
    hide: () => {
      visible = false
      visibilityListener()
    },
    show: () => {
      visible = true
      visibilityListener()
    },
    unmount: () => {
      unsubscribe()
      unsubscribe = () => undefined
    },
    remount: () => {
      unsubscribe = new QueryObserver(client, options).subscribe(() => undefined)
    },
  }
}

describe('live collection completion debt', () => {
  it('does not spin a paused read and refreshes its completed snapshot once', async () => {
    onlineManager.setOnline(false)
    const h = collectionHarness()
    try {
      expect(h.query.state.fetchStatus).toBe('paused')
      h.emit()
      h.flush()
      h.flush()
      expect(h.reads).toHaveLength(0)
      expect(h.timers.size).toBe(0)
      onlineManager.setOnline(true)
      await vi.waitFor(() => expect(h.reads).toHaveLength(1))
      h.reads[0]?.resolve('before-frame')
      await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
      expect(h.query.state.isInvalidated).toBe(true)
      h.flush()
      expect(h.reads).toHaveLength(2)
    } finally {
      onlineManager.setOnline(true)
    }
  })

  it('marks an inactive page stale without fetching until remount', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('old')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.unmount()
    h.emit()
    h.flush()
    expect(h.query.state.isInvalidated).toBe(true)
    expect(h.reads).toHaveLength(1)
    h.remount()
    expect(h.reads).toHaveLength(2)
  })

  it('preserves completion debt when an independent explicit refresh replaces the request', async () => {
    const h = collectionHarness(true)
    h.emit()
    h.flush()
    void h.client.invalidateQueries({ queryKey: h.query.queryKey, exact: true })
    expect(h.reads[0]?.signal.aborted).toBe(true)
    expect(h.reads).toHaveLength(2)
    h.emit()
    h.flush()
    expect(h.reads[1]?.signal.aborted).toBe(false)
    h.reads[0]?.resolve('obsolete')
    h.reads[1]?.resolve('replacement')
    await vi.waitFor(() => expect(h.query.state.data).toBe('replacement'))
    expect(h.query.state.isInvalidated).toBe(true)
    h.flush()
    expect(h.reads).toHaveLength(3)
  })

  it('transfers a deferred decision echo only after concrete refresh debt owns it', async () => {
    const h = collectionHarness(true)
    beginDecisionEcho(h.client, CASE)
    endDecisionEcho(h.client, CASE, [8])
    h.send({ sequence: 8, subject: CASE, topic: 'library' })
    h.flush()
    expect(h.reads).toHaveLength(1)
    h.emit()
    h.flush()
    settleDecisionEcho(h.client)
    expect(h.reads[0]?.signal.aborted).toBe(false)
    expect(h.reads).toHaveLength(1)
    h.reads[0]?.resolve('before-frame')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.flush()
    expect(h.reads).toHaveLength(2)
  })

  it.each([false, true])(
    'retains a %s warm read and coalesces repeated frames into one follow-up',
    async (warm) => {
      const h = collectionHarness(warm)
      expect(h.reads).toHaveLength(1)
      for (let i = 0; i < 20; i += 1) {
        h.emit()
        h.flush()
      }
      expect(h.reads).toHaveLength(1)
      expect(h.reads[0]?.signal.aborted).toBe(false)
      h.reads[0]?.resolve('before-frame')
      await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
      expect(h.query.state.isInvalidated).toBe(true)
      h.flush()
      expect(h.reads).toHaveLength(2)
      h.reads[1]?.resolve('after-frame')
      await vi.waitFor(() => expect(h.query.state.data).toBe('after-frame'))
      expect(h.query.state.isInvalidated).toBe(false)
      h.flush()
      expect(h.reads).toHaveLength(2)
    },
  )

  it('retains one new debt for frames received during the follow-up', async () => {
    const h = collectionHarness(true)
    h.emit()
    h.flush()
    h.reads[0]?.resolve('first')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.flush()
    for (let i = 0; i < 10; i += 1) {
      h.emit()
      h.flush()
    }
    expect(h.reads).toHaveLength(2)
    expect(h.reads[1]?.signal.aborted).toBe(false)
    h.reads[1]?.resolve('second')
    await vi.waitFor(() => expect(h.query.state.data).toBe('second'))
    expect(h.query.state.isInvalidated).toBe(true)
    // The follow-up waits for the bound measured from the read before it.
    h.elapse(libraryRefreshMilliseconds)
    h.flush()
    expect(h.reads).toHaveLength(3)
    h.reads[2]?.resolve('third')
    await vi.waitFor(() => expect(h.query.state.data).toBe('third'))
    expect(h.query.state.isInvalidated).toBe(false)
  })

  it('refetches a sustained run of Library frames once per bound and converges after the last', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    // The first frame after a quiet bound reads at the ordinary coalescing.
    h.emit()
    expect(h.pendingDelays()).toEqual([coalesceMilliseconds])
    h.flush()
    expect(h.reads).toHaveLength(2)
    h.reads[1]?.resolve('first work')
    await vi.waitFor(() => expect(h.query.state.data).toBe('first work'))
    expect(h.query.state.isInvalidated).toBe(false)
    // Preparation keeps publishing: each frame marks the page stale at once,
    // but the next read waits for the bound measured from the last one.
    h.elapse(coalesceMilliseconds)
    h.emit()
    h.flush()
    expect(h.query.state.isInvalidated).toBe(true)
    expect(h.reads).toHaveLength(2)
    expect(h.pendingDelays()).toEqual([libraryRefreshMilliseconds - coalesceMilliseconds])
    for (let i = 0; i < 20; i += 1) {
      h.elapse(50)
      h.emit()
      const [coalesce] = [...h.pendingDelays()].slice(-1)
      expect(coalesce).toBe(coalesceMilliseconds)
    }
    // Twenty more frames schedule no further Library read of their own.
    expect(h.pendingDelays().filter((delay) => delay !== coalesceMilliseconds)).toEqual([
      libraryRefreshMilliseconds - coalesceMilliseconds,
    ])
    // The bound falls due 1.5 s after the last read began.
    h.elapse(libraryRefreshMilliseconds - coalesceMilliseconds - 1_000)
    h.flush()
    expect(h.reads).toHaveLength(3)
    // Preparation ends. The bounded read began after the last frame, so it is
    // the converged answer and nothing further is owed.
    h.reads[2]?.resolve('final')
    await vi.waitFor(() => expect(h.query.state.data).toBe('final'))
    expect(h.query.state.isInvalidated).toBe(false)
    expect(h.timers.size).toBe(0)
    h.flush()
    expect(h.reads).toHaveLength(3)
    // After a quiet bound the next frame is immediate again.
    h.elapse(libraryRefreshMilliseconds)
    h.emit()
    h.flush()
    expect(h.reads).toHaveLength(4)
  })

  it('keeps a bounded frame stale across the read it arrived during', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.emit()
    h.flush()
    expect(h.reads).toHaveLength(2)
    // A frame lands while that read is under way; its own read waits for the bound.
    h.elapse(coalesceMilliseconds)
    h.emit()
    h.flushCoalesced()
    expect(h.reads).toHaveLength(2)
    expect(h.pendingDelays()).toEqual([libraryRefreshMilliseconds - coalesceMilliseconds])
    // The older read cannot settle the newer frame.
    h.reads[1]?.resolve('before the frame')
    await vi.waitFor(() => expect(h.query.state.data).toBe('before the frame'))
    expect(h.query.state.isInvalidated).toBe(true)
    expect(h.reads).toHaveLength(2)
    // Navigation within the bound still reads at once.
    h.unmount()
    h.remount()
    expect(h.reads).toHaveLength(3)
  })

  it('lets a foreground read begun after a bounded frame settle it', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.emit()
    h.flush()
    expect(h.reads).toHaveLength(2)
    // A frame lands while that read is under way and keeps the page stale.
    h.elapse(coalesceMilliseconds)
    h.emit()
    h.flushCoalesced()
    expect(h.query.state.isInvalidated).toBe(true)
    // The owner's own read replaces it; it began after the frame, so it covers it.
    const replacement = invalidateForegroundQueries(h.client, { queryKey: ['library'] })
    await vi.waitFor(() => expect(h.reads).toHaveLength(3))
    h.reads[2]?.resolve('after the frame')
    await replacement
    await vi.waitFor(() => expect(h.query.state.data).toBe('after the frame'))
    expect(h.query.state.isInvalidated).toBe(false)
    h.unmount()
    h.remount()
    expect(h.reads).toHaveLength(3)
  })

  it('times the bound from when an owed Library read actually begins', async () => {
    const h = collectionHarness(true)
    // A frame lands while a read is under way, so its read is owed behind it.
    h.emit()
    h.flushCoalesced()
    expect(h.reads).toHaveLength(1)
    // That read is slow: the owed read only begins a second later.
    h.elapse(1_000)
    h.reads[0]?.resolve('slow')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.flush()
    expect(h.reads).toHaveLength(2)
    h.reads[1]?.resolve('owed')
    await vi.waitFor(() => expect(h.query.state.data).toBe('owed'))
    // 600 ms after the owed read began, the next frame waits out the rest.
    h.elapse(600)
    h.emit()
    h.flushCoalesced()
    expect(h.reads).toHaveLength(2)
    expect(h.pendingDelays()).toEqual([libraryRefreshMilliseconds - 600])
  })

  it.each(['nothing', 'a full read', 'a next-page read'] as const)(
    'keeps a bounded frame stale across a next-page read when %s is under way',
    async (during) => {
      const h = collectionHarness(true)
      h.reads[0]?.resolve('initial')
      const pages: ((value: string) => void)[] = []
      const options = {
        queryKey: ['attention', 'workspace'],
        staleTime: Infinity,
        initialPageParam: 0,
        getNextPageParam: (_last: string, all: string[]) => all.length,
        queryFn: () => new Promise<string>((resolve) => pages.push(resolve)),
      }
      let unsubscribe = new InfiniteQueryObserver(h.client, options).subscribe(() => undefined)
      const observer = new InfiniteQueryObserver(h.client, options)
      const rail = h.client.getQueryCache().find({ queryKey: options.queryKey, exact: true })
      const settle = async (value: string) => {
        pages.at(-1)?.(value)
        await vi.waitFor(() => expect(rail?.state.fetchStatus).toBe('idle'))
      }
      await settle('first page')
      h.emit()
      h.flush()
      await settle('first work')
      const underWay =
        during === 'a full read'
          ? observer.refetch()
          : during === 'a next-page read'
            ? observer.fetchNextPage()
            : null
      // A bounded frame marks the rail stale; its read waits for the bound.
      h.elapse(coalesceMilliseconds)
      h.emit()
      h.flushCoalesced()
      expect(rail?.state.isInvalidated).toBe(true)
      if (during === 'a full read') {
        // That read began before the frame, so it cannot settle it.
        await settle('before the frame')
        expect(rail?.state.isInvalidated).toBe(true)
      }
      const nextPage = during === 'a next-page read' ? underWay : observer.fetchNextPage()
      await settle('next page')
      await nextPage
      // A page read never re-reads the pages the frame changed.
      expect(rail?.state.isInvalidated).toBe(true)
      const before = pages.length
      unsubscribe()
      unsubscribe = new InfiniteQueryObserver(h.client, options).subscribe(() => undefined)
      expect(pages).toHaveLength(before + 1)
      unsubscribe()
    },
  )

  it('still makes an owed read after a next-page read replaces the read it was owed behind', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    const pages: { resolve: (value: string) => void; pageParam: unknown }[] = []
    const options = {
      queryKey: ['attention', 'workspace'],
      staleTime: Infinity,
      initialPageParam: 0,
      getNextPageParam: (_last: string, all: string[]) => all.length,
      queryFn: ({ pageParam }: { pageParam: unknown }) =>
        new Promise<string>((resolve) => pages.push({ resolve, pageParam })),
    }
    const unsubscribe = new InfiniteQueryObserver(h.client, options).subscribe(() => undefined)
    onTestFinished(unsubscribe)
    const observer = new InfiniteQueryObserver(h.client, options)
    const rail = h.client.getQueryCache().find({ queryKey: options.queryKey, exact: true })
    pages[0]?.resolve('first page')
    await vi.waitFor(() => expect(rail?.state.fetchStatus).toBe('idle'))
    // A refresh is under way and a resync owes one more read behind it.
    h.emit()
    h.flush()
    expect(pages).toHaveLength(2)
    h.emit('resync')
    h.flushCoalesced()
    expect(pages).toHaveLength(2)
    // The owner pages on, which cancels the refresh under way.
    const nextPage = observer.fetchNextPage()
    expect(pages.at(-1)?.pageParam).toBe(1)
    pages.at(-1)?.resolve('second page')
    await nextPage
    h.flush()
    // The owed read still happens, once, from the first page.
    expect(pages).toHaveLength(4)
    expect(pages.at(-1)?.pageParam).toBe(0)
    h.flush()
    expect(pages).toHaveLength(4)
  })

  it('still makes an owed read after a next-page read fails', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    const pages: { resolve: (value: string) => void; reject: (error: Error) => void }[] = []
    const options = {
      queryKey: ['attention', 'workspace'],
      staleTime: Infinity,
      initialPageParam: 0,
      getNextPageParam: (_last: string, all: string[]) => all.length,
      queryFn: () => new Promise<string>((resolve, reject) => pages.push({ resolve, reject })),
    }
    const unsubscribe = new InfiniteQueryObserver(h.client, options).subscribe(() => undefined)
    onTestFinished(unsubscribe)
    const observer = new InfiniteQueryObserver(h.client, options)
    const rail = h.client.getQueryCache().find({ queryKey: options.queryKey, exact: true })
    pages[0]?.resolve('first page')
    await vi.waitFor(() => expect(rail?.state.fetchStatus).toBe('idle'))
    h.emit()
    h.flush()
    h.emit('resync')
    h.flushCoalesced()
    const nextPage = observer.fetchNextPage()
    expect(pages).toHaveLength(3)
    pages[2]?.reject(new Error('unavailable'))
    await nextPage
    h.flush()
    // The failed page read cannot stand in for the read owed behind it.
    expect(pages).toHaveLength(4)
    h.flush()
    expect(pages).toHaveLength(4)
  })

  it('reschedules a bounded refresh when a later read moved the bound', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    const rail: { resolve: (value: string) => void }[] = []
    const railObserver = new QueryObserver(h.client, {
      queryKey: ['attention', 'rail'],
      staleTime: Infinity,
      queryFn: () => new Promise<string>((resolve) => rail.push({ resolve })),
    })
    onTestFinished(railObserver.subscribe(() => undefined))
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    // Attention is still reading when the first frame asks for both.
    expect(rail).toHaveLength(1)
    h.emit()
    h.flushCoalesced()
    expect(h.reads).toHaveLength(2)
    h.reads[1]?.resolve('library')
    h.elapse(coalesceMilliseconds)
    h.emit()
    h.flushCoalesced()
    expect(h.pendingDelays()).toEqual([libraryRefreshMilliseconds - coalesceMilliseconds])
    // Attention's owed read begins a second after the bound began.
    h.elapse(1_000 - coalesceMilliseconds)
    rail[0]?.resolve('slow')
    const railQuery = h.client.getQueryCache().find({ queryKey: ['attention', 'rail'] })
    await vi.waitFor(() => expect(railQuery?.state.fetchStatus).toBe('idle'))
    h.flushCoalesced()
    expect(rail).toHaveLength(2)
    rail[1]?.resolve('owed')
    await vi.waitFor(() => expect(railQuery?.state.data).toBe('owed'))
    // When the first bound falls due, the shared bound has moved on.
    h.elapse(libraryRefreshMilliseconds - 1_000)
    h.flush()
    expect(rail).toHaveLength(2)
    expect(h.pendingDelays()).toEqual([1_000])
    h.elapse(1_000)
    h.flush()
    expect(rail).toHaveLength(3)
  })

  it('times the bound from when a read paused offline begins', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.query.setOptions({ ...h.query.options, retry: 1, retryDelay: 0 })
    onlineManager.setOnline(false)
    onTestFinished(() => onlineManager.setOnline(true))
    h.emit()
    h.flush()
    expect(h.query.state.fetchStatus).toBe('paused')
    // The read only begins when the browser is back online a second later.
    h.elapse(1_000)
    onlineManager.setOnline(true)
    await vi.waitFor(() => expect(h.reads).toHaveLength(2))
    // Its retry pausing offline again is the same read, begun at that second.
    onlineManager.setOnline(false)
    h.reads[1]?.reject(new Error('offline'))
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('paused'))
    h.elapse(400)
    onlineManager.setOnline(true)
    await vi.waitFor(() => expect(h.reads).toHaveLength(3))
    h.reads[2]?.resolve('online')
    await vi.waitFor(() => expect(h.query.state.data).toBe('online'))
    h.elapse(200)
    h.emit()
    h.flushCoalesced()
    expect(h.reads).toHaveLength(3)
    expect(h.pendingDelays()).toEqual([libraryRefreshMilliseconds - 600])
  })

  it('times the bound on a monotonic clock, not the wall clock', async () => {
    let monotonic = 0
    let wall = 1_800_000_000_000
    vi.spyOn(performance, 'now').mockImplementation(() => monotonic)
    vi.spyOn(Date, 'now').mockImplementation(() => wall)
    onTestFinished(() => {
      vi.restoreAllMocks()
    })
    const h = collectionHarness(true, undefined, false)
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.emit()
    h.flush()
    expect(h.reads).toHaveLength(2)
    h.reads[1]?.resolve('first work')
    await vi.waitFor(() => expect(h.query.state.data).toBe('first work'))
    // The wall clock steps back an hour while 1.6 s really pass.
    wall -= 3_600_000
    monotonic += 1_600
    h.emit()
    h.flushCoalesced()
    expect(h.reads).toHaveLength(3)
  })

  it('does not time the bound from a read the bridge did not ask for', async () => {
    const h = collectionHarness(true)
    // A frame's read is owed behind the read under way.
    h.emit()
    h.flushCoalesced()
    // The owner's own read takes that obligation over, so the owed read never begins.
    const replacement = invalidateForegroundQueries(h.client, { queryKey: ['library'] })
    await vi.waitFor(() => expect(h.reads).toHaveLength(2))
    h.reads[1]?.resolve('owner')
    await replacement
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    // Later, an unrelated background refresh begins a read.
    h.elapse(1_000)
    void invalidateBackgroundQueries(h.client, { queryKey: ['library'] })
    expect(h.reads).toHaveLength(3)
    // The bridge's own reads never began, so a frame is not bounded by that read.
    h.elapse(100)
    h.emit()
    h.flushCoalesced()
    expect(h.pendingDelays().filter((delay) => delay !== coalesceMilliseconds)).toEqual([])
  })

  it('keeps a bounded frame stale through a manual cache update', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.emit()
    h.flush()
    h.reads[1]?.resolve('first work')
    await vi.waitFor(() => expect(h.query.state.data).toBe('first work'))
    h.elapse(coalesceMilliseconds)
    h.emit()
    h.flushCoalesced()
    h.client.setQueryData(h.query.queryKey, 'edited here')
    expect(h.query.state.isInvalidated).toBe(true)
    h.unmount()
    h.remount()
    expect(h.reads).toHaveLength(3)
  })

  it('pays bounded Library debt at once when a resync reads, and bounds from there', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.emit()
    h.flush()
    h.reads[1]?.resolve('first work')
    await vi.waitFor(() => expect(h.query.state.data).toBe('first work'))
    h.elapse(400)
    h.emit()
    h.flush()
    expect(h.reads).toHaveLength(2)
    expect(h.pendingDelays()).toEqual([libraryRefreshMilliseconds - 400])
    h.emit('resync')
    h.flushCoalesced()
    // The resync's own read pays the debt; its bounded timer is withdrawn.
    expect(h.reads).toHaveLength(3)
    expect(h.timers.size).toBe(0)
    h.reads[2]?.resolve('resynced')
    await vi.waitFor(() => expect(h.query.state.data).toBe('resynced'))
    h.elapse(100)
    h.emit()
    h.flush()
    expect(h.reads).toHaveLength(3)
    expect(h.pendingDelays()).toEqual([libraryRefreshMilliseconds - 100])
  })

  it('reads nothing when bounded Library debt falls due in a hidden tab, and reads on return', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.emit()
    h.flush()
    h.reads[1]?.resolve('first work')
    await vi.waitFor(() => expect(h.query.state.data).toBe('first work'))
    h.elapse(coalesceMilliseconds)
    h.emit()
    h.flush()
    expect(h.pendingDelays()).toEqual([libraryRefreshMilliseconds - coalesceMilliseconds])
    h.hide()
    h.flush()
    // A hidden browser does no catch-up work, even when the bound falls due.
    expect(h.reads).toHaveLength(2)
    expect(h.query.state.isInvalidated).toBe(true)
    h.show()
    h.flush()
    expect(h.reads).toHaveLength(3)
  })

  it('does not discharge an in-flight debt through a manual cache update', async () => {
    const h = collectionHarness(true)
    h.emit()
    h.flush()
    h.client.setQueryData(h.query.queryKey, 'manual')
    h.flush()
    expect(h.reads).toHaveLength(1)
    h.reads[0]?.resolve('server')
    await vi.waitFor(() => expect(h.query.state.data).toBe('server'))
    expect(h.query.state.isInvalidated).toBe(true)
    h.flush()
    expect(h.reads).toHaveLength(2)
  })

  it('leaves failures stale without creating a retry loop', async () => {
    const h = collectionHarness(true)
    h.emit()
    h.flush()
    h.reads[0]?.reject(new Error('unavailable'))
    await vi.waitFor(() => expect(h.query.state.status).toBe('error'))
    expect(h.query.state.isInvalidated).toBe(true)
    h.flush()
    h.flush()
    expect(h.reads).toHaveLength(1)
    h.elapse(libraryRefreshMilliseconds)
    h.emit()
    h.flush()
    expect(h.reads).toHaveLength(2)
  })

  it('holds completed debt while hidden and consumes foreground resync once', async () => {
    const h = collectionHarness(true)
    h.emit()
    h.flush()
    h.hide()
    h.reads[0]?.resolve('before-frame')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    expect(h.query.state.isInvalidated).toBe(true)
    h.flush()
    expect(h.reads).toHaveLength(1)
    h.show()
    h.flush()
    expect(h.reads).toHaveLength(2)
    h.reads[1]?.resolve('fresh')
    await vi.waitFor(() => expect(h.query.state.data).toBe('fresh'))
    h.flush()
    expect(h.reads).toHaveLength(2)
  })

  it('drops unmounted debt after rollback and fetches stale data on remount', async () => {
    const h = collectionHarness(true)
    h.emit()
    h.flush()
    h.unmount()
    expect(h.reads[0]?.signal.aborted).toBe(true)
    expect(h.query.state.isInvalidated).toBe(true)
    h.reads[0]?.resolve('late')
    await Promise.resolve()
    h.flush()
    expect(h.query.state.data).toBe('old')
    expect(h.reads).toHaveLength(1)
    h.remount()
    expect(h.reads).toHaveLength(2)
  })

  it('never transfers a removed query debt to a replacement with the same key', async () => {
    const h = collectionHarness(true)
    h.emit()
    h.flush()
    h.client.removeQueries({ queryKey: h.query.queryKey, exact: true })
    h.unmount()
    h.remount()
    const replacement = h.client.getQueryCache().find({ queryKey: h.query.queryKey, exact: true })
    expect(replacement).not.toBe(h.query)
    expect(h.reads).toHaveLength(1)
    h.reads[0]?.resolve('late')
    await Promise.resolve()
    h.flush()
    expect(replacement?.state.data).toBe('old')
    expect(h.reads).toHaveLength(1)
  })

  it('cancels tracked debt at teardown and preserves stale state after a late result', async () => {
    const h = collectionHarness(true)
    h.emit()
    h.flush()
    h.stop()
    expect(h.reads[0]?.signal.aborted).toBe(true)
    expect(h.query.state.isInvalidated).toBe(true)
    h.reads[0]?.resolve('late')
    await Promise.resolve()
    h.flush()
    expect(h.query.state.data).toBe('old')
    expect(h.query.state.isInvalidated).toBe(true)
    expect(h.reads).toHaveLength(1)
  })

  it('reads Library for a frame that shares its burst with another topic', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.emit()
    h.send({ sequence: 2, subject: null, topic: 'activity' })
    h.flush()
    expect(h.reads).toHaveLength(2)
  })

  it('does not time the bound from a read of another topic', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    const activity = vi.fn(() => Promise.resolve('entries'))
    onTestFinished(
      new QueryObserver(h.client, {
        queryKey: ['activity'],
        initialData: 'old entries',
        staleTime: Infinity,
        queryFn: activity,
      }).subscribe(() => undefined),
    )
    h.send({ sequence: 1, subject: null, topic: 'activity' })
    h.flush()
    expect(activity).toHaveBeenCalledTimes(1)
    h.elapse(coalesceMilliseconds)
    h.emit()
    h.flushCoalesced()
    expect(h.reads).toHaveLength(2)
  })

  it('times the bound from an attention read a resync began', async () => {
    const h = collectionHarness(true, ['attention', 'rail'])
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.emit('resync')
    h.flush()
    expect(h.reads).toHaveLength(2)
    h.elapse(400)
    h.emit()
    h.flushCoalesced()
    expect(h.reads).toHaveLength(2)
    expect(h.pendingDelays()).toEqual([libraryRefreshMilliseconds - 400])
  })

  it('settles a deferred decision echo with the read a resync takes', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    beginDecisionEcho(h.client, CASE)
    endDecisionEcho(h.client, CASE, [8])
    h.send({ sequence: 8, subject: CASE, topic: 'library' })
    h.emit('resync')
    h.flush()
    expect(h.reads).toHaveLength(2)
    h.reads[1]?.resolve('after the decision')
    await vi.waitFor(() => expect(h.query.state.data).toBe('after the decision'))
    // Leaving the case owes nothing: the resync already read what it deferred.
    settleDecisionEcho(h.client)
    expect(h.reads).toHaveLength(2)
  })

  it('keeps a page warmed before a bounded frame stale when it settles after the refresh', async () => {
    const h = collectionHarness(true)
    h.reads[0]?.resolve('initial')
    await vi.waitFor(() => expect(h.query.state.fetchStatus).toBe('idle'))
    h.emit()
    h.flush()
    let warm: ((value: string) => void) | undefined
    const next = ['library', 'all', 'next page']
    prefetchBackgroundQuery(h.client, {
      queryKey: next,
      queryFn: () => new Promise<string>((resolve) => (warm = resolve)),
    })
    await vi.waitFor(() => expect(warm).toBeDefined())
    h.elapse(coalesceMilliseconds)
    h.emit()
    h.flushCoalesced()
    h.elapse(libraryRefreshMilliseconds)
    h.flush()
    warm?.('before the frame')
    await vi.waitFor(() => expect(h.client.getQueryData(next)).toBe('before the frame'))
    expect(h.client.getQueryState(next)?.isInvalidated).toBe(true)
  })
})

class FakeEventSource {
  readyState = 0
  onopen: (() => void) | null = null
  onerror: (() => void) | null = null
  closed = false
  private readonly handlers = new Map<
    string,
    ((event: { data: string; lastEventId: string }) => void)[]
  >()
  addEventListener(name: string, handler: (event: { data: string; lastEventId: string }) => void) {
    this.handlers.set(name, [...(this.handlers.get(name) ?? []), handler])
  }
  close() {
    this.closed = true
    this.readyState = 2
  }
  emit(name: string, data: unknown, lastEventId = '') {
    for (const handler of this.handlers.get(name) ?? [])
      handler({ data: JSON.stringify(data), lastEventId })
  }
}

const openStream = () => {
  const sources: FakeEventSource[] = []
  const timers: (() => void)[] = []
  const stream = createLiveUpdateStream({
    open: () => {
      const source = new FakeEventSource()
      sources.push(source)
      return source as unknown as EventSource
    },
    schedule: (run) => {
      timers.push(run)
      return timers.length
    },
    cancel: () => undefined,
  })
  const received: LiveUpdate[] = []
  stream.subscribe((update) => received.push(update))
  const source = sources[0]
  if (!source) throw new Error('the stream opened no connection')
  return { stream, source, sources, timers, received }
}

describe('live update frames', () => {
  it('refuses anything that is not exactly the three invalidation fields', () => {
    expect(
      readLiveUpdate(JSON.stringify({ sequence: 4, subject: null, topic: 'library' })),
    ).toEqual({ sequence: 4, subject: null, topic: 'library' })
    expect(readLiveUpdate(JSON.stringify({ sequence: 4, subject: CASE, topic: 'case' }))).toEqual({
      sequence: 4,
      subject: CASE,
      topic: 'case',
    })
    // A payload is the failure this refusal exists for: a server that started
    // sending state must be discarded whole, never partially trusted.
    expect(
      readLiveUpdate(JSON.stringify({ sequence: 4, subject: null, topic: 'library', ready: 12 })),
    ).toBeNull()
    expect(readLiveUpdate(JSON.stringify({ sequence: 4, topic: 'library' }))).toBeNull()
    expect(
      readLiveUpdate(JSON.stringify({ sequence: -1, subject: null, topic: 'library' })),
    ).toBeNull()
    expect(
      readLiveUpdate(JSON.stringify({ sequence: 1.5, subject: null, topic: 'library' })),
    ).toBeNull()
    expect(
      readLiveUpdate(JSON.stringify({ sequence: 4, subject: null, topic: 'secrets' })),
    ).toBeNull()
    expect(
      readLiveUpdate(JSON.stringify({ sequence: 4, subject: '../etc', topic: 'case' })),
    ).toBeNull()
    expect(readLiveUpdate(JSON.stringify([1, 2, 3]))).toBeNull()
    expect(readLiveUpdate('not json')).toBeNull()
    expect(readLiveUpdate(`"${'a'.repeat(600)}"`)).toBeNull()
  })

  const frame = { sequence: 4, subject: null, topic: 'library' }
  it.each([
    ['a null frame', null],
    ['an identity inside a list', { ...frame, subject: [CASE], topic: 'case' }],
    ['text before an identity', { ...frame, subject: `../${CASE}`, topic: 'case' }],
    ['text after an identity', { ...frame, subject: `${CASE}/evidence`, topic: 'case' }],
  ])('refuses %s', (_, value) => {
    expect(readLiveUpdate(JSON.stringify(value))).toBeNull()
  })

  it('refuses a frame longer than any the server sends', () => {
    expect(readLiveUpdate(JSON.stringify(frame).padEnd(513))).toBeNull()
  })

  it('sends no frame to a listener that has unsubscribed', () => {
    const { stream, source, received } = openStream()
    const left: LiveUpdate[] = []
    const leave = stream.subscribe((update) => left.push(update))
    leave()
    source.emit('activity', { sequence: 1, subject: null, topic: 'activity' })
    expect(received).toHaveLength(1)
    expect(left).toHaveLength(0)
  })

  it('has not been live when its first connection fails', () => {
    const { stream, source } = openStream()
    source.onerror?.()
    expect(stream.state).toBe('degraded')
    expect(stream.hasBeenLive).toBe(false)
  })

  it('drops a position it has already seen and adopts one a restart hands back', () => {
    const { source, received } = openStream()

    source.emit('resync', { sequence: 0, subject: null, topic: 'resync' })
    source.emit('library', { sequence: 7, subject: null, topic: 'library' })
    // Redelivery after a reconnect must not move a counter twice.
    source.emit('library', { sequence: 7, subject: null, topic: 'library' })
    source.emit('case', { sequence: 6, subject: CASE, topic: 'case' })
    // A restarted server's order begins again. Its resync is adopted rather
    // than compared, so the low positions that follow are not read as stale.
    source.emit('resync', { sequence: 0, subject: null, topic: 'resync' })
    source.emit('library', { sequence: 1, subject: null, topic: 'library' })

    expect(received.map((update) => [update.topic, update.sequence])).toEqual([
      ['resync', 0],
      ['library', 7],
      ['resync', 0],
      ['library', 1],
    ])
  })

  it('reports degraded and retries once only when the browser has given up', () => {
    const { stream, source: first, sources, timers } = openStream()

    expect(stream.hasBeenLive).toBe(false)
    first.onopen?.()
    expect(stream.state).toBe('live')
    expect(stream.hasBeenLive).toBe(true)

    // A break the browser will reconnect on its own: degraded, but no second
    // connection of ours, which would leave two streams on one tab.
    first.readyState = 0
    first.onerror?.()
    expect(stream.state).toBe('degraded')
    expect(timers).toHaveLength(0)
    expect(sources).toHaveLength(1)

    // A refusal the browser will not retry -- an expired session -- is the one
    // case that needs an attempt of our own.
    first.readyState = 2
    first.onerror?.()
    expect(timers).toHaveLength(1)
    timers[0]?.()
    expect(sources).toHaveLength(2)
    expect(first.closed).toBe(true)
  })
})

describe('a stream on the browser itself', () => {
  const browserStream = () => {
    vi.useFakeTimers()
    const opened: { path: string; source: FakeEventSource }[] = []
    vi.stubGlobal(
      'EventSource',
      class extends FakeEventSource {
        constructor(path: string) {
          super()
          opened.push({ path, source: this })
        }
      },
    )
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    const stream = createLiveUpdateStream()
    onTestFinished(() => {
      stream.close()
      vi.stubGlobal('EventSource', undefined)
      vi.useRealTimers()
    })
    const show = (state: DocumentVisibilityState) => {
      visibility.mockReturnValue(state)
      document.dispatchEvent(new Event('visibilitychange'))
    }
    return { stream, opened, show }
  }

  it('connects again five seconds after a refusal', () => {
    const { opened } = browserStream()
    expect(opened.map(({ path }) => path)).toEqual(['/api/v1/updates'])
    const first = opened[0]?.source
    if (first) first.readyState = 2
    first?.onerror?.()
    vi.advanceTimersByTime(4_999)
    expect(opened).toHaveLength(1)
    vi.advanceTimersByTime(1)
    expect(opened).toHaveLength(2)
  })

  it('holds no connection while the tab is hidden', () => {
    const { stream, opened, show } = browserStream()
    opened[0]?.source.onopen?.()
    show('hidden')
    expect(opened[0]?.source.closed).toBe(true)
    expect(stream.state).toBe('connecting')
    show('visible')
    expect(opened).toHaveLength(2)
  })

  it('reads as down in a browser that has no event stream', () => {
    expect(globalThis.EventSource).toBeUndefined()
    expect(createLiveUpdateStream().state).toBe('degraded')
  })
})

// A tab whose visibility the test controls, with a stream that records what it opened.
const openBackgroundableStream = (options: { after?: string; hidden?: boolean } = {}) => {
  const sources: FakeEventSource[] = []
  const paths: string[] = []
  const timers = new Map<number, () => void>()
  let hidden = options.hidden ?? false
  const visibilityListeners = new Set<() => void>()
  // The same seams a bridge on this tab is given, so one flip reaches both.
  const visibility = {
    visible: () => !hidden,
    observeVisibility: (listener: () => void) => {
      visibilityListeners.add(listener)
      return () => visibilityListeners.delete(listener)
    },
  }
  const stream = createLiveUpdateStream({
    ...(options.after === undefined ? {} : { after: options.after }),
    open: (path) => {
      paths.push(path)
      const source = new FakeEventSource()
      sources.push(source)
      return source as unknown as EventSource
    },
    schedule: (run) => {
      const handle = timers.size + 100
      timers.set(handle, run)
      return handle
    },
    cancel: (handle) => timers.delete(handle),
    ...visibility,
  })
  const setHidden = (next: boolean) => {
    hidden = next
    for (const listener of [...visibilityListeners]) listener()
  }
  return { stream, sources, paths, timers, setHidden, visibility, visibilityListeners }
}

describe('a tab in the background (#2213)', () => {
  it('opens nothing while hidden at load and presents the page position once shown', () => {
    const { stream, sources, paths, setHidden } = openBackgroundableStream({
      after: 'e-12',
      hidden: true,
    })

    expect(sources).toHaveLength(0)
    expect(stream.state).toBe('connecting')
    setHidden(true)
    expect(sources).toHaveLength(0)

    setHidden(false)
    // A repeated visible event must not open a second stream on one tab.
    setHidden(false)
    expect(paths).toEqual(['/api/v1/updates?after=e-12'])
  })

  it('gives the connection back when hidden and resumes from the last frame it accepted', () => {
    const { stream, sources, paths, timers, setHidden } = openBackgroundableStream({
      after: 'e-3',
    })
    const received: LiveUpdate[] = []
    stream.subscribe((update) => received.push(update))
    const first = sources[0]
    first?.onopen?.()
    expect(stream.state).toBe('live')

    first?.emit('library', { sequence: 6, subject: null, topic: 'library' }, 'e-6')
    // A refused frame and an already-seen one name no position this tab saw.
    first?.emit('library', { sequence: 9, subject: null, topic: 'library', ready: 1 }, 'e-9')
    first?.emit('library', { sequence: 6, subject: null, topic: 'library' }, 'e-60')
    setHidden(true)
    expect(first?.closed).toBe(true)
    expect(stream.state).toBe('connecting')
    expect(stream.hasBeenLive).toBe(true)
    // A late error from the stream it gave back is no outage and no refusal.
    first?.onerror?.()
    expect(stream.state).toBe('connecting')
    expect(timers.size).toBe(0)
    expect(sources).toHaveLength(1)

    setHidden(false)
    expect(paths).toEqual(['/api/v1/updates?after=e-3', '/api/v1/updates?after=e-6'])

    // A resync is a frame like any other: a restarted server's position is the
    // one presented next.
    sources[1]?.emit('resync', { sequence: 0, subject: null, topic: 'resync' }, 'f-0')
    setHidden(true)
    setHidden(false)
    expect(paths.at(-1)).toBe('/api/v1/updates?after=f-0')
    expect(received.map((update) => update.sequence)).toEqual([6, 0])
  })

  it('presents no position when neither the page nor a frame named one', () => {
    const { paths, setHidden } = openBackgroundableStream()

    setHidden(true)
    setHidden(false)
    expect(paths).toEqual(['/api/v1/updates', '/api/v1/updates'])
  })

  it('URL-encodes the position it presents', () => {
    const { paths } = openBackgroundableStream({ after: 'a b&c=d' })

    expect(paths).toEqual(['/api/v1/updates?after=a%20b%26c%3Dd'])
  })

  it('cancels a pending refusal retry when hidden, and retries from the latest position', () => {
    const { stream, sources, paths, timers, setHidden } = openBackgroundableStream({
      after: 'e-1',
    })
    const first = sources[0]
    first?.emit('case', { sequence: 4, subject: CASE, topic: 'case' }, 'e-4')
    if (first) first.readyState = 2
    first?.onerror?.()
    expect(stream.state).toBe('degraded')
    expect(timers.size).toBe(1)

    setHidden(true)
    expect(timers.size).toBe(0)
    // A refusal is still an outage, and the tab still says so on return.
    expect(stream.state).toBe('degraded')
    expect(sources).toHaveLength(1)

    // Shown again, it connects at once rather than waiting out the retry.
    setHidden(false)
    expect(paths).toEqual(['/api/v1/updates?after=e-1', '/api/v1/updates?after=e-4'])

    const second = sources[1]
    second?.emit('activity', { sequence: 8, subject: null, topic: 'activity' }, 'e-8')
    if (second) second.readyState = 2
    second?.onerror?.()
    for (const run of [...timers.values()]) run()
    expect(paths.at(-1)).toBe('/api/v1/updates?after=e-8')
  })

  it('keeps an outage through the pause and goes live once its replacement opens', () => {
    const { stream, sources, paths, timers, setHidden } = openBackgroundableStream({
      after: 'e-1',
    })
    const first = sources[0]
    first?.onopen?.()
    first?.emit('library', { sequence: 5, subject: null, topic: 'library' }, 'e-5')
    // A break the browser would reconnect on its own, had the tab stayed visible.
    first?.onerror?.()
    expect(stream.state).toBe('degraded')

    setHidden(true)
    expect(stream.state).toBe('degraded')
    expect(first?.closed).toBe(true)
    expect(timers.size).toBe(0)
    expect(sources).toHaveLength(1)

    setHidden(false)
    expect(paths).toEqual(['/api/v1/updates?after=e-1', '/api/v1/updates?after=e-5'])
    expect(stream.state).toBe('degraded')
    sources[1]?.onopen?.()
    expect(stream.state).toBe('live')
  })

  it('stops observing visibility on close and opens nothing afterwards', () => {
    const { stream, sources, setHidden, visibilityListeners } = openBackgroundableStream({
      hidden: true,
    })
    const [listener] = visibilityListeners

    stream.close()
    expect(visibilityListeners.size).toBe(0)
    setHidden(false)
    listener?.()
    expect(sources).toHaveLength(0)
  })

  // A real stream on a tab, bridged to a query client by the real invalidation.
  const bridgeTab = (queryClient: QueryClient) => {
    const tab = openBackgroundableStream({ after: 'e-2' })
    const timers: (() => void)[] = []
    const stop = startOwnedLiveInvalidation(tab.stream, queryClient, {
      schedule: (run) => {
        timers.push(run)
        return timers.length
      },
      cancel: () => undefined,
      ...tab.visibility,
    })
    tab.sources[0]?.onopen?.()
    expect(tab.stream.state).toBe('live')
    onTestFinished(() => {
      stop()
      tab.stream.close()
    })
    return { ...tab, timers }
  }

  it('reads every surface on return without treating the pause as an outage', () => {
    const queryClient = new QueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries').mockResolvedValue(undefined)
    const cancelQueries = vi.spyOn(queryClient, 'cancelQueries')
    const { stream, sources, setHidden, timers } = bridgeTab(queryClient)

    setHidden(true)
    expect(stream.state).toBe('connecting')
    for (const run of timers.splice(0)) run()
    expect(cancelQueries).not.toHaveBeenCalled()
    expect(queryClient.getQueryData(preparationInvalidationDebtKey)).toBe(false)
    expect(invalidate).not.toHaveBeenCalled()

    // The foreground resync reads every surface before the stream reopens. That
    // read is as good as a live one, because the reopened stream replays from
    // the last position this tab saw, so nothing reads as an outage.
    setHidden(false)
    expect(sources).toHaveLength(2)
    expect(stream.state).toBe('connecting')
    for (const run of timers.splice(0)) run()
    const read = invalidate.mock.calls.map(([argument]) => argument?.queryKey)
    expect(read).toContainEqual(['review-preparation'])
    expect(read).toContainEqual(['library'])
    expect(queryClient.getQueryData(preparationInvalidationDebtKey)).toBe(false)
    sources[1]?.onopen?.()
    expect(stream.state).toBe('live')
    expect(queryClient.getQueryData(preparationInvalidationDebtKey)).toBe(false)
    expect(cancelQueries).not.toHaveBeenCalled()
  })

  it('keeps a preparation read begun while resuming when the stream goes live', async () => {
    const queryClient = new QueryClient()
    const cancelQueries = vi.spyOn(queryClient, 'cancelQueries')
    const { sources, setHidden } = bridgeTab(queryClient)
    setHidden(true)
    setHidden(false)

    let answer: (value: string) => void = () => undefined
    const read = queryClient.query({
      queryKey: ['review-preparation'],
      queryFn: () => new Promise<string>((resolve) => (answer = resolve)),
    })
    sources[1]?.onopen?.()
    answer('current')

    await expect(read).resolves.toBe('current')
    expect(cancelQueries).not.toHaveBeenCalled()
    expect(queryClient.getQueryData(preparationInvalidationDebtKey)).toBe(false)
  })

  it('owes preparation on return when the stream was down before the pause', () => {
    const queryClient = new QueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries').mockResolvedValue(undefined)
    const { stream, sources, setHidden, timers } = bridgeTab(queryClient)
    sources[0]?.onerror?.()
    expect(stream.state).toBe('degraded')
    // Only the return's own flush may book it from here.
    queryClient.setQueryData(preparationInvalidationDebtKey, false)

    setHidden(true)
    setHidden(false)
    expect(stream.state).toBe('degraded')
    for (const run of timers.splice(0)) run()
    const read = invalidate.mock.calls.map(([argument]) => argument?.queryKey)
    expect(read).not.toContainEqual(['review-preparation'])
    expect(read).toContainEqual(['library'])
    expect(queryClient.getQueryData(preparationInvalidationDebtKey)).toBe(true)

    sources[1]?.onopen?.()
    expect(stream.state).toBe('live')
    expect(invalidate.mock.calls.at(-1)?.[0]?.queryKey).toEqual(['review-preparation'])
  })

  it('still owes preparation when a tab that was live has lost its stream', () => {
    const queryClient = new QueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries').mockResolvedValue(undefined)
    const { stream, sources, timers } = bridgeTab(queryClient)
    const first = sources[0]
    first?.onerror?.()
    expect(stream.state).toBe('degraded')
    queryClient.setQueryData(preparationInvalidationDebtKey, false)

    first?.emit('preparation', { sequence: 3, subject: null, topic: 'preparation' }, 'e-3')
    for (const run of timers.splice(0)) run()
    expect(invalidate.mock.calls.map(([argument]) => argument?.queryKey)).not.toContainEqual([
      'review-preparation',
    ])
    expect(queryClient.getQueryData(preparationInvalidationDebtKey)).toBe(true)
  })

  // A tab whose stream has never opened, with an active preparation read.
  const unopenedTab = () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const tab = openBackgroundableStream({ after: 'e-2' })
    const timers: (() => void)[] = []
    const reads: { signal: AbortSignal; resolve: (value: string) => void }[] = []
    onTestFinished(
      new QueryObserver(client, {
        queryKey: ['review-preparation'],
        staleTime: Infinity,
        queryFn: ({ signal }) => new Promise<string>((resolve) => reads.push({ signal, resolve })),
      }).subscribe(() => undefined),
    )
    const stop = startOwnedLiveInvalidation(tab.stream, client, {
      schedule: (run) => timers.push(run),
      cancel: () => undefined,
      observeActivity: () => () => undefined,
      ...tab.visibility,
    })
    onTestFinished(() => {
      stop()
      tab.stream.close()
      client.clear()
    })
    return {
      ...tab,
      client,
      reads,
      debt: () => client.getQueryData(preparationInvalidationDebtKey),
      flush: () => timers.splice(0).forEach((run) => run()),
    }
  }

  it('replaces a preparation read begun before the stream first opened', async () => {
    const { client, sources, reads, debt } = unopenedTab()
    let librarySignal: AbortSignal | undefined
    void client
      .query({
        queryKey: ['library', 'all'],
        queryFn: ({ signal }) => {
          librarySignal = signal
          return new Promise<string>(() => undefined)
        },
      })
      .catch(() => undefined)
    await vi.waitFor(() => expect(librarySignal).toBeDefined())
    // Until the stream opens, that read is the only one the owner has.
    expect(reads.map((read) => read.signal.aborted)).toEqual([false])
    sources[0]?.onopen?.()
    await vi.waitFor(() => expect(reads).toHaveLength(2))
    expect(reads.map((read) => read.signal.aborted)).toEqual([true, false])
    expect(librarySignal?.aborted).toBe(false)
    expect(debt()).toBe(true)
    reads[1]?.resolve('read while live')
    await vi.waitFor(() => expect(debt()).toBe(false))
  })

  it('reads preparation on return while the stream has never opened', async () => {
    const { client, sources, reads, debt, setHidden, flush } = unopenedTab()
    sources[0]?.onerror?.()
    reads[0]?.resolve('first')
    await vi.waitFor(() =>
      expect(client.getQueryState(['review-preparation'])?.fetchStatus).toBe('idle'),
    )
    setHidden(true)
    setHidden(false)
    flush()
    expect(reads).toHaveLength(2)
    expect(debt()).toBe(false)
  })

  it('pays preparation owed from before the bridge started', () => {
    const client = new QueryClient()
    client.setQueryData(preparationInvalidationDebtKey, true)
    const read = vi.fn(() => new Promise<string>(() => undefined))
    const unsubscribe = new QueryObserver(client, {
      queryKey: ['review-preparation'],
      initialData: 'before',
      staleTime: Infinity,
      queryFn: read,
    }).subscribe(() => undefined)
    const stop = startOwnedLiveInvalidation(createLiveStream(), client)
    onTestFinished(() => {
      stop()
      unsubscribe()
      client.clear()
    })
    expect(read).toHaveBeenCalledTimes(1)
  })
})

describe('a tab the owner has stopped touching', () => {
  const start = () => {
    vi.useFakeTimers()
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const stream = createLiveStream()
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    const stop = startOwnedLiveInvalidation(stream, client)
    const observe = (queryKey: readonly string[]) => {
      const read = vi.fn(() => Promise.resolve('current'))
      onTestFinished(
        new QueryObserver(client, {
          queryKey,
          initialData: 'before',
          staleTime: Infinity,
          queryFn: read,
        }).subscribe(() => undefined),
      )
      return read
    }
    onTestFinished(() => {
      stop()
      client.clear()
      vi.useRealTimers()
    })
    return {
      stream,
      observe,
      pass: (milliseconds: number) => vi.advanceTimersByTimeAsync(milliseconds),
      show: (state: DocumentVisibilityState) => {
        visibility.mockReturnValue(state)
        document.dispatchEvent(new Event('visibilitychange'))
      },
    }
  }

  it.each([
    { topic: 'activity' as const, subject: null, queryKey: ['activity'] },
    { topic: 'case' as const, subject: CASE, queryKey: ['review-case', CASE] },
  ])('still reads a change to $topic at once', async ({ topic, subject, queryKey }) => {
    const { stream, observe, pass } = start()
    const read = observe(queryKey)
    await pass(ownerIdleMilliseconds)
    stream.announce({ sequence: 1, subject, topic })
    await pass(coalesceMilliseconds)
    expect(read).toHaveBeenCalledTimes(1)
  })

  it('reads preparation once per period, counted again from the owner returning', async () => {
    const { stream, observe, pass, show } = start()
    const read = observe(['review-preparation'])
    const burst = () => {
      for (const sequence of [1, 2, 3])
        stream.announce({ sequence, subject: null, topic: 'preparation' })
    }
    await pass(ownerIdleMilliseconds)
    burst()
    await pass(ownerIdleMilliseconds)
    expect(read).toHaveBeenCalledTimes(0)
    // Leaving and returning reads everything now and starts a new period.
    show('hidden')
    show('visible')
    await pass(ownerIdleMilliseconds)
    expect(read).toHaveBeenCalledTimes(1)
    burst()
    await pass(idlePreparationRefreshMilliseconds - ownerIdleMilliseconds)
    expect(read).toHaveBeenCalledTimes(1)
    await pass(coalesceMilliseconds)
    expect(read).toHaveBeenCalledTimes(2)
  })
})

describe('live invalidation', () => {
  it('releases observers, timers, and a nonsettling preparation read on teardown', async () => {
    const queryClient = new QueryClient()
    let aborted = false
    void queryClient
      .query({
        queryKey: ['review-preparation'],
        queryFn: ({ signal }) =>
          new Promise((_resolve, reject) => {
            signal.addEventListener('abort', () => {
              aborted = true
              reject(new DOMException('aborted', 'AbortError'))
            })
          }),
      })
      .catch(() => undefined)
    let updateStopped = false
    let stateStopped = false
    let activityStopped = false
    let visibilityStopped = false
    const canceled: number[] = []
    let updateListener: ((update: LiveUpdate) => void) | undefined
    const stream = {
      state: 'live' as const,
      subscribe: (listener: (update: LiveUpdate) => void) => {
        updateListener = listener
        return () => {
          updateStopped = true
        }
      },
      observeState: () => () => {
        stateStopped = true
      },
      close: () => undefined,
    }
    const stop = startOwnedLiveInvalidation(stream, queryClient, {
      schedule: () => 7,
      cancel: (handle) => canceled.push(handle),
      observeActivity: () => () => {
        activityStopped = true
      },
      observeVisibility: () => () => {
        visibilityStopped = true
      },
    })

    updateListener?.({ sequence: 1, subject: null, topic: 'activity' })
    stop()
    await vi.waitFor(() => expect(aborted).toBe(true))
    expect({ activityStopped, stateStopped, updateStopped, visibilityStopped }).toEqual({
      activityStopped: true,
      stateStopped: true,
      updateStopped: true,
      visibilityStopped: true,
    })
    expect(canceled).toEqual([7])
  })

  it('invalidates only the queries a topic names, never the whole Library', () => {
    expect(invalidationKeys({ sequence: 1, subject: CASE, topic: 'case' })).toEqual([
      ['review-case', CASE],
    ])
    // The load-bearing absence: one case changing must not rebuild Library.
    expect(invalidationKeys({ sequence: 1, subject: CASE, topic: 'case' })).not.toContainEqual([
      'library',
    ])
    expect(invalidationKeys({ sequence: 1, subject: null, topic: 'preparation' })).toEqual([
      ['review-preparation'],
      ['reviewer-spending'],
    ])
    expect(invalidationKeys({ sequence: 1, subject: null, topic: 'library' })).toEqual([
      ['library'],
      ['attention'],
      ['covers'],
      ['duplicates'],
      ['name-variants'],
      ['genres'],
      ['file-health'],
      ['file-census'],
      ['upgrade-notice'],
    ])
    expect(invalidationKeys({ sequence: 1, subject: null, topic: 'activity' })).toEqual([
      ['activity'],
      ['genres', 'works'],
    ])
    // Only a resync, which is the server admitting it cannot say what changed,
    // is answered by asking about everything.
    expect(invalidationKeys({ sequence: 1, subject: null, topic: 'resync' })).toHaveLength(14)
  })

  it('reads only cases again when many case frames were collapsed into one', () => {
    expect(invalidationKeys({ sequence: 1, subject: null, topic: 'case' })).toEqual([
      ['review-case'],
    ])
  })

  it('reads whether a restore point is kept again on a resync, and on no frame', () => {
    // Another browser's delete announces nothing, so a foreground return or a
    // reconnect is what tells this one (#2155).
    expect(invalidationKeys({ sequence: 1, subject: null, topic: 'resync' })).toContainEqual([
      'restore-point',
    ])
    for (const topic of ['preparation', 'library', 'activity'] as const)
      expect(invalidationKeys({ sequence: 1, subject: null, topic })).not.toContainEqual([
        'restore-point',
      ])
  })

  it('collapses a burst of announcements into one refetch of each distinct query', () => {
    const queryClient = new QueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries').mockResolvedValue(undefined)
    const timers: (() => void)[] = []
    const listeners: ((update: LiveUpdate) => void)[] = []
    const stream = {
      state: 'live' as const,
      subscribe(listener: (update: LiveUpdate) => void) {
        listeners.push(listener)
        return () => undefined
      },
      observeState: () => () => undefined,
      close: () => undefined,
    }
    const stop = startOwnedLiveInvalidation(stream, queryClient, {
      schedule: (run) => {
        timers.push(run)
        return timers.length
      },
      cancel: () => undefined,
    })

    // Fifty works finishing in one publication is the case that made polling
    // hurt. It must cost two refetches -- the page and the rail -- not fifty.
    for (let index = 0; index < 50; index += 1)
      for (const listener of listeners)
        listener({ sequence: index, subject: null, topic: 'library' })
    expect(invalidate).not.toHaveBeenCalled()
    timers[0]?.()

    expect(invalidate.mock.calls.map(([argument]) => argument?.queryKey)).toEqual([
      ['library'],
      ['attention'],
      ['covers'],
      ['duplicates'],
      ['name-variants'],
      ['genres'],
      ['file-health'],
      ['file-census'],
      ['upgrade-notice'],
    ])
    stop()
  })

  it('defers eviction when the tab hides between a case frame and its flush', () => {
    const tab = collectionHarness()
    const key = ['review-case', CASE]
    tab.client.setQueryData(key, 'earlier detail')
    tab.send({ sequence: 1, topic: 'case', subject: CASE })
    tab.hide()
    tab.flushCoalesced()
    expect(tab.client.getQueryData(key)).toBe('earlier detail')
    tab.show()
    tab.flushCoalesced()
    expect(tab.client.getQueryData(key)).toBeUndefined()
  })

  it('does no hidden-tab work and takes one snapshot-authoritative foreground resync', () => {
    const queryClient = new QueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries').mockResolvedValue(undefined)
    const timers: (() => void)[] = []
    const listeners: ((update: LiveUpdate) => void)[] = []
    let hidden = true
    let visibilityListener: (() => void) | undefined
    const stream = {
      state: 'live' as const,
      subscribe(listener: (update: LiveUpdate) => void) {
        listeners.push(listener)
        return () => undefined
      },
      observeState: () => () => undefined,
      close: () => undefined,
    }
    const stop = startOwnedLiveInvalidation(stream, queryClient, {
      schedule: (run) => {
        timers.push(run)
        return timers.length
      },
      cancel: () => undefined,
      visible: () => !hidden,
      observeVisibility: (listener) => {
        visibilityListener = listener
        return () => undefined
      },
    })

    for (const listener of listeners) listener({ sequence: 4, subject: null, topic: 'library' })
    expect(invalidate).not.toHaveBeenCalled()
    expect(timers).toHaveLength(0)

    hidden = false
    visibilityListener?.()
    visibilityListener?.()
    expect(timers).toHaveLength(1)
    timers[0]?.()
    expect(invalidate.mock.calls.map(([argument]) => argument?.queryKey)).toEqual([
      ['review-preparation'],
      ['reviewer-spending'],
      ['library'],
      ['attention'],
      ['covers'],
      ['duplicates'],
      ['name-variants'],
      ['genres'],
      ['file-health'],
      ['file-census'],
      ['upgrade-notice'],
      ['restore-point'],
      ['activity'],
      ['review-case'],
    ])
    stop()
  })

  it('defers an untouched foreground burst and reads what it deferred once on owner input', () => {
    const queryClient = new QueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries').mockResolvedValue(undefined)
    const timers = new Map<number, { delay: number; run: () => void }>()
    const listeners: ((update: LiveUpdate) => void)[] = []
    let nextTimer = 0
    let now = 0
    const stream = {
      state: 'live' as const,
      subscribe(listener: (update: LiveUpdate) => void) {
        listeners.push(listener)
        return () => undefined
      },
      observeState: () => () => undefined,
      close: () => undefined,
    }
    const stop = startOwnedLiveInvalidation(stream, queryClient, {
      schedule: (run, delay) => {
        nextTimer += 1
        timers.set(nextTimer, { delay, run })
        return nextTimer
      },
      cancel: (handle) => void timers.delete(handle),
      now: () => now,
      observeVisibility: () => () => undefined,
    })

    now = ownerIdleMilliseconds
    for (const listener of listeners) listener({ sequence: 1, subject: null, topic: 'library' })
    expect(invalidate).not.toHaveBeenCalled()
    expect(timers).toHaveLength(1)

    document.dispatchEvent(new WheelEvent('wheel'))
    expect(timers).toHaveLength(1)
    const queued = [...timers.entries()][0]
    expect(queued?.[1].delay).toBe(120)
    if (queued) {
      timers.delete(queued[0])
      queued[1].run()
    }
    // Case and Activity frames are never deferred while idle, so their reads
    // are already current and owner input does not read them again (#2117).
    expect(invalidate.mock.calls.map(([argument]) => argument?.queryKey)).toEqual([
      ['review-preparation'],
      ['reviewer-spending'],
      ['library'],
      ['attention'],
      ['covers'],
      ['duplicates'],
      ['name-variants'],
      ['genres'],
      ['file-health'],
      ['file-census'],
      ['upgrade-notice'],
    ])
    stop()
  })

  it('keeps Library debt after the periodic preparation refresh until owner input', () => {
    const queryClient = new QueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries').mockResolvedValue(undefined)
    const timers = new Map<number, () => void>()
    const listeners: ((update: LiveUpdate) => void)[] = []
    let nextTimer = 0
    let now = 0
    let activityListener: (() => void) | undefined
    const stream = {
      state: 'live' as const,
      subscribe(listener: (update: LiveUpdate) => void) {
        listeners.push(listener)
        return () => undefined
      },
      observeState: () => () => undefined,
      close: () => undefined,
    }
    const stop = startOwnedLiveInvalidation(stream, queryClient, {
      schedule: (run) => {
        nextTimer += 1
        timers.set(nextTimer, run)
        return nextTimer
      },
      cancel: (handle) => void timers.delete(handle),
      now: () => now,
      observeActivity: (listener) => {
        activityListener = listener
        return () => undefined
      },
      observeVisibility: () => () => undefined,
    })

    now = ownerIdleMilliseconds
    for (const listener of listeners) listener({ sequence: 1, subject: null, topic: 'library' })
    const periodic = [...timers.entries()][0]
    expect(periodic).toBeDefined()
    if (periodic) {
      timers.delete(periodic[0])
      periodic[1]()
    }
    const preparationFlush = [...timers.entries()][0]
    expect(preparationFlush).toBeDefined()
    if (preparationFlush) {
      timers.delete(preparationFlush[0])
      preparationFlush[1]()
    }
    expect(invalidate.mock.calls.map(([argument]) => argument?.queryKey)).toEqual([
      ['review-preparation'],
    ])

    invalidate.mockClear()
    activityListener?.()
    const resync = [...timers.entries()][0]
    expect(resync).toBeDefined()
    if (resync) {
      timers.delete(resync[0])
      resync[1]()
    }
    // The monthly limit's figures were deferred with preparation's.
    expect(invalidate.mock.calls.map(([argument]) => argument?.queryKey)).toEqual([
      ['reviewer-spending'],
      ['library'],
      ['attention'],
      ['covers'],
      ['duplicates'],
      ['name-variants'],
      ['genres'],
      ['file-health'],
      ['file-census'],
      ['upgrade-notice'],
    ])
    stop()
  })

  it.each([
    {
      expected: [['review-case', CASE]],
      topic: 'case' as const,
    },
    {
      expected: [['activity'], ['genres', 'works']],
      topic: 'activity' as const,
    },
  ])('keeps idle-visible $topic invalidation immediate', ({ expected, topic }) => {
    const queryClient = new QueryClient()
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries').mockResolvedValue(undefined)
    const timers: (() => void)[] = []
    const listeners: ((update: LiveUpdate) => void)[] = []
    const stream = {
      state: 'live' as const,
      subscribe(listener: (update: LiveUpdate) => void) {
        listeners.push(listener)
        return () => undefined
      },
      observeState: () => () => undefined,
      close: () => undefined,
    }
    const stop = startOwnedLiveInvalidation(stream, queryClient, {
      schedule: (run) => {
        timers.push(run)
        return timers.length
      },
      cancel: () => undefined,
      now: () => ownerIdleMilliseconds,
      observeActivity: () => () => undefined,
      observeVisibility: () => () => undefined,
    })

    for (const listener of listeners)
      listener({ sequence: 1, subject: topic === 'case' ? CASE : null, topic })
    expect(invalidate).not.toHaveBeenCalled()
    expect(timers).toHaveLength(1)
    timers[0]?.()
    expect(invalidate.mock.calls.map(([argument]) => argument?.queryKey)).toEqual(expected)
    stop()
  })
})

describe('a changed work nothing holds (#2117)', () => {
  const OTHER = `review_case_${'b'.repeat(64)}`
  const PINNED = `review_case_${'c'.repeat(64)}`
  const harness = () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const timers: (() => void)[] = []
    const listeners: ((update: LiveUpdate) => void)[] = []
    let visibilityListener: (() => void) | undefined
    let hidden = false
    const stream = {
      state: 'live' as const,
      subscribe(listener: (update: LiveUpdate) => void) {
        listeners.push(listener)
        return () => undefined
      },
      observeState: () => () => undefined,
      close: () => undefined,
    }
    const stop = startOwnedLiveInvalidation(stream, queryClient, {
      schedule: (run) => {
        timers.push(run)
        return timers.length
      },
      cancel: () => undefined,
      visible: () => !hidden,
      observeVisibility: (listener) => {
        visibilityListener = listener
        return () => undefined
      },
      observeActivity: () => () => undefined,
    })
    onTestFinished(stop)
    const reads: string[] = []
    const seed = (id: string) => {
      queryClient.setQueryData(['review-case', id], { id })
      queryClient.setQueryData(['review-case', id, 'evidence'], { id })
    }
    const options = (id: string) => ({
      queryKey: ['review-case', id],
      queryFn: () => {
        reads.push(id)
        return Promise.resolve({ id })
      },
    })
    const cached = (key: readonly unknown[]) =>
      queryClient.getQueryCache().find({ queryKey: key, exact: true })
    const announce = (update: LiveUpdate) => {
      for (const listener of listeners) listener(update)
      timers.splice(0).forEach((run) => run())
    }
    const returnToTab = () => {
      hidden = true
      visibilityListener?.()
      hidden = false
      visibilityListener?.()
      timers.splice(0).forEach((run) => run())
    }
    return { queryClient, seed, options, cached, announce, returnToTab, reads }
  }

  it('drops an unheld detail on its case frame and keeps everything else', () => {
    const h = harness()
    h.seed(CASE)
    h.seed(OTHER)
    h.announce({ sequence: 1, subject: CASE, topic: 'case' })
    expect(h.cached(['review-case', CASE])).toBeUndefined()
    // Its other reads, and other works, are only marked stale as before.
    expect(h.cached(['review-case', CASE, 'evidence'])?.state.isInvalidated).toBe(true)
    expect(h.cached(['review-case', OTHER])?.state.isInvalidated).toBe(false)
  })

  it('drops every unheld detail on a resync, and keeps and reads the one on screen', async () => {
    const h = harness()
    h.seed(CASE)
    h.seed(OTHER)
    const unsubscribe = new QueryObserver(h.queryClient, h.options(OTHER)).subscribe(
      () => undefined,
    )
    onTestFinished(unsubscribe)
    const shown = h.cached(['review-case', OTHER])
    h.returnToTab()
    expect(h.cached(['review-case', CASE])).toBeUndefined()
    expect(h.cached(['review-case', OTHER])).toBe(shown)
    await vi.waitFor(() => expect(h.reads).toEqual([OTHER]))
  })

  it('drops a warming read nothing holds while it is still in flight', async () => {
    const h = harness()
    let finish: (() => void) | undefined
    prefetchBackgroundQuery(h.queryClient, {
      queryKey: ['review-case', CASE],
      queryFn: () =>
        new Promise<{ id: string }>((resolve) => (finish = () => resolve({ id: CASE }))),
    })
    await vi.waitFor(() => expect(finish).toBeDefined())
    expect(h.cached(['review-case', CASE])?.state.fetchStatus).toBe('fetching')
    h.announce({ sequence: 1, subject: CASE, topic: 'case' })
    expect(h.cached(['review-case', CASE])).toBeUndefined()
    finish?.()
  })

  it.each([
    [
      'its case frame',
      (h: ReturnType<typeof harness>) => h.announce({ sequence: 1, subject: CASE, topic: 'case' }),
    ],
    ['a resync', (h: ReturnType<typeof harness>) => h.returnToTab()],
  ])('keeps an awaited read nothing holds through %s, and it resolves', async (_, land) => {
    const h = harness()
    let finish: (() => void) | undefined
    const awaited = h.queryClient.query({
      queryKey: ['review-case', CASE],
      queryFn: () =>
        new Promise<{ id: string }>((resolve) => (finish = () => resolve({ id: CASE }))),
      staleTime: 0,
    })
    await vi.waitFor(() => expect(finish).toBeDefined())
    const read = h.cached(['review-case', CASE])
    expect(read?.getObserversCount()).toBe(0)
    land(h)
    expect(h.cached(['review-case', CASE])).toBe(read)
    finish?.()
    await expect(awaited).resolves.toEqual({ id: CASE })
  })

  it('never drops a pinned decision read on a case frame or a resync', async () => {
    const h = harness()
    h.seed(PINNED)
    const pinned = h.cached(['review-case', PINNED])
    let acknowledge: (() => void) | undefined
    const submitted = submitDecisionCase(
      h.queryClient,
      PINNED,
      () =>
        new Promise((resolve) => {
          acknowledge = () =>
            resolve({
              confirmation: { status: 'unavailable' },
            } as unknown as Awaited<ReturnType<Parameters<typeof submitDecisionCase>[2]>>)
        }),
    )
    // Submitted: the exact read is pinned by a disabled observer until it settles.
    await vi.waitFor(() => expect(acknowledge).toBeDefined())
    expect(pinned?.getObserversCount()).toBe(1)
    h.announce({ sequence: 1, subject: PINNED, topic: 'case' })
    h.returnToTab()
    expect(h.cached(['review-case', PINNED])).toBe(pinned)
    acknowledge?.()
    await submitted
  })
})

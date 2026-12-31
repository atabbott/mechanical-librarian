import type { Query } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { startLiveInvalidation } from '../src/liveInvalidation'
import { createLiveStream } from './fixtures'
import { mountBackgroundWork, hasBackgroundDebt, useRequiredQuery } from '../src/queryWork'
import {
  InfiniteQueryObserver,
  QueryClient,
  QueryObserver,
  onlineManager,
  focusManager,
} from '@tanstack/react-query'
import { expect, it, onTestFinished, vi } from 'vitest'
import {
  holdBackgroundQuery,
  invalidateForegroundQueries,
  invalidateBackgroundQueries,
  prefetchBackgroundQuery,
  promoteRequiredRead,
  queryWorkClass,
  runRequiredRead,
} from '../src/queryWork'

it('retains the actual paused fetch class and promotes only background work', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.mount()
  const dispose = mountBackgroundWork(client)
  const reads: { role: string; signal: AbortSignal; resolve: (value: string) => void }[] = []
  const key = ['priority-read']
  const options = {
    queryKey: key,
    initialData: 'retained',
    staleTime: Infinity,
    queryFn: (context: {
      client: QueryClient
      queryKey: readonly unknown[]
      signal: AbortSignal
    }) =>
      new Promise<string>((resolve) =>
        reads.push({ role: queryWorkClass(context), signal: context.signal, resolve }),
      ),
  }
  const observer = new QueryObserver(client, options)
  const stop = observer.subscribe(() => undefined)
  onTestFinished(() => {
    onlineManager.setOnline(true)
    stop()
    dispose()
    client.unmount()
    client.clear()
  })
  onlineManager.setOnline(false)
  await invalidateBackgroundQueries(client, { queryKey: key })
  expect(client.getQueryState(key)?.fetchStatus).toBe('paused')
  expect(reads).toHaveLength(0)
  onlineManager.setOnline(true)
  await new Promise((resolve) => setTimeout(resolve, 0))
  expect(reads.map((read) => read.role)).toEqual(['background'])
  const promoted = promoteRequiredRead(client, key)
  await new Promise((resolve) => setTimeout(resolve, 0))
  expect(reads[0]?.signal.aborted).toBe(true)
  expect(reads.map((read) => read.role)).toEqual(['background', 'foreground'])
  const joined = invalidateBackgroundQueries(client, { queryKey: key })
  expect(reads).toHaveLength(2)
  expect(reads[1]?.signal.aborted).toBe(false)
  reads[1]?.resolve('foreground result')
  await promoted
  await joined
  reads[0]?.resolve('late obsolete result')
  await Promise.resolve()
  expect(client.getQueryData(key)).toBe('foreground result')
})

it.each([['activity'], ['policy', 'transition'], ['reviewer-access'], ['review-preparation']])(
  'keeps one completion obligation for held background ticks on %j',
  async (...key) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const timers = new Map<number, () => void>()
    let serial = 0
    const dispose = mountBackgroundWork(client, {
      schedule: (run) => {
        timers.set(++serial, run)
        return serial
      },
      cancel: (handle) => {
        timers.delete(handle)
      },
    })
    const reads: {
      resolve: (value: string) => void
      reject: (error: Error) => void
      signal: AbortSignal
    }[] = []
    const observer = new QueryObserver(client, {
      queryKey: key,
      initialData: 'initial',
      staleTime: Infinity,
      queryFn: ({ signal }) =>
        new Promise<string>((resolve, reject) => reads.push({ resolve, reject, signal })),
    })
    const stop = observer.subscribe(() => undefined)
    onTestFinished(() => {
      stop()
      dispose()
      client.clear()
    })
    const query = client.getQueryCache().find({ queryKey: key, exact: true })
    if (!query) throw new Error('query required')
    const first = invalidateBackgroundQueries(client, { queryKey: key })
    for (let i = 0; i < 10; i += 1) void invalidateBackgroundQueries(client, { queryKey: key })
    expect(reads).toHaveLength(1)
    expect(reads[0]?.signal.aborted).toBe(false)
    client.setQueryData(key, 'manual publication')
    expect(hasBackgroundDebt(client, query)).toBe(true)
    expect(query.state.isInvalidated).toBe(true)
    reads[0]?.resolve('before ticks')
    await first
    expect(timers.size).toBe(1)
    for (const run of timers.values()) run()
    timers.clear()
    expect(reads).toHaveLength(2)
    expect(hasBackgroundDebt(client, query)).toBe(false)
    void invalidateBackgroundQueries(client, { queryKey: key })
    reads[1]?.reject(new Error('unavailable'))
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(query.state.status).toBe('error')
    expect(query.state.isInvalidated).toBe(true)
    expect(hasBackgroundDebt(client, query)).toBe(false)
    expect(timers.size).toBe(0)
    const retry = invalidateBackgroundQueries(client, { queryKey: key })
    expect(reads).toHaveLength(3)
    reads[2]?.resolve('new event confirmed')
    await retry
    expect(query.state.data).toBe('new event confirmed')
  },
)

it('retains hidden debt and never transfers it to a same-key replacement', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  let visible = true
  let visibility: () => void = () => undefined
  const timers = new Map<number, () => void>()
  let serial = 0
  const dispose = mountBackgroundWork(client, {
    visible: () => visible,
    observeVisibility: (listener) => {
      visibility = listener
      return () => undefined
    },
    schedule: (run) => {
      timers.set(++serial, run)
      return serial
    },
    cancel: (handle) => {
      timers.delete(handle)
    },
  })
  let resolve!: (value: string) => void
  const key = ['activity', 'hidden']
  const observer = new QueryObserver(client, {
    queryKey: key,
    initialData: 'initial',
    staleTime: Infinity,
    queryFn: () =>
      new Promise<string>((settle) => {
        resolve = settle
      }),
  })
  const stop = observer.subscribe(() => undefined)
  onTestFinished(() => {
    stop()
    dispose()
    client.clear()
  })
  const query = client.getQueryCache().find({ queryKey: key, exact: true })
  if (!query) throw new Error('query required')
  const pending = invalidateBackgroundQueries(client, { queryKey: key })
  void invalidateBackgroundQueries(client, { queryKey: key })
  visible = false
  resolve('old success')
  await pending
  expect(hasBackgroundDebt(client, query)).toBe(true)
  expect(timers.size).toBe(0)
  stop()
  expect(query.state.isInvalidated).toBe(true)
  client.removeQueries({ queryKey: key, exact: true })
  client.setQueryData(key, 'replacement')
  visible = true
  visibility()
  await Promise.resolve()
  expect(timers.size).toBe(0)
  expect(client.getQueryData(key)).toBe('replacement')
})

it('keeps a foreground read across stream replacement and cancels it only at final owner teardown', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  let signal!: AbortSignal
  const pending = client
    .query({
      queryKey: ['review-preparation'],
      queryFn: (context) => {
        signal = context.signal
        return new Promise<string>(() => undefined)
      },
    })
    .catch(() => undefined)
  const dispose = mountBackgroundWork(client)
  const stopFirst = startLiveInvalidation(createLiveStream(), client)
  stopFirst()
  expect(signal.aborted).toBe(false)
  const stopSecond = startLiveInvalidation(createLiveStream(), client)
  stopSecond()
  expect(signal.aborted).toBe(false)
  dispose()
  await pending
  expect(signal.aborted).toBe(true)
  expect(client.getQueryState(['review-preparation'])?.isInvalidated).toBe(true)
  client.clear()
})

it('samples four observers once, preserves cadence after errors, and ignores manual cache writes', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(10_000)
  focusManager.setFocused(true)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const dispose = mountBackgroundWork(client)
  const reads: { resolve: (value: string) => void; reject: (error: Error) => void }[] = []
  const options = {
    queryKey: ['sampled-status'],
    initialData: 'initial',
    staleTime: Infinity,
    queryFn: () => new Promise<string>((resolve, reject) => reads.push({ resolve, reject })),
    refetchInterval: 1_500,
  }
  const hooks = Array.from({ length: 4 }, () => renderHook(() => useRequiredQuery(options, client)))
  onTestFinished(() => {
    hooks.forEach((hook) => hook.unmount())
    dispose()
    client.clear()
    focusManager.setFocused(undefined)
    vi.useRealTimers()
  })
  await act(() => vi.advanceTimersByTimeAsync(1_500))
  expect(reads).toHaveLength(1)
  await act(() => vi.advanceTimersByTimeAsync(6_000))
  expect(reads).toHaveLength(1)
  const query = client.getQueryCache().find({ queryKey: options.queryKey })
  expect(query).toBeDefined()
  if (!query) throw new Error('missing sampled query')
  expect(hasBackgroundDebt(client, query)).toBe(false)
  await act(async () => {
    reads[0]?.resolve('native')
    await Promise.resolve()
  })
  await act(() => vi.advanceTimersByTimeAsync(1_000))
  await act(() => client.setQueryData(options.queryKey, 'manual'))
  await act(() => vi.advanceTimersByTimeAsync(500))
  expect(reads).toHaveLength(2)
  await act(async () => {
    reads[1]?.reject(new Error('temporary'))
    await Promise.resolve()
  })
  await act(() => vi.advanceTimersByTimeAsync(1_499))
  expect(reads).toHaveLength(2)
  await act(() => vi.advanceTimersByTimeAsync(1))
  expect(reads).toHaveLength(3)
  await act(async () => {
    reads[2]?.resolve('recovered')
    await Promise.resolve()
  })
  focusManager.setFocused(false)
  await act(() => vi.advanceTimersByTimeAsync(3_000))
  expect(reads).toHaveLength(3)
  focusManager.setFocused(true)
  await act(() => vi.advanceTimersByTimeAsync(1_500))
  expect(reads).toHaveLength(4)
  hooks.forEach((hook) => hook.unmount())
  await act(() => vi.advanceTimersByTimeAsync(6_000))
  expect(reads).toHaveLength(4)
})

it('lets the shortest observer cadence satisfy slower status samplers', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(10_000)
  focusManager.setFocused(true)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const dispose = mountBackgroundWork(client)
  const read = vi.fn(async () => 'status')
  const options = {
    queryKey: ['unequal-status'],
    queryFn: read,
    initialData: 'initial',
    staleTime: Infinity,
  }
  const fast = renderHook(() => useRequiredQuery({ ...options, refetchInterval: 1_000 }, client))
  const slow = renderHook(() => useRequiredQuery({ ...options, refetchInterval: 1_500 }, client))
  onTestFinished(() => {
    fast.unmount()
    slow.unmount()
    dispose()
    client.clear()
    focusManager.setFocused(undefined)
    vi.useRealTimers()
  })
  await act(() => vi.advanceTimersByTimeAsync(3_000))
  expect(read).toHaveBeenCalledTimes(3)
  fast.unmount()
  await act(() => vi.advanceTimersByTimeAsync(1_499))
  expect(read).toHaveBeenCalledTimes(3)
  await act(() => vi.advanceTimersByTimeAsync(1))
  expect(read).toHaveBeenCalledTimes(4)
})

it('reevaluates a dynamic sampling interval without manual writes postponing its cadence', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(10_000)
  focusManager.setFocused(true)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const dispose = mountBackgroundWork(client)
  let enabled = false
  const read = vi.fn(async () => 'status')
  const options = {
    queryKey: ['dynamic-status'],
    queryFn: read,
    initialData: 'initial',
    staleTime: Infinity,
    refetchInterval: () => (enabled ? 1_500 : false),
  }
  const hook = renderHook(() => useRequiredQuery(options, client))
  onTestFinished(() => {
    hook.unmount()
    dispose()
    client.clear()
    focusManager.setFocused(undefined)
    vi.useRealTimers()
  })
  await act(() => vi.advanceTimersByTimeAsync(3_000))
  expect(read).not.toHaveBeenCalled()
  enabled = true
  await act(() => client.setQueryData(options.queryKey, 'interval enabled'))
  await act(() => vi.advanceTimersByTimeAsync(1_000))
  await act(() => client.setQueryData(options.queryKey, 'manual'))
  await act(() => vi.advanceTimersByTimeAsync(500))
  expect(read).toHaveBeenCalledTimes(1)
  // A stream-state closure can disable an already scheduled tick without a
  // query publication or observer-option change. That tick must recheck it.
  enabled = false
  await act(() => vi.advanceTimersByTimeAsync(3_000))
  expect(read).toHaveBeenCalledTimes(1)
  hook.unmount()
  enabled = true
  await act(() => client.setQueryData(options.queryKey, 'after-unmount'))
  await act(() => vi.advanceTimersByTimeAsync(3_000))
  expect(read).toHaveBeenCalledTimes(1)
})

it('promotes a cold background command-result read before native invalidation', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const dispose = mountBackgroundWork(client)
  const reads: { role: string; signal: AbortSignal; resolve: (value: string) => void }[] = []
  const key = ['review-case', 'command-result']
  const observer = new QueryObserver(client, {
    queryKey: key,
    enabled: false,
    queryFn: (context) =>
      new Promise<string>((resolve) =>
        reads.push({ role: queryWorkClass(context), signal: context.signal, resolve }),
      ),
  })
  const stop = observer.subscribe(() => undefined)
  const query = client.getQueryCache().find({ queryKey: key })
  if (!query) throw new Error('missing command result query')
  const meta: NonNullable<Query['state']['fetchMeta']> & { ownerWorkClass: 'background' } = {
    ownerWorkClass: 'background',
  }
  const old = query.fetch(undefined, { meta }).catch(() => undefined)
  observer.setOptions({ ...observer.options, enabled: true })
  onTestFinished(() => {
    stop()
    dispose()
    client.clear()
  })
  const refreshed = invalidateForegroundQueries(client, { queryKey: key })
  await new Promise((resolve) => setTimeout(resolve, 0))
  expect(reads.map((read) => read.role)).toEqual(['background', 'foreground'])
  expect(reads[0]?.signal.aborted).toBe(true)
  reads[1]?.resolve('required result')
  await refreshed
  reads[0]?.resolve('late background')
  await old
  expect(client.getQueryData(key)).toBe('required result')
})

const prefetchable = () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const dispose = mountBackgroundWork(client)
  const reads: { role: string; signal: AbortSignal; resolve: (value: string) => void }[] = []
  const options = {
    queryKey: ['review-case', 'intent'],
    queryFn: (context: {
      client: QueryClient
      queryKey: readonly unknown[]
      signal: AbortSignal
    }) =>
      new Promise<string>((resolve) =>
        reads.push({ role: queryWorkClass(context), signal: context.signal, resolve }),
      ),
  }
  onTestFinished(() => {
    dispose()
    client.clear()
  })
  return { client, reads, options }
}

it('prefetches only a key nothing is reading yet', () => {
  const { client, reads, options } = prefetchable()
  const stop = new QueryObserver(client, { ...options, enabled: false }).subscribe(() => undefined)
  prefetchBackgroundQuery(client, options)
  expect(reads).toHaveLength(0)
  stop()
  prefetchBackgroundQuery(client, options)
  prefetchBackgroundQuery(client, options)
  expect(reads.map((read) => read.role)).toEqual(['background'])
})

it('promotes an in-flight prefetch when a required read of its key mounts', async () => {
  const { client, reads, options } = prefetchable()
  prefetchBackgroundQuery(client, options)
  const hook = renderHook(() => useRequiredQuery(options, client))
  onTestFinished(() => hook.unmount())
  await act(() => new Promise((resolve) => setTimeout(resolve, 0)))
  expect(reads.map((read) => read.role)).toEqual(['background', 'foreground'])
  expect(reads[0]?.signal.aborted).toBe(true)
  await act(async () => reads[1]?.resolve('required result'))
  await waitFor(() => expect(hook.result.current.data).toBe('required result'))
})

// Four refreshes an event asked for that used to be dropped (#2754). Each read
// is answered by hand, so a test says which one had begun before the event.
const answered = () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const timers = new Map<number, () => void>()
  let serial = 0
  const dispose = mountBackgroundWork(client, {
    schedule: (run) => {
      timers.set(++serial, run)
      return serial
    },
    cancel: (handle) => {
      timers.delete(handle)
    },
  })
  const reads: { page: unknown; signal: AbortSignal; answer: (value: string) => Promise<void> }[] =
    []
  const queryFn = ({ pageParam, signal }: { pageParam?: unknown; signal: AbortSignal }) =>
    new Promise<string>((resolve) =>
      reads.push({
        page: pageParam,
        signal,
        answer: async (value) => {
          resolve(value)
          await new Promise((settled) => setTimeout(settled, 0))
        },
      }),
    )
  onTestFinished(() => {
    dispose()
    client.clear()
  })
  return {
    client,
    reads,
    queryFn,
    // The coalescing delay passes.
    settle: async () => {
      const due = [...timers.values()]
      timers.clear()
      for (const run of due) run()
      await new Promise((settled) => setTimeout(settled, 0))
    },
  }
}

it.each([
  ['a live event', 'event'],
  ['a bounded frame', 'frame'],
  ['a remount', 'remount'],
])(
  'refreshes the first page again when Load more replaced a refresh begun by %s',
  async (_, by) => {
    const { client, reads, queryFn, settle } = answered()
    const key = ['attention', by]
    client.setQueryData(key, { pages: ['old'], pageParams: [0] })
    const observe = () =>
      new InfiniteQueryObserver(client, {
        queryKey: key,
        queryFn,
        initialPageParam: 0,
        staleTime: Infinity,
        getNextPageParam: (_last: string, all: string[]) => all.length,
      })
    let observer = observe()
    let stop = observer.subscribe(() => undefined)
    onTestFinished(() => stop())
    if (by === 'remount') {
      stop()
      await invalidateBackgroundQueries(client, { queryKey: key })
      observer = observe()
      stop = observer.subscribe(() => undefined)
    } else if (by === 'frame') {
      await invalidateBackgroundQueries(client, { queryKey: key, refetchType: 'none' })
      void observer.refetch()
    } else void invalidateBackgroundQueries(client, { queryKey: key })
    expect(reads.map((read) => read.page)).toEqual([0])

    void observer.fetchNextPage()
    await vi.waitFor(() => expect(reads.map((read) => read.page)).toEqual([0, 1]))
    await reads[1]?.answer('second page')
    expect(client.getQueryState(key)?.isInvalidated).toBe(true)
    await settle()

    expect(reads.map((read) => read.page)).toEqual([0, 1, 0])
    await reads[2]?.answer('new')
    await reads[3]?.answer('second page, new')
    expect(client.getQueryData(key)).toEqual({
      pages: ['new', 'second page, new'],
      pageParams: [0, 1],
    })
    expect(client.getQueryState(key)?.isInvalidated).toBe(false)
    await settle()
    expect(reads).toHaveLength(4)
  },
)

it.each([
  ['an event', invalidateBackgroundQueries],
  ["the owner's own change", invalidateForegroundQueries],
])('keeps a prefetch stale when %s arrives while it reads', async (_, invalidate) => {
  const { client, reads, queryFn, settle } = answered()
  const options = { queryKey: ['prefetched'], queryFn, staleTime: Infinity }
  prefetchBackgroundQuery(client, options)
  await vi.waitFor(() => expect(reads).toHaveLength(1))
  await invalidate(client, { queryKey: ['prefetched'] })
  await reads[0]?.answer('before the event')
  await settle()
  expect(client.getQueryState(['prefetched'])?.isInvalidated).toBe(true)
  expect(reads).toHaveLength(1)

  const stop = new QueryObserver(client, options).subscribe(() => undefined)
  onTestFinished(stop)
  await vi.waitFor(() => expect(reads).toHaveLength(2))
  await reads[1]?.answer('after the event')
  expect(client.getQueryData(['prefetched'])).toBe('after the event')
  expect(client.getQueryState(['prefetched'])?.isInvalidated).toBe(false)
})

it('reads again when a page opens on a prefetch an event overtook', async () => {
  const { client, reads, queryFn, settle } = answered()
  const options = { queryKey: ['opened'], queryFn, staleTime: Infinity }
  prefetchBackgroundQuery(client, options)
  await vi.waitFor(() => expect(reads).toHaveLength(1))
  await invalidateBackgroundQueries(client, { queryKey: ['opened'] })
  const stop = new QueryObserver(client, options).subscribe(() => undefined)
  onTestFinished(stop)
  await reads[0]?.answer('before the event')
  await settle()
  expect(reads).toHaveLength(2)
  await reads[1]?.answer('after the event')
  expect(client.getQueryData(['opened'])).toBe('after the event')
})

it.each([
  ['after', false],
  ['before', true],
])(
  'reads again when a view is switched back on %s its overtaken read ends',
  async (_, switchedFirst) => {
    const { client, reads, queryFn, settle } = answered()
    const options = { queryKey: ['history'], queryFn, initialData: 'old', staleTime: Infinity }
    const observer = new QueryObserver(client, options)
    const stop = observer.subscribe(() => undefined)
    onTestFinished(stop)
    void invalidateBackgroundQueries(client, { queryKey: ['history'] })
    void invalidateBackgroundQueries(client, { queryKey: ['history'] })
    expect(reads).toHaveLength(1)

    observer.setOptions({ ...options, enabled: false })
    if (switchedFirst) observer.setOptions(options)
    await reads[0]?.answer('before the second event')
    await settle()
    if (!switchedFirst) {
      expect(reads).toHaveLength(1)
      observer.setOptions(options)
    }

    await vi.waitFor(() => expect(reads).toHaveLength(2))
    await reads[1]?.answer('after both events')
    expect(client.getQueryData(['history'])).toBe('after both events')
    await settle()
    expect(reads).toHaveLength(2)
  },
)

it('keeps an event that arrived during a read its closing view cancelled', async () => {
  const { client, reads, queryFn } = answered()
  const options = { queryKey: ['closed'], queryFn, initialData: 'old', staleTime: Infinity }
  const observer = new QueryObserver(client, options)
  const close = observer.subscribe(() => undefined)
  void observer.refetch()
  expect(reads).toHaveLength(1)
  void invalidateBackgroundQueries(client, { queryKey: ['closed'] })
  close()
  await vi.waitFor(() => expect(client.getQueryState(['closed'])?.fetchStatus).toBe('idle'))
  expect(reads[0]?.signal.aborted).toBe(true)
  expect(client.getQueryState(['closed'])?.isInvalidated).toBe(true)

  onTestFinished(new QueryObserver(client, options).subscribe(() => undefined))
  expect(reads).toHaveLength(2)
})

it('keeps polling when the clock steps back', async () => {
  vi.useFakeTimers()
  const client = new QueryClient()
  let count = 0
  const hook = renderHook(() =>
    useRequiredQuery(
      {
        queryKey: ['clock'],
        queryFn: () => Promise.resolve(++count),
        staleTime: Infinity,
        refetchInterval: 5_000,
      },
      client,
    ),
  )
  onTestFinished(() => {
    hook.unmount()
    client.clear()
    vi.useRealTimers()
  })
  await act(() => vi.advanceTimersByTimeAsync(0))
  expect(count).toBe(1)
  vi.setSystemTime(Date.now() - 3_600_000)
  await act(() => vi.advanceTimersByTimeAsync(5_000))
  expect(count).toBe(2)
  await act(() => vi.advanceTimersByTimeAsync(5_000))
  expect(count).toBe(3)
})

const settled = () => act(() => new Promise((resolve) => setTimeout(resolve, 0)))

it('keeps a prefetch under way when only a disabled read of its key mounts', async () => {
  const { client, reads, options } = prefetchable()
  prefetchBackgroundQuery(client, options)
  const hook = renderHook(() => useRequiredQuery({ ...options, enabled: false }, client))
  onTestFinished(() => hook.unmount())
  await settled()
  expect(reads).toHaveLength(1)
  expect(reads[0]?.signal.aborted).toBe(false)
})

it('promotes an in-flight prefetch when a mounted view moves to its key', async () => {
  const { client, reads, options } = prefetchable()
  client.setQueryData(['review-case', 'before'], 'shown before')
  prefetchBackgroundQuery(client, options)
  const hook = renderHook(
    ({ id }) =>
      useRequiredQuery({ ...options, queryKey: ['review-case', id], staleTime: Infinity }, client),
    { initialProps: { id: 'before' } },
  )
  onTestFinished(() => hook.unmount())
  await settled()
  expect(reads.map((read) => read.role)).toEqual(['background'])
  hook.rerender({ id: 'intent' })
  await settled()
  expect(reads.map((read) => read.role)).toEqual(['background', 'foreground'])
  expect(reads[0]?.signal.aborted).toBe(true)
})

it('makes one required read when two views of a key promote its background read', async () => {
  const { client, reads, options } = prefetchable()
  client.setQueryData(options.queryKey, 'old')
  void invalidateBackgroundQueries(client, { queryKey: options.queryKey })
  prefetchBackgroundQuery(client, options)
  const hook = renderHook(() => [
    useRequiredQuery(options, client),
    useRequiredQuery(options, client),
  ])
  onTestFinished(() => hook.unmount())
  await settled()
  expect(reads.map((read) => read.role)).toEqual(['background', 'foreground'])
  expect(reads[1]?.signal.aborted).toBe(false)
})

it('reads nothing for a view that leaves before its promotion lands', async () => {
  const { client, reads, options } = prefetchable()
  prefetchBackgroundQuery(client, options)
  const hook = renderHook(() => useRequiredQuery(options, client))
  hook.unmount()
  await settled()
  expect(reads.map((read) => read.role)).toEqual(['background'])
})

it.each([
  ['a required read mounting', promoteRequiredRead],
  [
    'an explicit retry',
    (client: QueryClient, key: readonly unknown[]) =>
      runRequiredRead(client, key, () => client.refetchQueries({ queryKey: key, exact: true })),
  ],
] as const)('promotes only its exact key on %s', async (_, promote) => {
  const { client, reads, options } = prefetchable()
  // A work's evidence can be cached before the work itself, under a longer key.
  const evidence = { ...options, queryKey: [...options.queryKey, 'evidence'] }
  prefetchBackgroundQuery(client, evidence)
  prefetchBackgroundQuery(client, options)
  const stop = new QueryObserver(client, options).subscribe(() => undefined)
  onTestFinished(stop)
  void promote(client, options.queryKey)
  await settled()
  expect(reads.map((read) => [read.role, read.signal.aborted])).toEqual([
    ['background', false],
    ['background', true],
    ['foreground', false],
  ])
})

it('shows no failure while a required refresh replaces a background one', async () => {
  const { client, reads, options } = prefetchable()
  const observer = new QueryObserver(client, {
    ...options,
    initialData: 'shown',
    staleTime: Infinity,
  })
  onTestFinished(observer.subscribe(() => undefined))
  void invalidateBackgroundQueries(client, { queryKey: options.queryKey })
  void invalidateForegroundQueries(client, { queryKey: options.queryKey })
  await settled()
  expect(reads.map((read) => read.role)).toEqual(['background', 'foreground'])
  expect(observer.getCurrentResult()).toMatchObject({ data: 'shown', error: null, isError: false })
})

it('completes a background refresh whose read fails', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const dispose = mountBackgroundWork(client)
  const observer = new QueryObserver(client, {
    queryKey: ['library', 'all'],
    initialData: 'shown',
    staleTime: Infinity,
    queryFn: () => Promise.reject(new Error('unavailable')),
  })
  const stop = observer.subscribe(() => undefined)
  onTestFinished(() => {
    stop()
    dispose()
    client.clear()
  })
  // Pages await this after a saved change, which a failed refresh does not undo.
  await expect(
    invalidateBackgroundQueries(client, { queryKey: ['library'] }),
  ).resolves.toBeUndefined()
  expect(observer.getCurrentResult().isError).toBe(true)
})

it('cuts off only the reads under way at teardown, and records no failure for them', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(['settings'], 'settled')
  const dispose = mountBackgroundWork(client)
  let signal: AbortSignal | undefined
  const key = ['review-case', 'warming']
  prefetchBackgroundQuery(client, {
    queryKey: key,
    queryFn: (context) => {
      signal = context.signal
      return new Promise<string>(() => undefined)
    },
  })
  onTestFinished(() => client.clear())
  await settled()
  expect(signal?.aborted).toBe(false)
  dispose()
  await settled()
  expect(signal?.aborted).toBe(true)
  expect(client.getQueryState(key)?.error).toBeNull()
  expect(client.getQueryState(['settings'])?.isInvalidated).toBe(false)
})

const timed = () => {
  vi.useFakeTimers()
  focusManager.setFocused(true)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const dispose = mountBackgroundWork(client)
  onTestFinished(() => {
    dispose()
    client.clear()
    focusManager.setFocused(undefined)
    vi.useRealTimers()
  })
  const reads: { resolve: (value: string) => void; reject: (error: Error) => void }[] = []
  const options = {
    queryKey: ['review-case', 'timed'],
    initialData: 'initial',
    staleTime: Infinity,
    queryFn: () => new Promise<string>((resolve, reject) => reads.push({ resolve, reject })),
  }
  const pass = (milliseconds: number) => act(() => vi.advanceTimersByTimeAsync(milliseconds))
  return { client, reads, options, pass }
}

it('reads nothing for a change made in a hidden tab until the owner returns', async () => {
  const { client, reads, options, pass } = timed()
  const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
  onTestFinished(new QueryObserver(client, options).subscribe(() => undefined))
  void invalidateBackgroundQueries(client, { queryKey: options.queryKey })
  await pass(1_000)
  expect(reads).toHaveLength(0)
  expect(client.getQueryState(options.queryKey)?.isInvalidated).toBe(true)
  visibility.mockReturnValue('visible')
  document.dispatchEvent(new Event('visibilitychange'))
  await pass(1_000)
  expect(reads).toHaveLength(1)
})

it('makes no owed read for a page the owner left, and reads it when they come back', async () => {
  const { client, reads, options, pass } = timed()
  const stop = new QueryObserver(client, options).subscribe(() => undefined)
  void invalidateBackgroundQueries(client, { queryKey: options.queryKey })
  void invalidateBackgroundQueries(client, { queryKey: options.queryKey })
  reads[0]?.resolve('before the second change')
  await pass(0)
  stop()
  await pass(1_000)
  expect(reads).toHaveLength(1)
  onTestFinished(new QueryObserver(client, options).subscribe(() => undefined))
  expect(reads).toHaveLength(2)
})

it('makes the read a held work was still owed once it is released', async () => {
  const { client, reads, options, pass } = timed()
  onTestFinished(new QueryObserver(client, options).subscribe(() => undefined))
  const query = client.getQueryCache().find({ queryKey: options.queryKey })
  if (!query) throw new Error('missing held query')
  void invalidateBackgroundQueries(client, { queryKey: options.queryKey })
  void invalidateBackgroundQueries(client, { queryKey: options.queryKey })
  const release = holdBackgroundQuery(client, query)
  reads[0]?.resolve('read before the hold')
  await pass(1_000)
  expect(reads).toHaveLength(1)
  release(true)
  await pass(1_000)
  expect(reads).toHaveLength(2)
})

it('starts polling when a mounted view is given an interval, and polls the key it moves to', async () => {
  const { client, options, pass } = timed()
  const read = vi.fn((key: readonly unknown[]) => Promise.resolve(String(key[1])))
  const hook = renderHook(
    ({ page, interval }: { page: string; interval: number | false }) =>
      useRequiredQuery(
        {
          ...options,
          queryKey: ['activity', page],
          queryFn: ({ queryKey }) => read(queryKey),
          refetchInterval: interval,
        },
        client,
      ),
    { initialProps: { page: 'one', interval: false as number | false } },
  )
  onTestFinished(() => hook.unmount())
  await pass(10_000)
  expect(read).not.toHaveBeenCalled()
  hook.rerender({ page: 'one', interval: 5_000 })
  await pass(5_000)
  expect(read.mock.calls).toEqual([[['activity', 'one']]])
  hook.rerender({ page: 'two', interval: 5_000 })
  await pass(5_000)
  expect(read.mock.calls).toEqual([[['activity', 'one']], [['activity', 'two']]])
})

it('leaves a static result alone when a background update arrives', async () => {
  const { client, options, reads, pass } = timed()
  onTestFinished(
    new QueryObserver(client, { ...options, staleTime: 'static' }).subscribe(() => undefined),
  )
  void invalidateBackgroundQueries(client, { queryKey: options.queryKey })
  await pass(0)
  expect(reads).toHaveLength(0)
  expect(client.getQueryState(options.queryKey)?.isInvalidated).toBe(true)
})

it('reports a failed background read when the caller requests the error', async () => {
  const { client, options, reads } = timed()
  onTestFinished(new QueryObserver(client, options).subscribe(() => undefined))
  const pending = invalidateBackgroundQueries(
    client,
    { queryKey: options.queryKey },
    { throwOnError: true },
  )
  const error = new Error('unavailable')
  reads[0]?.reject(error)
  await expect(pending).rejects.toBe(error)
})

it('keeps a background read alive until the last owner leaves', async () => {
  const { client, options, reads, pass } = timed()
  const leave = mountBackgroundWork(client)
  onTestFinished(new QueryObserver(client, options).subscribe(() => undefined))
  void invalidateBackgroundQueries(client, { queryKey: options.queryKey })
  leave()
  reads[0]?.resolve('fresh')
  await pass(0)
  expect(client.getQueryData(options.queryKey)).toBe('fresh')
})

// The Library workspace's Attention queue: the paged read the rail shows, its
// items with the page each came from, and one group per work. Moved out of the
// Library route under the route-size rule (#1903).
import { useInfiniteQuery } from '@tanstack/react-query'
import type { QueryClient } from '@tanstack/react-query'
import { useEffect, useLayoutEffect, useMemo, useRef } from 'react'

import type { ReviewHttp } from './api/http'
import { queryWorkClass, runRequiredRead, useRequiredRead } from './queryWork'

const useAttentionRead = (
  http: ReviewHttp,
  queryClient: QueryClient,
  q: string | undefined,
  attentionCursor: string | undefined,
  enabled: boolean,
) => {
  // Keep the queue this rail last showed while a newer search reads; a failed
  // read shows nothing, so it leaves nothing to revive.
  const showingAttention = useRef(false)
  const attentionQuery = useInfiniteQuery({
    queryKey: ['attention', 'workspace', q ?? null, attentionCursor ?? null],
    enabled,
    initialPageParam: attentionCursor,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    queryFn: (queryContext) =>
      http.getAttention(
        {
          ...(q ? { q } : {}),
          ...(queryContext.pageParam ? { cursor: queryContext.pageParam } : {}),
        },
        queryContext.signal,
        queryWorkClass(queryContext),
      ),
    getNextPageParam: (page) => page.nextCursor ?? undefined,
    staleTime: 15_000,
    retry: false,
    placeholderData: (previous) => (showingAttention.current ? previous : undefined),
  })
  useEffect(() => {
    showingAttention.current = attentionQuery.data !== undefined
  })
  const attention = useMemo(
    () => ({
      ...attentionQuery,
      refetch: () =>
        runRequiredRead(
          queryClient,
          ['attention', 'workspace', q ?? null, attentionCursor ?? null],
          () => attentionQuery.refetch(),
        ),
      fetchNextPage: () =>
        runRequiredRead(
          queryClient,
          ['attention', 'workspace', q ?? null, attentionCursor ?? null],
          () => attentionQuery.fetchNextPage(),
        ),
    }),
    [attentionQuery, queryClient, q, attentionCursor],
  )
  useRequiredRead(
    queryClient,
    ['attention', 'workspace', q ?? null, attentionCursor ?? null],
    enabled,
  )
  return attention
}

export const useAttentionQueue = (
  http: ReviewHttp,
  queryClient: QueryClient,
  q: string | undefined,
  attentionCursor: string | undefined,
  /** Reports whether the attention rail is showing a retained queue. */
  onRailRetaining: ((retaining: boolean) => void) | undefined,
) => {
  const attention = useAttentionRead(http, queryClient, q, attentionCursor, true)
  useLayoutEffect(
    () => onRailRetaining?.(attention.isPlaceholderData),
    [onRailRetaining, attention.isPlaceholderData],
  )
  const attentionItems = useMemo(
    () =>
      attention.data?.pages.flatMap((page, pageIndex) => {
        const cursor = attention.data.pageParams[pageIndex]
        return page.items.map((item) => ({
          ...item,
          attentionCursor: typeof cursor === 'string' ? cursor : undefined,
        }))
      }) ?? [],
    [attention.data],
  )
  // One group per work, in first-appearance order; a work that continues onto
  // the next page joins its existing group.
  const attentionGroups = useMemo(() => {
    const groups = new Map<string, (typeof attentionItems)[number][]>()
    for (const item of attentionItems) {
      const group = groups.get(item.id)
      if (group) group.push(item)
      else groups.set(item.id, [item])
    }
    return [...groups.values()]
  }, [attentionItems])
  return { attention, attentionItems, attentionGroups }
}

/**
 * What Review next work opens once the selected work is complete: the queue
 * past that work's own rows and, at its end, an earlier work that still asks
 * (#3044). A queue opened from a later page does not hold the pages before it,
 * so its start is read before the card may say that no other work asks.
 */
export const useUpcomingWork = (
  http: ReviewHttp,
  queryClient: QueryClient,
  {
    q,
    attentionCursor,
    attention,
    attentionItems,
    prior,
    selected,
    complete,
  }: Pick<ReturnType<typeof useAttentionQueue>, 'attention' | 'attentionItems'> & {
    q: string | undefined
    attentionCursor: string | undefined
    /** The rows up to the selected work's own, as `id:destination`. */
    prior: ReadonlySet<string>
    selected: string
    complete: boolean
  },
) => {
  const others = attentionItems.filter((item) => item.id !== selected)
  const later = others.find((item) => !prior.has(`${item.id}:${item.destination}`))
  const ended =
    attention.data !== undefined &&
    !attention.isPlaceholderData &&
    !attention.hasNextPage &&
    !attention.isError
  const readsStart = complete && ended && others.length === 0 && attentionCursor !== undefined
  const start = useAttentionRead(http, queryClient, q, undefined, readsStart)
  const first = readsStart
    ? start.data?.pages.flatMap((page) => page.items).find((item) => item.id !== selected)
    : undefined
  return {
    upcomingWork: attention.isPlaceholderData
      ? null
      : (later ??
        (ended ? (others[0] ?? (first && { ...first, attentionCursor: undefined })) : null) ??
        null),
    /** The read that decides whether another work asks. */
    upcomingRead: readsStart ? start : attention,
  }
}

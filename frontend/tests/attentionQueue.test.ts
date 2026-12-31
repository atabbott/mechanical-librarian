import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { createElement, type ReactNode } from 'react'
import { expect, it, vi } from 'vitest'

import type { ReviewHttp } from '../src/api/http'
import { useAttentionQueue } from '../src/attentionQueue'
import { attentionItem, createHttp } from './fixtures'

it('keeps the last queue while a newer search reads, but not one a failed search cleared', async () => {
  const unanswered = new Promise<never>(() => undefined)
  const getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ q }) => {
    if (q === 'refused') throw new Error('unavailable')
    return q === undefined ? { total: 0, items: [] } : unanswered
  })
  const http: ReviewHttp = { ...createHttp(), getAttention }
  const queryClient = new QueryClient()
  const hook = renderHook(
    ({ q }: { q?: string }) => useAttentionQueue(http, queryClient, q, undefined, undefined),
    {
      initialProps: {},
      wrapper: ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children),
    },
  )
  const queue = () => hook.result.current.attention
  await waitFor(() => expect(queue().isSuccess).toBe(true))
  hook.rerender({ q: 'first' })
  expect(queue().data?.pages).toEqual([{ total: 0, items: [] }])

  hook.rerender({ q: 'refused' })
  await waitFor(() => expect(queue().isError).toBe(true))
  hook.rerender({ q: 'second' })
  expect(queue()).toMatchObject({ data: undefined, isPending: true })
  queryClient.clear()
})

it('leaves paged open reads inactive when the queue closes', async () => {
  const http = createHttp()
  http.getAttention = vi.fn<ReviewHttp['getAttention']>(async ({ cursor }) =>
    cursor
      ? { total: 2, items: [attentionItem({ id: 'case-2' })] }
      : { total: 2, items: [attentionItem()], nextCursor: 'later' },
  )
  const queryClient = new QueryClient()
  const hook = renderHook(
    ({ open }) => useAttentionQueue(http, queryClient, undefined, undefined, undefined, {}, open),
    {
      initialProps: { open: true },
      wrapper: ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children),
    },
  )
  await waitFor(() => expect(hook.result.current.attention.isSuccess).toBe(true))
  await act(async () => {
    await hook.result.current.attention.fetchNextPage()
  })
  await waitFor(() => expect(hook.result.current.attentionItems).toHaveLength(2))
  hook.rerender({ open: false })
  await waitFor(() => expect(hook.result.current.attentionItems).toHaveLength(1))
  vi.mocked(http.getAttention).mockClear()
  await act(async () => {
    await queryClient.invalidateQueries({ queryKey: ['attention'] })
  })
  expect(vi.mocked(http.getAttention).mock.calls.map(([query]) => query.cursor)).toEqual([
    undefined,
  ])
  queryClient.clear()
})

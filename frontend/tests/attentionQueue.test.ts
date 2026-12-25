import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderHook, waitFor } from '@testing-library/react'
import { createElement, type ReactNode } from 'react'
import { expect, it, vi } from 'vitest'

import type { ReviewHttp } from '../src/api/http'
import { useAttentionQueue } from '../src/attentionQueue'
import { createHttp } from './fixtures'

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

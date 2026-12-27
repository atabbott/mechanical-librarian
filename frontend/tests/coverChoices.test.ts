import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { createElement } from 'react'
import type { ReactNode } from 'react'
import { expect, it, vi } from 'vitest'

import { ApiError } from '../src/api/http'
import type { ReviewHttp } from '../src/api/http'
import { useCoverChoiceData, useCoverPrepareFailure } from '../src/coverChoices'
import type * as Router from '../src/router'
import { createHttp } from './fixtures'

const context = vi.hoisted((): { value: unknown } => ({ value: null }))
vi.mock('../src/router', async (original) => ({
  ...(await original<typeof Router>()),
  useReviewContext: () => context.value,
}))

type Prepared = Awaited<ReturnType<ReviewHttp['retryCoverConsideration']>>
// The page keeps the failure and the cover layout sends the press.
const covers = (retryCoverConsideration: ReviewHttp['retryCoverConsideration']) => {
  const queryClient = new QueryClient()
  const http: ReviewHttp = { ...createHttp(), retryCoverConsideration }
  context.value = { http, queryClient }
  const { result } = renderHook(
    () => {
      const { failure, record } = useCoverPrepareFailure('case-1')
      return { failure, ...useCoverChoiceData('case-1', record) }
    },
    {
      wrapper: ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children),
    },
  )
  return { queryClient, result }
}

it('marks only the images that failed to load', () => {
  const { result } = covers(vi.fn())
  expect(result.current.imageFailed('first')).toBe(false)
  act(() => result.current.markImageFailed('first'))
  act(() => result.current.markImageFailed('second'))
  expect(['first', 'second', 'third'].map((each) => result.current.imageFailed(each))).toEqual([
    true,
    true,
    false,
  ])
})

it.each([
  ['prepared', async () => ({}) as Prepared, ['library', 'attention', 'covers', 'case-1']],
  ['refused', async () => Promise.reject(new ApiError(409, 'stale')), ['case-1']],
] as const)(
  'reads again only what a %s comparison can change (#1866)',
  async (_, answer, expected) => {
    const { queryClient, result } = covers(vi.fn(answer))
    const keys = {
      library: ['library'],
      attention: ['attention'],
      covers: ['covers'],
      'case-1': ['review-case', 'case-1'],
      'case-2': ['review-case', 'case-2'],
      settings: ['settings'],
    }
    for (const queryKey of Object.values(keys)) queryClient.setQueryData(queryKey, {})
    act(() => result.current.prepare.mutate('prepare'))
    await waitFor(() => expect(queryClient.getQueryState(keys['case-1'])?.isInvalidated).toBe(true))
    expect(
      Object.entries(keys)
        .filter(([, queryKey]) => queryClient.getQueryState(queryKey)?.isInvalidated)
        .map(([name]) => name),
    ).toEqual(expected)
  },
)

it('clears a later press’s failure when an earlier press succeeds (#1595)', async () => {
  let prepared: (value: Prepared) => void = () => undefined
  const { result } = covers(
    vi
      .fn<ReviewHttp['retryCoverConsideration']>()
      .mockImplementationOnce(() => new Promise((resolve) => (prepared = resolve)))
      .mockRejectedValueOnce(new ApiError(409, 'stale')),
  )
  act(() => result.current.prepare.mutate('retry'))
  act(() => result.current.prepare.mutate('retry'))
  await waitFor(() => expect(result.current.failure?.action).toBe('retry'))
  act(() => prepared({} as Prepared))
  await waitFor(() => expect(result.current.failure).toBeNull())
})

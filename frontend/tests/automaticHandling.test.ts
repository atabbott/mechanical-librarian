import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, renderHook, screen, waitFor } from '@testing-library/react'
import { createElement } from 'react'
import type { ReactNode } from 'react'
import { expect, it, vi } from 'vitest'

import { ApiError } from '../src/api/http'
import type { ReviewHttp } from '../src/api/http'
import { useAutomaticHandling } from '../src/automaticHandling'
import { detailQuery } from '../src/router'
import type * as Router from '../src/router'
import { createHttp, detail } from './fixtures'

const context = vi.hoisted((): { value: unknown } => ({ value: null }))
vi.mock('../src/router', async (original) => ({
  ...(await original<typeof Router>()),
  useReviewContext: () => context.value,
}))

it('settles an unconfirmed request from its own work after another is opened (#2527)', async () => {
  const title = detail.fields[0]
  if (!title) throw new Error('decision fixture requires one field')
  const field = { ...title, manualHold: true }
  let fail: (error: Error) => void = () => undefined
  const http: ReviewHttp = {
    ...createHttp(),
    getCaseDetail: vi.fn(async (id: string) => ({ ...detail, id, fields: [field] })),
    returnToAutomatic: vi.fn(
      () =>
        new Promise<void>((_resolve, reject) => {
          fail = reject
        }),
    ),
  }
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  context.value = { http, queryClient }
  for (const id of ['first', 'second', 'second'])
    await queryClient.query({ ...detailQuery(http, id), staleTime: 0 })
  const { rerender, result } = renderHook(({ id }) => useAutomaticHandling(field, id), {
    initialProps: { id: 'first' },
    wrapper: ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children),
  })
  act(() =>
    result.current.returnAutomatic.mutate({
      caseId: 'first',
      destination: field.destination,
      key: result.current.selectedAutomaticKey ?? '',
    }),
  )
  await waitFor(() => expect(http.returnToAutomatic).toHaveBeenCalledWith('first', 'title'))
  rerender({ id: 'second' })
  await act(async () => {
    fail(new ApiError(500, 'invalid_error_response'))
    await new Promise((resolve) => setTimeout(resolve, 20))
  })
  expect(queryClient.getQueryState(detailQuery(http, 'first').queryKey)?.isInvalidated).toBe(true)
  expect(queryClient.getQueryState(detailQuery(http, 'second').queryKey)?.isInvalidated).toBe(false)

  await queryClient.query({ ...detailQuery(http, 'first'), staleTime: 0 })
  rerender({ id: 'first' })
  expect(result.current.automaticReload).toBe('not-requested')
})

it('keeps each request busy on its own work until it is answered (#2527)', async () => {
  const title = detail.fields[0]
  if (!title) throw new Error('decision fixture requires one field')
  const field = { ...title, manualHold: true }
  const answers = new Map<string, () => void>()
  const http: ReviewHttp = {
    ...createHttp(),
    returnToAutomatic: vi.fn(
      (id: string) => new Promise<void>((resolve) => void answers.set(id, resolve)),
    ),
  }
  const queryClient = new QueryClient()
  context.value = { http, queryClient }
  const { rerender, result } = renderHook(({ id }) => useAutomaticHandling(field, id), {
    initialProps: { id: 'first' },
    wrapper: ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children),
  })
  const resume = (caseId: string) =>
    act(() =>
      result.current.returnAutomatic.mutate({
        caseId,
        destination: field.destination,
        key: result.current.selectedAutomaticKey ?? '',
      }),
    )
  resume('first')
  await waitFor(() => expect(result.current.automaticRequesting).toBe(true))
  rerender({ id: 'second' })
  expect(result.current.automaticRequesting).toBe(false)
  resume('second')
  await waitFor(() => expect(result.current.automaticRequesting).toBe(true))
  rerender({ id: 'first' })
  expect(result.current.automaticRequesting).toBe(true)
  await act(async () => answers.get('first')?.())
  await waitFor(() => expect(result.current.automaticRequesting).toBe(false))
  rerender({ id: 'second' })
  expect(result.current.automaticRequesting).toBe(true)
})

// One held field on each of two works; `answer` settles every request.
const heldField = (answer: () => Promise<void>) => {
  const title = detail.fields[0]
  if (!title) throw new Error('decision fixture requires one field')
  const field = { ...title, manualHold: true }
  const http: ReviewHttp = { ...createHttp(), returnToAutomatic: vi.fn(answer) }
  const queryClient = new QueryClient()
  context.value = { http, queryClient }
  for (const id of ['first', 'second'])
    queryClient.setQueryData(detailQuery(http, id).queryKey, { ...detail, id })
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client: queryClient }, children)
  const { rerender, result } = renderHook(({ id }) => useAutomaticHandling(field, id), {
    initialProps: { id: 'first' },
    wrapper,
  })
  const request = async (caseId: string) => {
    act(() => result.current.setAutomaticPanel(result.current.selectedAutomaticKey))
    act(() =>
      result.current.returnAutomatic.mutate({
        caseId,
        destination: field.destination,
        key: result.current.selectedAutomaticKey ?? '',
      }),
    )
    await waitFor(() => expect(result.current.automaticShown).not.toBeNull())
  }
  return { field, http, queryClient, request, rerender, result, wrapper }
}

it('forgets a refused request when its panel closes, and keeps the other works’ answers', async () => {
  const answers = [undefined, new ApiError(409, 'stale')]
  const { queryClient, request, rerender, result } = heldField(async () => {
    const error = answers.shift()
    if (error) throw error
  })
  await request('first')
  expect(result.current.automaticShown).toBe('success')
  rerender({ id: 'second' })
  await request('second')
  expect(result.current.automaticShown).toBe('error')
  // A refusal changed nothing, so the case is not read again.
  expect(queryClient.getQueryState(['review-case', 'second'])?.isInvalidated).toBe(false)
  act(() => result.current.closeAutomaticPanel())
  expect(result.current.automaticShown).toBeNull()
  rerender({ id: 'first' })
  expect(result.current.automaticShown).toBe('success')
})

it('reports failed checks only where a new check ended with failures', () => {
  const { field, result, wrapper } = heldField(async () => undefined)
  expect(result.current.automaticReturnFailed).toBe(false)
  const failed = renderHook(
    () => useAutomaticHandling({ ...field, manualReturnFailed: true }, 'first'),
    { wrapper },
  )
  expect(failed.result.current.automaticReturnFailed).toBe(true)
})

it('leaves focus where it is when a held field first shows', () => {
  const { field, wrapper } = heldField(async () => undefined)
  const Offer = () => {
    const { automaticTrigger } = useAutomaticHandling(field, 'first')
    return createElement('button', { ref: automaticTrigger, type: 'button' }, 'Resume')
  }
  render(createElement(Offer), { wrapper })
  expect(screen.getByRole('button', { name: 'Resume' })).not.toHaveFocus()
})

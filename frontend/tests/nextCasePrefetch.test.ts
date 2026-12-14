import { QueryClient, QueryObserver } from '@tanstack/react-query'
import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ReviewHttp } from '../src/api/http'
import { useNextCasePrefetch } from '../src/nextCasePrefetch'
import { detailQuery } from '../src/router'
import { createHttp, detail } from './fixtures'

// The next work a run of decisions opens is read ahead of the owner (#2117).
describe('warming the next work', () => {
  let visible = true
  beforeEach(() => {
    visible = true
    vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() =>
      visible ? 'visible' : 'hidden',
    )
  })
  afterEach(() => vi.restoreAllMocks())

  const mount = (target: string | undefined, http: ReviewHttp = createHttp()) => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const view = renderHook(
      ({ next }: { next: string | undefined }) => useNextCasePrefetch(http, queryClient, next),
      { initialProps: { next: target } },
    )
    return { http, queryClient, view }
  }
  const reads = (http: ReviewHttp) => vi.mocked(http.getCaseDetail).mock.calls
  const showTab = (shown: boolean) =>
    act(() => {
      visible = shown
      document.dispatchEvent(new Event('visibilitychange'))
    })

  it('reads the target once, as background work, into the key the page reads', async () => {
    const { http, queryClient, view } = mount('case-2')
    await vi.waitFor(() => expect(queryClient.getQueryData(['review-case', 'case-2'])).toBe(detail))
    expect(reads(http)).toEqual([['case-2', expect.any(AbortSignal), 'background']])
    view.rerender({ next: 'case-2' })
    showTab(false)
    showTab(true)
    expect(reads(http)).toHaveLength(1)
    view.rerender({ next: 'case-3' })
    await vi.waitFor(() => expect(reads(http)).toHaveLength(2))
    expect(reads(http)[1]).toEqual(['case-3', expect.any(AbortSignal), 'background'])
  })

  it('reads nothing with no target, and nothing a page already reads', () => {
    const http = createHttp()
    mount(undefined, http)
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const unsubscribe = new QueryObserver(queryClient, detailQuery(http, 'case-2')).subscribe(
      () => undefined,
    )
    expect(reads(http)).toHaveLength(1)
    renderHook(() => useNextCasePrefetch(http, queryClient, 'case-2'))
    expect(reads(http)).toHaveLength(1)
    unsubscribe()
  })

  it('waits for a hidden tab to return, then reads once', async () => {
    visible = false
    const { http, view } = mount('case-2')
    expect(reads(http)).toHaveLength(0)
    showTab(true)
    await vi.waitFor(() => expect(reads(http)).toHaveLength(1))
    showTab(false)
    showTab(true)
    expect(reads(http)).toHaveLength(1)
    // A target that changes while hidden is read only once the tab returns.
    showTab(false)
    view.rerender({ next: 'case-3' })
    expect(reads(http)).toHaveLength(1)
    showTab(true)
    await vi.waitFor(() => expect(reads(http)).toHaveLength(2))
  })
})

import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { useHoldingLimits } from '../src/reviewerLimits'
import type { ReviewerLimit } from '../src/reviewerLimits'

const midnight = Date.UTC(2026, 11, 26) / 1000
const limit = (task: ReviewerLimit['task'], resumes_at: number): ReviewerLimit => ({
  task,
  limit: 5_000,
  reached_at: midnight - 7_200,
  resumes_at,
})

afterEach(() => {
  vi.useRealTimers()
})

// A page left open reads no new preparation view at midnight, so the limit
// ends by the page's own clock (#2773).
describe('useHoldingLimits', () => {
  it('drops each limit when its questions resume, with no new view', () => {
    vi.useFakeTimers({ now: (midnight - 60) * 1000 })
    const limits = [
      limit('cover_observation', midnight),
      limit('description_rewrite', midnight + 120),
    ]
    const { result } = renderHook(() => useHoldingLimits(limits))
    expect(result.current).toEqual(limits)
    act(() => {
      vi.advanceTimersByTime(59_000)
    })
    expect(result.current).toEqual(limits)
    act(() => {
      vi.advanceTimersByTime(1_000)
    })
    expect(result.current).toEqual([limits[1]])
    act(() => {
      vi.advanceTimersByTime(120_000)
    })
    expect(result.current).toEqual([])
    expect(vi.getTimerCount()).toBe(0)
  })
})

import { focusManager, QueryClient, QueryObserver } from '@tanstack/react-query'
import { describe, expect, it, onTestFinished, vi } from 'vitest'

import type { CoverCalibrationView, ReviewHttp, TasteProfileView } from '../src/api/http'
import { calibrationQuery, picksOffered, tasteQuery } from '../src/coverPicks'
import { createHttp, tasteProfile } from './fixtures'

const ready = (count: number) =>
  ({
    items: Array.from({ length: count }, (_, at) => ({ review_case_id: `case-${String(at)}` })),
  }) as unknown as CoverCalibrationView

// The taste read polls only while a build runs (#1372).
describe('the taste read', () => {
  const build = {
    build_id: `taste_build_${'a'.repeat(32)}`,
    state: 'building',
    failure: null,
    retry_after: null,
  } as const
  const reader = async (view: TasteProfileView) => {
    vi.useFakeTimers()
    const http: ReviewHttp = { ...createHttp(), getTasteProfile: vi.fn(async () => view) }
    const client = new QueryClient()
    const stop = new QueryObserver(client, tasteQuery(http)).subscribe(() => undefined)
    onTestFinished(() => {
      stop()
      client.clear()
      vi.useRealTimers()
    })
    await vi.advanceTimersByTimeAsync(0)
    expect(http.getTasteProfile).toHaveBeenCalledTimes(1)
    return http
  }

  it('reads again every five seconds while a build runs', async () => {
    const http = await reader({ ...tasteProfile, build })
    await vi.advanceTimersByTimeAsync(4_999)
    expect(http.getTasteProfile).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(http.getTasteProfile).toHaveBeenCalledTimes(2)
  })

  it.each([
    ['no build is running', null],
    ['the build failed', { ...build, state: 'failed', failure: 'unavailable' }],
  ] as const)('does not read again while %s', async (_, ended) => {
    const http = await reader({ ...tasteProfile, build: ended })
    await vi.advanceTimersByTimeAsync(20_000)
    expect(http.getTasteProfile).toHaveBeenCalledTimes(1)
  })
})

it('keeps the works being picked when the owner comes back to the window', async () => {
  const http: ReviewHttp = { ...createHttp(), getCoverCalibration: vi.fn(async () => ready(25)) }
  const client = new QueryClient()
  client.mount()
  focusManager.setFocused(false)
  const observer = new QueryObserver(client, calibrationQuery(http))
  const stop = observer.subscribe(() => undefined)
  onTestFinished(() => {
    stop()
    client.unmount()
    client.clear()
    focusManager.setFocused(undefined)
  })
  await vi.waitFor(() => expect(observer.getCurrentResult().isSuccess).toBe(true))
  focusManager.setFocused(true)
  await vi.waitFor(() => expect(client.isFetching()).toBe(0))
  expect(http.getCoverCalibration).toHaveBeenCalledTimes(1)
})

// Start is offered only while picks are owed and enough works are ready to
// finish them (#2384). The set stays in the tab after the last pick.
it.each([
  ['the taste read has not answered', undefined, 25, false],
  ['enough works are ready', tasteProfile, 25, true],
  ['one work too few is ready', tasteProfile, 24, false],
  ['every pick is made', { ...tasteProfile, chosen: 25 }, 25, false],
  ['no taste model is chosen', { ...tasteProfile, configured: false }, 25, false],
] as const)('offers Start only when it can be finished: when %s', (_, taste, count, offered) => {
  expect(picksOffered(taste, ready(count))).toBe(offered)
})

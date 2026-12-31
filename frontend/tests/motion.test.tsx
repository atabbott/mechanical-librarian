import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useMotionPresence, useReducedMotion } from '../src/motion'

afterEach(() => {
  vi.useRealTimers()
  delete document.documentElement.dataset.reducedMotion
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('interruptible overlay presence', () => {
  it('retains closing pixels for 120ms and cancels obsolete completion on reopening', () => {
    vi.useFakeTimers()
    const { result, rerender } = renderHook(({ open }) => useMotionPresence(open), {
      initialProps: { open: false },
    })
    expect(result.current).toBe(false)
    rerender({ open: true })
    expect(result.current).toBe(true)
    rerender({ open: false })
    act(() => {
      vi.advanceTimersByTime(119)
    })
    expect(result.current).toBe(true)
    rerender({ open: true })
    act(() => {
      vi.advanceTimersByTime(121)
    })
    expect(result.current).toBe(true)
    rerender({ open: false })
    act(() => {
      vi.advanceTimersByTime(119)
    })
    expect(result.current).toBe(true)
    act(() => {
      vi.advanceTimersByTime(1)
    })
    expect(result.current).toBe(false)
  })

  it('disposes an exit immediately when Always reduced changes during it', async () => {
    const { result, rerender } = renderHook(({ open }) => useMotionPresence(open), {
      initialProps: { open: true },
    })
    rerender({ open: false })
    expect(result.current).toBe(true)
    await act(async () => {
      document.documentElement.dataset.reducedMotion = 'always-reduced'
      await Promise.resolve()
    })
    expect(result.current).toBe(false)
    rerender({ open: true })
    expect(result.current).toBe(true)
    rerender({ open: false })
    expect(result.current).toBe(false)
  })

  it('follows system changes and either preference wins', async () => {
    const media = new EventTarget()
    let matches = false
    const query = Object.assign(media, {
      matches: false,
      media: '(prefers-reduced-motion: reduce)',
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
    })
    Object.defineProperty(query, 'matches', { configurable: true, get: () => matches })
    vi.stubGlobal(
      'matchMedia',
      vi.fn(() => query),
    )
    const { result } = renderHook(() => useReducedMotion())
    expect(result.current).toBe(false)
    act(() => {
      matches = true
      media.dispatchEvent(new Event('change'))
    })
    expect(result.current).toBe(true)
    await act(async () => {
      document.documentElement.dataset.reducedMotion = 'always-reduced'
      await Promise.resolve()
    })
    act(() => {
      matches = false
      media.dispatchEvent(new Event('change'))
    })
    expect(result.current).toBe(true)
    await act(async () => {
      delete document.documentElement.dataset.reducedMotion
      await Promise.resolve()
    })
    expect(result.current).toBe(false)
  })
})

import { act, renderHook } from '@testing-library/react'
import { expect, it, onTestFinished, vi } from 'vitest'

import { usePreparationChange } from '../src/libraryPreparation'
import type { PreparationPresentation } from '../src/libraryPreparation'

const run = (state: string) => ({ run_id: 'run-1', state }) as PreparationPresentation

const reported = () => {
  vi.useFakeTimers()
  const hook = renderHook(
    ({ state, selected }: { state: string; selected: boolean }) =>
      usePreparationChange(run(state), false, selected),
    { initialProps: { state: 'running', selected: true } },
  )
  onTestFinished(() => {
    hook.unmount()
    vi.useRealTimers()
  })
  return hook
}
const pass = (milliseconds: number) => act(() => vi.advanceTimersByTimeAsync(milliseconds))

it('plays a reported change once and ends it', async () => {
  const hook = reported()
  expect(hook.result.current).toBe(false)
  hook.rerender({ state: 'paused', selected: true })
  await pass(100)
  expect(hook.result.current).toBe(true)
  await pass(400)
  expect(hook.result.current).toBe(false)
})

it('does not play a change again when its run is closed during it and reopened (#2760)', async () => {
  const hook = reported()
  hook.rerender({ state: 'paused', selected: true })
  await pass(100)
  expect(hook.result.current).toBe(true)

  hook.rerender({ state: 'paused', selected: false })
  await pass(60_000)
  hook.rerender({ state: 'paused', selected: true })
  expect(hook.result.current).toBe(false)
  await pass(60_000)
  expect(hook.result.current).toBe(false)

  hook.rerender({ state: 'finished', selected: true })
  await pass(100)
  expect(hook.result.current).toBe(true)
})

import '@testing-library/jest-dom/vitest'
import { cleanup } from '@testing-library/react'
import { afterEach, vi } from 'vitest'

afterEach(cleanup)
vi.stubGlobal('scrollTo', vi.fn())
vi.stubGlobal('scrollBy', vi.fn())
Element.prototype.scrollIntoView = vi.fn()

// jsdom 31.1 and later answer media queries for a 1024-pixel viewport that lays
// nothing out, which selects the compact layout. Tests start without
// `matchMedia`, so the full layout renders, and one about a breakpoint or a
// preference stubs its own. It is deleted rather than stubbed, so
// `vi.unstubAllGlobals()` cannot bring jsdom's back.
Reflect.deleteProperty(window, 'matchMedia')

// jsdom has no modal dialog. This stands in for the platform's open state and
// its cancel and close events only; the browser tests prove focus and inertness.
HTMLDialogElement.prototype.showModal = function (this: HTMLDialogElement) {
  this.open = true
}
HTMLDialogElement.prototype.close = function (this: HTMLDialogElement) {
  if (!this.open) return
  this.open = false
  this.dispatchEvent(new Event('close'))
}
document.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape' || event.defaultPrevented) return
  const dialog = document.querySelector<HTMLDialogElement>('dialog[open]')
  if (dialog?.dispatchEvent(new Event('cancel', { cancelable: true }))) dialog.close()
})

// jsdom drives animation frames and focus fixup from one shared timer, set
// again for each frame. If it is set while fake timers are installed, it is a
// fake timer that never fires after useRealTimers(), and jsdom waits on it for
// ever, so every later requestAnimationFrame in that file never runs. While
// fake timers are installed, one real frame callback stays pending, and it asks
// for its next frame with the real setTimeout in place, so jsdom's timer is
// always a real one.
const realSetTimeout = globalThis.setTimeout
const realRequestAnimationFrame = window.requestAnimationFrame.bind(window)
const realCancelAnimationFrame = window.cancelAnimationFrame.bind(window)
let realFrame: number | null = null
const holdRealFrames = () => {
  const installed = globalThis.setTimeout
  globalThis.setTimeout = realSetTimeout
  try {
    realFrame = realRequestAnimationFrame(holdRealFrames)
  } finally {
    globalThis.setTimeout = installed
  }
}
const installFakeTimers = vi.useFakeTimers.bind(vi)
const restoreRealTimers = vi.useRealTimers.bind(vi)
vi.useFakeTimers = (...args: Parameters<typeof vi.useFakeTimers>) => {
  if (realFrame === null) holdRealFrames()
  return installFakeTimers(...args)
}
vi.useRealTimers = () => {
  const utils = restoreRealTimers()
  if (realFrame !== null) realCancelAnimationFrame(realFrame)
  realFrame = null
  return utils
}

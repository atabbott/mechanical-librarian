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
// ever, so every later requestAnimationFrame in that file never runs. jsdom's
// scheduler therefore sets and clears its timer with the real functions,
// whatever is installed.
type FrameRequest = (document?: unknown) => void
const scheduler = (
  globalThis as unknown as {
    jsdom: {
      window: {
        _renderingScheduler: Record<
          'requestFrame' | 'requestStyleUpdate' | 'cancelFrame',
          FrameRequest
        >
      }
    }
  }
).jsdom.window._renderingScheduler
const real = { setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout }
for (const name of ['requestFrame', 'requestStyleUpdate', 'cancelFrame'] as const) {
  const request = scheduler[name].bind(scheduler)
  scheduler[name] = (document) => {
    const installed = {
      setTimeout: globalThis.setTimeout,
      clearTimeout: globalThis.clearTimeout,
    }
    Object.assign(globalThis, real)
    try {
      request(document)
    } finally {
      Object.assign(globalThis, installed)
    }
  }
}

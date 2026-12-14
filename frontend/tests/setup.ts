import '@testing-library/jest-dom/vitest'
import { cleanup } from '@testing-library/react'
import { afterEach, vi } from 'vitest'

afterEach(cleanup)
vi.stubGlobal('scrollTo', vi.fn())
vi.stubGlobal('scrollBy', vi.fn())
Element.prototype.scrollIntoView = vi.fn()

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

// jsdom 31 drives animation frames and focus fixup from one shared interval,
// created on demand. If a test first creates it while fake timers are
// installed, it is a fake interval that never ticks after useRealTimers(), so
// every later requestAnimationFrame in that file never runs. While fake timers
// are installed, one real frame callback stays pending so the interval jsdom
// uses is a real one.
const realRequestAnimationFrame = window.requestAnimationFrame.bind(window)
const realCancelAnimationFrame = window.cancelAnimationFrame.bind(window)
let realFrame: number | null = null
const holdRealFrames = () => {
  realFrame = realRequestAnimationFrame(holdRealFrames)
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

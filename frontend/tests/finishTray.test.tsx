import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { FinishTray } from '../src/components/FinishTray'

const box = (top: number, bottom: number) =>
  ({ top, bottom, left: 0, right: 100, width: 100, height: bottom - top, x: 0, y: top }) as DOMRect

const page = (position: 'sticky' | 'static') => {
  render(
    <>
      <button type="button">Ask me</button>
      <FinishTray
        label="Policy draft"
        summary="One change"
        actions={<button type="button">Save draft</button>}
      />
    </>,
  )
  const tray = screen.getByRole('region', { name: 'Policy draft' })
  tray.style.position = position
  vi.spyOn(tray, 'getBoundingClientRect').mockReturnValue(box(666, 757))
  const scrolled = vi.spyOn(Element.prototype, 'scrollIntoView').mockImplementation(() => undefined)
  return { tray, scrolled }
}

afterEach(() => {
  vi.restoreAllMocks()
})

describe('a focused control under the floating finish tray (#2672)', () => {
  it('is brought clear when part of it shows above the tray', () => {
    const { scrolled } = page('sticky')
    const control = screen.getByRole('button', { name: 'Ask me' })
    vi.spyOn(control, 'getBoundingClientRect').mockReturnValue(box(628, 672))
    control.focus()
    expect(scrolled).toHaveBeenCalledOnce()
    expect(scrolled.mock.contexts[0]).toBe(control)
    expect(scrolled).toHaveBeenCalledWith({ block: 'nearest' })
  })

  it('stays where it is when a press focuses it, so the click lands', () => {
    const { scrolled } = page('sticky')
    const control = screen.getByRole('button', { name: 'Ask me' })
    vi.spyOn(control, 'getBoundingClientRect').mockReturnValue(box(628, 672))
    fireEvent.pointerDown(control)
    control.focus()
    expect(scrolled).not.toHaveBeenCalled()
    fireEvent.pointerUp(control)
    control.blur()
    control.focus()
    expect(scrolled).toHaveBeenCalledOnce()
  })

  it('stays where it is when the tray does not cover it', () => {
    const { scrolled } = page('sticky')
    const control = screen.getByRole('button', { name: 'Ask me' })
    vi.spyOn(control, 'getBoundingClientRect').mockReturnValue(box(600, 644))
    control.focus()
    expect(scrolled).not.toHaveBeenCalled()
  })

  it('stays where it is when the tray scrolls with the page', () => {
    const { scrolled } = page('static')
    const control = screen.getByRole('button', { name: 'Ask me' })
    vi.spyOn(control, 'getBoundingClientRect').mockReturnValue(box(628, 672))
    control.focus()
    expect(scrolled).not.toHaveBeenCalled()
  })

  it('leaves the page where it is when the route around the tray takes focus', () => {
    const { scrolled, tray } = page('sticky')
    const route = tray.parentElement
    if (!route) throw new Error('the tray has no page around it')
    route.tabIndex = -1
    vi.spyOn(route, 'getBoundingClientRect').mockReturnValue(box(168, 1152))
    route.focus()
    expect(route).toHaveFocus()
    expect(scrolled).not.toHaveBeenCalled()
  })

  it("leaves the tray's own controls to the browser", () => {
    const { scrolled } = page('sticky')
    const save = screen.getByRole('button', { name: 'Save draft' })
    vi.spyOn(save, 'getBoundingClientRect').mockReturnValue(box(700, 744))
    save.focus()
    expect(scrolled).not.toHaveBeenCalled()
  })
})

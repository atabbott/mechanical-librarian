import { act, render, screen } from '@testing-library/react'
import { useRef } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { drawerQuery, useAttentionRail } from '../src/attentionRail'

// The parts of Library the rail works with: the toolbar that toggles it, the
// selected work's header the route focuses, the works beside it, and an open
// dialog over them all. The rail is on the page only while it is open.
const Library = ({
  attention,
  use,
}: {
  attention: 'open' | undefined
  use: (focus: ReturnType<typeof useAttentionRail>) => void
}) => {
  const rail = useRef<HTMLElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const toggle = useRef<HTMLButtonElement>(null)
  use(useAttentionRail(attention, { rail, heading, toggle }))
  return (
    <>
      <nav aria-label="Primary workspace" />
      <main id="main-content">
        <div role="toolbar">
          <button ref={toggle}>Attention</button>
        </div>
        <div data-testid="workspace">
          <section aria-label="Works">
            <h2 data-route-focus tabIndex={-1}>
              A Book
            </h2>
          </section>
          {attention === 'open' ? (
            <aside aria-label="Attention queue" ref={rail} tabIndex={-1}>
              <h2 ref={heading} tabIndex={-1}>
                Needs you
              </h2>
              <button>Title, A Book</button>
            </aside>
          ) : null}
        </div>
        <dialog open>Keyboard shortcuts</dialog>
      </main>
    </>
  )
}

const openLibrary = (attention?: 'open') => {
  let focus: ReturnType<typeof useAttentionRail> | undefined
  const use = (next: ReturnType<typeof useAttentionRail>) => {
    focus = next
  }
  const page = render(<Library attention={attention} use={use} />)
  return {
    show: (next?: 'open') => page.rerender(<Library attention={next} use={use} />),
    returnFocus: (toWork: boolean) => focus?.returnFocus(toWork),
    cancelOpeningReveal: () => focus?.cancelOpeningReveal(),
  }
}
const heading = () => screen.getByRole('heading', { name: 'Needs you' })
const toggle = () => screen.getByRole('button', { name: 'Attention' })
const frames = (count: number) =>
  act(() => {
    for (let frame = 0; frame < count; frame += 1) vi.advanceTimersToNextFrame()
  })

describe('the focus of the Attention rail', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('moves to the rail’s heading as it opens, scrolling no further than to show it', () => {
    const library = openLibrary()
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    const reveal = vi.spyOn(Element.prototype, 'scrollIntoView')
    library.show('open')
    frames(2)
    expect(heading()).toHaveFocus()
    expect(focus.mock.calls).toEqual([[{ preventScroll: true }]])
    expect(reveal.mock.calls).toEqual([[{ block: 'nearest' }]])
  })

  it('stays on a row the owner reached before the rail was revealed', () => {
    openLibrary('open')
    const row = screen.getByRole('button', { name: 'Title, A Book' })
    row.focus()
    frames(2)
    expect(row).toHaveFocus()
  })

  it('moves to the heading from the rail itself', () => {
    openLibrary('open')
    screen.getByRole('complementary', { name: 'Attention queue' }).focus()
    frames(2)
    expect(heading()).toHaveFocus()
  })

  it.each([
    ['to the toggle', false, toggle],
    ['to the selected work the rail covered', true, () => screen.getByText('A Book')],
  ])('goes back %s when the owner closes the rail, without scrolling', (_, toWork, target) => {
    const library = openLibrary('open')
    frames(2)
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    library.returnFocus(toWork)
    library.show()
    frames(2)
    expect(target()).toHaveFocus()
    expect(focus.mock.calls).toEqual([[{ preventScroll: true }]])
  })

  it('does not go to the toggle when the rail goes away without being closed', () => {
    const library = openLibrary('open')
    frames(2)
    library.show()
    frames(3)
    expect(toggle()).not.toHaveFocus()
  })

  it.each([0, 1])('does not move to a rail closed %i frames after it opened', (passed) => {
    const library = openLibrary('open')
    frames(passed)
    library.cancelOpeningReveal()
    frames(3)
    expect(document.body).toHaveFocus()
  })
})

describe('the Attention rail as a drawer', () => {
  // The window's width, as whether it is in the drawer's range.
  const resizable = (matches: boolean) => {
    const drawer = Object.assign(new EventTarget(), { matches })
    vi.stubGlobal('matchMedia', (query: string) =>
      query === drawerQuery ? drawer : Object.assign(new EventTarget(), { matches: false }),
    )
    return (next: boolean) => {
      drawer.matches = next
      drawer.dispatchEvent(new Event('change'))
    }
  }
  const inert = () =>
    [...document.body.querySelectorAll('[inert]')].map((node) => node.getAttribute('aria-label'))
  const previous = window.matchMedia
  afterEach(() => {
    vi.stubGlobal('matchMedia', previous)
  })

  it('holds the page still except for itself, its toggle and an open dialog', () => {
    resizable(true)
    openLibrary('open')
    expect(inert()).toEqual(['Primary workspace', 'Works'])
  })

  it('gives the page back when the owner closes it', () => {
    resizable(true)
    const library = openLibrary('open')
    library.show()
    expect(inert()).toEqual([])
  })

  it('holds the page only while the window is in the drawer’s range', () => {
    const resize = resizable(true)
    openLibrary('open')
    resize(false)
    expect(inert()).toEqual([])
    resize(true)
    expect(inert()).toEqual(['Primary workspace', 'Works'])
  })
})

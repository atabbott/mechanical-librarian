import { useEffect, useRef } from 'react'
import type { RefObject } from 'react'

// The Attention rail's focus lifecycle on Library: opening reveals and focuses
// its heading and closing hands focus back without trapping the page.
export const useAttentionRail = (
  attention: string | undefined,
  {
    rail,
    heading,
    toggle,
    detail = false,
  }: {
    rail: RefObject<HTMLElement | null>
    heading: RefObject<HTMLHeadingElement | null>
    toggle: RefObject<HTMLButtonElement | null>
    detail?: boolean
  },
) => {
  // Close and Escape hand focus back to the toggle that opened the rail.
  const returnToToggle = useRef(false)
  const returnToWork = useRef(false)
  // A close reaches the route one navigation later, so the opening reveal
  // must not focus or scroll a rail that is already going away (#1563).
  const cancelOpeningReveal = useRef<(() => void) | null>(null)

  useEffect(() => {
    const opened = attention === 'open' && !detail
    if (!opened && !returnToToggle.current) return
    returnToToggle.current = false
    let focusFrame = 0
    const routeFrame = requestAnimationFrame(() => {
      focusFrame = requestAnimationFrame(() => {
        // Closing returns focus from the rail it left, or from where the
        // route's own focus put it, never from a field the owner moved to.
        const active = document.activeElement
        const routeTarget = document.querySelector('#main-content [data-route-focus]')
        // At 760px and below closing over a selected work reveals that work,
        // so focus stays on its header there rather than the toggle above it.
        if (opened) {
          // An owner who already moved into the rail, as a Load more whose
          // page lands before a slow page's frames does, keeps their place.
          if (active && active !== rail.current && rail.current?.contains(active)) return
          heading.current?.focus({ preventScroll: true })
          heading.current?.scrollIntoView({ block: 'nearest' })
        } else if (
          !active ||
          active === document.body ||
          active === routeTarget ||
          rail.current?.contains(active)
        ) {
          ;(returnToWork.current && routeTarget instanceof HTMLElement
            ? routeTarget
            : toggle.current
          )?.focus({ preventScroll: true })
        }
      })
    })
    const cancel = () => {
      cancelAnimationFrame(routeFrame)
      cancelAnimationFrame(focusFrame)
    }
    if (opened) cancelOpeningReveal.current = cancel
    return () => {
      cancel()
      if (cancelOpeningReveal.current === cancel) cancelOpeningReveal.current = null
    }
  }, [attention, detail, heading, rail, toggle])

  return {
    // Close and Escape: focus goes back to the toggle, or at 760px and below
    // to the selected work the closing rail uncovers.
    returnFocus: (toWork: boolean) => {
      returnToToggle.current = true
      returnToWork.current = toWork
    },
    cancelOpeningReveal: () => cancelOpeningReveal.current?.(),
  }
}

import { useEffect } from 'react'
import type { RefObject } from 'react'

export const useRouteReadyFocus = (
  identity: string,
  preserveFocusedSearch = false,
  /** Where focus was when a debounced search that readies this route was asked for. */
  searchRequestedFromRef?: RefObject<Element | null>,
) => {
  useEffect(() => {
    // Whoever holds focus at the moment the route becomes ready. The move is
    // deferred a frame so the new content is laid out first, and in that gap a
    // pointer or keyboard interaction can land on a control inside it. Taking
    // focus back then loses the interaction: the key that follows reaches this
    // container instead of the control the reader chose. So the move only
    // applies while focus is still where the route left it.
    const path = window.location.pathname
    const main = document.querySelector<HTMLElement>('#main-content')
    const focusIdentity = `${path}:${identity}`
    if (main && main.dataset.routeFocusIdentity !== focusIdentity)
      delete main.dataset.routeFocusIdentity
    const held = document.activeElement
    // A debounced search lands a moment after it was asked for. A control the
    // owner moved to in that gap keeps focus; the control that asked, or a
    // page that dropped focus as it redrew, still hands it on (#2287).
    const requestedFrom = searchRequestedFromRef?.current ?? null
    if (searchRequestedFromRef) searchRequestedFromRef.current = null
    const movedDuringSearch =
      requestedFrom !== null &&
      held !== null &&
      held !== requestedFrom &&
      held !== document.body &&
      held.isConnected
    let keptRemoval: MutationObserver | null = null
    let handOn = 0
    const frame = requestAnimationFrame(() => {
      if (main?.dataset.routeFocusIdentity === focusIdentity) return
      if (movedDuringSearch && document.activeElement === held) {
        // The kept control can still go as the search's results replace it.
        // Focus then drops to the page, so it goes on to the route target as
        // it would have; once the owner moves on, nothing more is watched.
        keptRemoval = new MutationObserver(() => {
          if (document.activeElement === held) return
          keptRemoval?.disconnect()
          if (held.isConnected) return
          // A frame later, so a page's own effect that places dropped focus
          // (Try again, the first row Load more added) acts first.
          handOn = requestAnimationFrame(() => {
            const active = document.activeElement
            if (active !== null && active !== document.body) return
            document
              .querySelector<HTMLElement>('#main-content [data-route-focus]')
              ?.focus({ preventScroll: true })
          })
        })
        keptRemoval.observe(main ?? document.body, { childList: true, subtree: true })
        return
      }
      const target = document.querySelector<HTMLElement>('#main-content [data-route-focus]')
      if (document.activeElement !== held && document.activeElement !== target) return
      // Library's debounced search updates its URL while the owner is typing.
      // Keep that input's caret; pagination and route controls still move focus.
      if (preserveFocusedSearch && held?.matches('input[type="search"]') && main?.contains(held))
        return
      if (!target) return
      if (document.activeElement !== target) target.focus({ preventScroll: true })
      if (main) main.dataset.routeFocusIdentity = focusIdentity
    })
    return () => {
      cancelAnimationFrame(frame)
      keptRemoval?.disconnect()
      cancelAnimationFrame(handOn)
    }
  }, [identity, preserveFocusedSearch, searchRequestedFromRef])
}
// The open field's heading, the place focus returns to when the control that
// was used is gone.
export const focusFieldHeading = () => {
  const heading = document.querySelector<HTMLElement>('.decision-canvas > header h3')
  heading?.setAttribute('tabindex', '-1')
  heading?.focus({ preventScroll: true })
  return heading
}

// The open field's tab, the place focus goes to when the field that held it
// has left the page.
export const focusOpenTab = () => {
  const tab = document.querySelector<HTMLElement>('.field-filmstrip [aria-current="true"]')
  tab?.focus({ preventScroll: true })
  return tab
}

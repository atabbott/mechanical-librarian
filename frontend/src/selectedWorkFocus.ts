import { useEffect, useRef, type RefObject } from 'react'

// Selected-work focus and recovery belong together: retries, queue selections,
// and a failed refresh all return focus to the work the owner is reading.
export const useSelectedWorkFocus = ({
  preview,
  field,
  selectedDetailReady,
  selectedReadError,
  selectedReadLoading,
  selectedReadStale,
  leaving,
  detailErrors,
  attentionErrors,
  selectedDetailRetryButton,
  revealQueueChoiceRef,
}: {
  preview: string | undefined
  field: string | undefined
  selectedDetailReady: boolean
  selectedReadError: boolean
  selectedReadLoading: boolean
  selectedReadStale: boolean
  leaving: boolean
  detailErrors: number
  attentionErrors: number
  selectedDetailRetryButton: RefObject<HTMLButtonElement | null>
  revealQueueChoiceRef: RefObject<boolean>
}) => {
  const selectedDetailRetry = useRef<string | null>(null)
  const selectedDetailShown = useRef<string | null>(null)
  useEffect(() => {
    selectedDetailRetry.current = null
    selectedDetailShown.current = null
  }, [preview])
  // A read with no data goes back to pending when retried, so the loading line
  // replaces its Try again: the workspace, which stays, holds focus until the
  // settled read takes it. A read that still holds data keeps Try again
  // mounted, and focus stays on it.
  const holdSelectedRetry = (replaced: boolean) => {
    selectedDetailRetry.current = preview ?? null
    if (replaced)
      document
        .querySelector<HTMLElement>('#main-content .workspace-detail')
        ?.focus({ preventScroll: true })
  }
  useEffect(() => {
    // An error is settled only once it renders: while another read is still
    // in flight the work shows as loading, and its Try again or Reload does
    // not exist yet to take focus.
    const selectedDetailSettled = selectedDetailReady || (selectedReadError && !selectedReadLoading)
    if (!selectedDetailSettled) return
    const workspace = document.querySelector<HTMLElement>('#main-content .workspace-detail')
    const active = document.activeElement
    // A selected-work retry holds focus on the workspace while it reads.
    const restoreAfterRetry =
      selectedDetailRetry.current === preview && (active === document.body || active === workspace)
    if (workspace && active === workspace && selectedDetailReady)
      workspace.querySelector<HTMLElement>('[data-route-focus]')?.focus({ preventScroll: true })
    else if (restoreAfterRetry) {
      if (selectedReadError) selectedDetailRetryButton.current?.focus({ preventScroll: true })
      else
        workspace?.querySelector<HTMLElement>('[data-route-focus]')?.focus({ preventScroll: true })
    }
    selectedDetailRetry.current = null
    if (selectedDetailReady) selectedDetailShown.current = preview ?? null
    // A retried read that fails again with its Try again still mounted
    // changes none of the states above: its new error is what settles it.
  }, [
    selectedReadError,
    selectedReadLoading,
    selectedReadStale,
    preview,
    selectedDetailReady,
    detailErrors,
    attentionErrors,
    selectedDetailRetryButton,
  ])
  // A work chosen from the attention queue takes focus on its header without
  // scrolling. With enlarged text the header can sit below the fold, or under
  // the masthead, so once it holds focus it is brought fully into view; the
  // page's scroll padding keeps it clear of the masthead (#1487). Where Back to
  // works leads the work, the reveal starts there instead, so it stays in view
  // with the header beneath it, as much of it as the screen holds (#1530).
  useEffect(() => {
    if (!revealQueueChoiceRef.current || !(selectedDetailReady || selectedReadError)) return
    revealQueueChoiceRef.current = false
    let revealFrame = 0
    const focusFrame = requestAnimationFrame(() => {
      revealFrame = requestAnimationFrame(() => {
        const active = document.activeElement
        if (!(active instanceof HTMLElement && active.closest('#main-content .workspace-detail')))
          return
        const back = document.querySelector<HTMLElement>('.compact-workspace-back')
        if (!back?.getClientRects().length) {
          active.scrollIntoView({ block: 'nearest' })
          return
        }
        const masthead = document.querySelector<HTMLElement>('.masthead')?.getBoundingClientRect()
        const clear = Math.max(0, masthead?.bottom ?? 0)
        const top = back.getBoundingClientRect().top
        if (top < clear || active.getBoundingClientRect().bottom > window.innerHeight)
          window.scrollBy({ top: top - clear })
      })
    })
    return () => {
      cancelAnimationFrame(focusFrame)
      cancelAnimationFrame(revealFrame)
    }
  }, [preview, field, selectedDetailReady, selectedReadError, revealQueueChoiceRef])
  // A detail that was shown and then could not be read again, as after a
  // command whose follow-up reads fail, takes away the control that had focus;
  // its Try again takes focus rather than the page (#1288).
  useEffect(() => {
    if (!preview || !selectedReadError || leaving) return
    if (document.activeElement !== document.body) return
    if (selectedDetailShown.current !== preview) return
    selectedDetailRetryButton.current?.focus({ preventScroll: true })
  }, [leaving, preview, selectedReadError, selectedDetailRetryButton])
  return holdSelectedRetry
}

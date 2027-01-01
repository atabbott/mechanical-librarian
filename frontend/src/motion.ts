import { useLayoutEffect, useState, useSyncExternalStore } from 'react'

// The same live preference serves CSS, native progress and horizontal scrolling.
export const reducedMotion = () =>
  document.documentElement.dataset.reducedMotion === 'always-reduced' ||
  (typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches)

const subscribe = (changed: () => void) => {
  const media =
    typeof window.matchMedia === 'function'
      ? window.matchMedia('(prefers-reduced-motion: reduce)')
      : null
  const observer = new MutationObserver(changed)
  observer.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ['data-reduced-motion'],
  })
  if (media && typeof media.addEventListener === 'function')
    media.addEventListener('change', changed)
  return () => {
    observer.disconnect()
    if (media && typeof media.removeEventListener === 'function')
      media.removeEventListener('change', changed)
  }
}
export const useReducedMotion = () => useSyncExternalStore(subscribe, reducedMotion)

// Retain only the pixels of a closing overlay. Callers remove its interactive
// semantics immediately; the timer owns disposal, never animationend.
export const useMotionPresence = (open: boolean) => {
  const reduced = useReducedMotion()
  const [retained, setRetained] = useState(open)
  const [previous, setPrevious] = useState({ open, reduced })
  if (previous.open !== open || previous.reduced !== reduced) {
    setPrevious({ open, reduced })
    if (open || reduced) setRetained(open)
  }
  useLayoutEffect(() => {
    if (open || reduced) return
    const timer = window.setTimeout(() => setRetained(false), 120)
    return () => window.clearTimeout(timer)
  }, [open, reduced])
  return open || (!reduced && retained)
}

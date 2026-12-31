import { useState } from 'react'
import type { ReactNode } from 'react'

// One line that names an option the owner has not turned on, beside what it
// would act on. Hide takes it away in this browser: a cookie, as Covers' picks
// use, so the workspace keeps no browser storage (docs/architecture/security.md).

const hiddenNow = (cookie: string) =>
  new RegExp(`(?:^|; )${cookie}=hidden(?:;|$)`, 'u').test(document.cookie)

export function OptionHint({
  cookie,
  children,
  onHidden,
}: {
  cookie: string
  children: ReactNode
  /** Where focus goes once Hide is gone. */
  onHidden: () => HTMLElement | null
}) {
  const [hidden, setHidden] = useState(() => hiddenNow(cookie))
  if (hidden) return null
  return (
    <div className="option-hint">
      {children}
      <button
        type="button"
        className="covers-picks-hide"
        onClick={() => {
          try {
            const secure = location.protocol === 'https:' ? '; Secure' : ''
            document.cookie = `${cookie}=hidden; Path=/; Max-Age=31536000; SameSite=Strict${secure}`
          } catch {
            // Cookies refused: it goes for this page view and shows again on the next.
          }
          setHidden(true)
          requestAnimationFrame(() => onHidden()?.focus())
        }}
      >
        Hide
      </button>
    </div>
  )
}

import { useEffect } from 'react'
import type { QueryClient } from '@tanstack/react-query'

import type { ReviewHttp } from './api/http'
import { prefetchBackgroundQuery } from './queryWork'
import { detailQuery } from './router'

/**
 * Warm the work the next-work control would open, once, while the owner is on
 * a case, so it opens from the cache (#2117). It is one background read per
 * target and none while the tab is hidden: a hidden tab warms on its return.
 * A `case` frame or resync drops the entry while nothing holds it, so a warmed
 * work never shows a choice the server has since changed.
 */
export const useNextCasePrefetch = (
  http: ReviewHttp,
  queryClient: QueryClient,
  target: string | undefined,
): void => {
  useEffect(() => {
    if (!target) return
    const warm = () => {
      if (document.visibilityState === 'hidden') return
      document.removeEventListener('visibilitychange', warm)
      prefetchBackgroundQuery(queryClient, detailQuery(http, target))
    }
    document.addEventListener('visibilitychange', warm)
    warm()
    return () => document.removeEventListener('visibilitychange', warm)
  }, [http, queryClient, target])
}

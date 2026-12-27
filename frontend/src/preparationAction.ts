import { useMutation } from '@tanstack/react-query'
import type { QueryClient } from '@tanstack/react-query'
import { useRef } from 'react'

import { refusalCopy, uncertainWriteOutcome } from './api/http'
import type { PreparationActionPath, ReviewHttp } from './api/http'
import { invalidateBackgroundQueries, invalidateForegroundQueries } from './queryWork'

/**
 * Pause, resume or scan, from the masthead or from Activity (#2260). `command`
 * makes a button's press handler: its button is aria-disabled rather than
 * disabled, so focus stays on it, and a press is dropped while one is pending
 * or the command is refused.
 */
export const usePreparationAction = (http: ReviewHttp, queryClient: QueryClient) => {
  const pending = useRef(false)
  const action = useMutation({
    mutationFn: (path: PreparationActionPath) => http.preparationAction(path),
    retry: false,
    onSettled: async () => {
      pending.current = false
      await invalidateForegroundQueries(queryClient, { queryKey: ['review-preparation'] })
      await Promise.all([
        invalidateBackgroundQueries(queryClient, { queryKey: ['library'] }),
        invalidateBackgroundQueries(queryClient, { queryKey: ['attention'] }),
      ])
    },
  })
  return {
    pending: action.isPending,
    failure: action.isError
      ? uncertainWriteOutcome(action.error)
        ? 'No answer came back. Check whether the change took effect before pressing again.'
        : refusalCopy(action.error, 'Preparation did not change. Try again.')
      : null,
    command: (path: PreparationActionPath, refused: boolean) => () => {
      if (refused || pending.current) return
      pending.current = true
      action.mutate(path)
    },
  }
}

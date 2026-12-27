import { useIsMutating, useMutation } from '@tanstack/react-query'
import type { QueryClient } from '@tanstack/react-query'

import { refusalCopy, uncertainWriteOutcome } from './api/http'
import type { PreparationActionPath, ReviewHttp } from './api/http'
import { invalidateBackgroundQueries, invalidateForegroundQueries } from './queryWork'

const preparationActionKey = ['preparation-action']

/**
 * Pause, resume or scan, from the masthead or from Activity (#2260). `command`
 * makes a button's press handler: its button is aria-disabled rather than
 * disabled, so focus stays on it, and a press is dropped while the command is
 * refused or while either place has one under way, its fresh reads included. A
 * late resume could otherwise undo a pause pressed after it.
 */
export const usePreparationAction = (http: ReviewHttp, queryClient: QueryClient) => {
  const pending = useIsMutating({ mutationKey: preparationActionKey }) > 0
  const action = useMutation({
    mutationKey: preparationActionKey,
    mutationFn: (path: PreparationActionPath) => http.preparationAction(path),
    retry: false,
    onSettled: async () => {
      await invalidateForegroundQueries(queryClient, { queryKey: ['review-preparation'] })
      await Promise.all([
        invalidateBackgroundQueries(queryClient, { queryKey: ['library'] }),
        invalidateBackgroundQueries(queryClient, { queryKey: ['attention'] }),
      ])
    },
  })
  return {
    pending,
    failure: action.isError
      ? uncertainWriteOutcome(action.error)
        ? 'No answer came back. Check whether the change took effect before pressing again.'
        : refusalCopy(action.error, 'Preparation did not change. Try again.')
      : null,
    command: (path: PreparationActionPath, refused: boolean) => () => {
      if (refused || queryClient.isMutating({ mutationKey: preparationActionKey })) return
      action.mutate(path)
    },
  }
}

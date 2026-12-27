import { invalidateForegroundQueries } from '../queryWork'
import { useIsMutating, useMutation, useQueryClient } from '@tanstack/react-query'
import { refusalCopy, uncertainWriteOutcome } from '../api/http'
import type { DescriptionAdviceView } from '../api/http'
import { useReviewContext } from '../router'
import { descriptionAdviceStatus } from '../descriptionAdviceStatus'
import { SettingsPathText } from './SettingsPathText'

export const DescriptionAdvicePreparation = ({
  advice,
  reviewCaseId,
  disabled,
}: {
  advice: DescriptionAdviceView
  reviewCaseId: string
  disabled: boolean
}) => {
  const { http } = useReviewContext()
  const cache = useQueryClient()
  // Keyed by work, so a request still running when the owner comes back from
  // another work still shows as running (#2680).
  const mutationKey = ['description-advice-retry', reviewCaseId]
  const retry = useMutation({
    mutationKey,
    mutationFn: () => http.retryDescriptionAdvice(reviewCaseId),
    retry: false,
    onSuccess: () => {
      void invalidateForegroundQueries(cache, { queryKey: ['review-case', reviewCaseId] })
    },
    onError: () => {
      void invalidateForegroundQueries(cache, { queryKey: ['review-case', reviewCaseId] })
    },
  })
  const pending = useIsMutating({ mutationKey, exact: true }) > 0
  const busy = advice.state === 'requested' || advice.state === 'running'
  return (
    <div className="description-advice-preparation">
      {!advice.candidate ? (
        <p role="status">
          {advice.engine} · {advice.model}.{' '}
          <SettingsPathText text={descriptionAdviceStatus(advice)} />
        </p>
      ) : null}
      {!busy ? (
        <button
          disabled={disabled}
          aria-disabled={pending || retry.isSuccess || undefined}
          aria-busy={pending || undefined}
          onClick={() => {
            if (!pending && !retry.isSuccess) retry.mutate()
          }}
        >
          {pending ? 'Requesting retry…' : 'Retry description advice'}
        </button>
      ) : null}
      {retry.isSuccess ? <p role="status">New advice requested.</p> : null}
      {retry.isError ? (
        <p role="alert">
          {uncertainWriteOutcome(retry.error)
            ? 'No answer came back. Check whether new advice was requested before retrying.'
            : refusalCopy(
                retry.error,
                'New advice could not be requested. Reload the page, then retry.',
              )}
        </p>
      ) : null}
    </div>
  )
}

import { invalidateForegroundQueries } from '../queryWork'
import { useMutation, useQueryClient } from '@tanstack/react-query'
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
  const retry = useMutation({
    mutationFn: () => http.retryDescriptionAdvice(reviewCaseId),
    retry: false,
    onSuccess: () => {
      void invalidateForegroundQueries(cache, { queryKey: ['review-case', reviewCaseId] })
    },
    onError: () => {
      void invalidateForegroundQueries(cache, { queryKey: ['review-case', reviewCaseId] })
    },
  })
  const busy = advice.state === 'requested' || advice.state === 'running'
  // One refused at the daily limit is asked for again once the limit resets,
  // as its status says, so it offers no retry of its own (#2798).
  const limited = advice.failure === 'daily_limit'
  return (
    <div className="description-advice-preparation">
      {!advice.candidate ? (
        <p role="status">
          {advice.engine} · {advice.model}.{' '}
          <SettingsPathText text={descriptionAdviceStatus(advice)} />
        </p>
      ) : null}
      {!busy && !limited ? (
        <button
          disabled={disabled}
          aria-disabled={retry.isPending || retry.isSuccess || undefined}
          aria-busy={retry.isPending || undefined}
          onClick={() => {
            if (!retry.isPending && !retry.isSuccess) retry.mutate()
          }}
        >
          {retry.isPending ? 'Requesting retry…' : 'Retry description advice'}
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

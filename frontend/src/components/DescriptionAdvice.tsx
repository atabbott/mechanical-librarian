import { invalidateForegroundQueries, queryWorkClass } from '../queryWork'
import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useRef } from 'react'
import { refusalCopy, uncertainWriteOutcome } from '../api/http'
import type { DescriptionAdviceView } from '../api/http'
import { useReviewContext } from '../router'
import { descriptionAdviceStatus } from '../descriptionAdviceStatus'
import { retryRefused, unpriced, useReviewerSpending } from '../reviewerSpending'
import { OptionHint } from './OptionHint'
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
  // One refused at the daily limit is asked for again once the limit resets,
  // and one refused while its service is paused once the pause ends, as its
  // status says, so neither offers a retry of its own (#2798, ADR-0120).
  const limited = advice.failure === 'daily_limit' || advice.failure === 'unconfirmed_charges'
  // The spending view says whether its model lists no price, and whether the
  // monthly limit would refuse a retry now, which is then not offered; an
  // owner's retry of a held suggestion goes out (ADR-0120).
  const spending = useReviewerSpending(
    http,
    advice.failure === 'spending_limit' || (!busy && !limited),
  )
  const refused = retryRefused(spending.data, 'description_rewrite')
  // Text Automatic could have applied, had the owner turned that on.
  const ready =
    advice.current &&
    advice.readable &&
    advice.candidate !== null &&
    advice.candidate.output.disposition !== 'needs_review'
  const settings = useQuery({
    queryKey: ['settings'],
    queryFn: (context) => http.getSettings(context.signal, queryWorkClass(context)),
    enabled: ready,
    retry: false,
  }).data
  // Turning it on applies nothing where Policy leaves descriptions to the owner.
  const automatic =
    useQuery({
      queryKey: ['policy', 'state'],
      queryFn: (context) => http.getPolicyState(context.signal, queryWorkClass(context)),
      enabled: ready,
      staleTime: 15_000,
      retry: false,
    }).data?.profile.destinations.description_fill === 'automatic'
  const region = useRef<HTMLDivElement>(null)
  return (
    <div ref={region} tabIndex={-1} className="description-advice-preparation">
      {ready &&
      automatic &&
      settings?.authority !== 'file' &&
      settings?.document.description_advice.automatic_application === false ? (
        <OptionHint cookie="ml_description_advice_hint" onHidden={() => region.current}>
          <p>
            The adviser suggests descriptions. Automatic can apply them for you too, once you turn
            it on in{' '}
            <Link to="/policy" search={{ section: 'curation' }} hash="description-advice">
              Description advice
            </Link>
            .
          </p>
        </OptionHint>
      ) : null}
      {!advice.candidate ? (
        <p role="status">
          {advice.engine} · {advice.model}.{' '}
          <SettingsPathText
            text={descriptionAdviceStatus(
              advice,
              false,
              unpriced(spending.data, 'description_rewrite'),
            )}
          />
        </p>
      ) : null}
      {!busy && !limited && !refused ? (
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

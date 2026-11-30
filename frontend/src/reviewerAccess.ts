// Reviewer access's controller: the access read, the owner's draft key and
// model, the confirmation steps, and the one command they all share, with the
// words for its failure. Split out of the reviewer access panel under the
// function-size rule (#1571).
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'

import { ApiError, CsrfRenewedError, sessionRefreshedCopy, uncertainWriteOutcome } from './api/http'
import type { ReviewHttp, ReviewerAccessView } from './api/http'
import { queryWorkClass, useRequiredQuery as useQuery } from './queryWork'

type Action =
  | { kind: 'without'; revision: number }
  | { kind: 'openrouter'; revision: number; key: string; model: string }
  | { kind: 'openrouter-clear'; revision: number }
  | { kind: 'openrouter-refresh' }

export const failureCopy: Readonly<Record<string, string>> = {
  invalid_key: 'OpenRouter rejected this key. Replace it and validate again.',
  quota_exhausted: 'OpenRouter credits are used up. Add credits, then refresh the status.',
  rate_limited: 'OpenRouter is rate limited. Wait, then refresh the status.',
  model_unavailable: 'That model is unavailable. Choose another vision model and validate again.',
  model_text_only: 'That model cannot inspect covers. Choose a model with image input.',
  malformed_response:
    'OpenRouter’s answer could not be read. Retry later, or choose another model.',
  unreachable: 'OpenRouter could not be reached. Check network access, then retry.',
  response_too_large:
    'OpenRouter returned an answer too large to read. Retry later, or choose another model.',
  timed_out: 'OpenRouter did not answer in time. Check network access, then retry.',
  data_policy_refused:
    'No provider for this model accepts your OpenRouter data policy. Change your privacy settings on OpenRouter, or choose another model.',
  image_limit_exceeded:
    'That model accepts fewer images than a cover review sends. Choose another vision model.',
  access_changed: 'Reviewer settings changed elsewhere. Reload, then try again.',
  reviewer_access_stale: 'Reviewer settings changed elsewhere. Reload, then try again.',
}

// The words for a failed reviewer command, in precedence order: a renewed
// session, OpenRouter's pre-save probe, an uncertain write, then the server's
// refusal code. Split out of the hook under the function-size rule (#1617).
const reviewerMutationFailure = (error: Error | null, action: Action | undefined) =>
  error instanceof CsrfRenewedError
    ? sessionRefreshedCopy
    : // OpenRouter's probe raises these before anything is saved.
      error instanceof ApiError &&
        action?.kind === 'openrouter' &&
        (error.code === 'unreachable' || error.code === 'timed_out')
      ? (failureCopy[error.code] ?? 'The reviewer change was refused. Reload and try again.')
      : uncertainWriteOutcome(error)
        ? 'No answer came back. Check whether the reviewer change was saved before trying again.'
        : error instanceof ApiError
          ? (failureCopy[error.code] ?? 'The reviewer change was refused. Reload and try again.')
          : 'The reviewer change was not applied. Reload and try again.'

export const useReviewerAccess = (http: ReviewHttp) => {
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: ['reviewer-access'] as const,
    queryFn: (queryContext) =>
      http.getReviewerAccess(queryContext.signal, queryWorkClass(queryContext)),
    retry: false,
  })
  const [model, setModel] = useState('')
  const [key, setKey] = useState('')
  const [confirmClear, setConfirmClear] = useState<'openrouter' | null>(null)
  const [confirmReplace, setConfirmReplace] = useState<'openrouter' | null>(null)
  const openrouterClearTrigger = useRef<HTMLButtonElement>(null)
  const openrouterReplaceTrigger = useRef<HTMLButtonElement>(null)
  const accessRetryTrigger = useRef<HTMLButtonElement>(null)
  const cancelClear = () => {
    setConfirmClear(null)
    window.setTimeout(() => openrouterClearTrigger.current?.focus(), 0)
  }
  const cancelReplace = () => {
    setConfirmReplace(null)
    window.setTimeout(() => openrouterReplaceTrigger.current?.focus(), 0)
  }
  const mutation = useMutation({
    mutationFn: async (action: Action): Promise<ReviewerAccessView> => {
      if (action.kind === 'without') return http.selectReviewer(null, action.revision)
      if (action.kind === 'openrouter-clear') return http.clearOpenRouter(action.revision)
      if (action.kind === 'openrouter-refresh') return http.refreshOpenRouter()
      return http.configureOpenRouter({
        expected_revision: action.revision,
        api_key: action.key,
        model: action.model,
      })
    },
    onError: async (error) => {
      // The change may have been saved; reload the authoritative access.
      if (uncertainWriteOutcome(error)) await query.refetch()
    },
    onSuccess: (result) => {
      setKey('')
      setConfirmClear(null)
      setConfirmReplace(null)
      queryClient.setQueryData(['reviewer-access'], result)
    },
  })
  return {
    query,
    mutation,
    mutationFailure: reviewerMutationFailure(mutation.error, mutation.variables),
    model,
    setModel,
    key,
    setKey,
    confirmClear,
    setConfirmClear,
    confirmReplace,
    setConfirmReplace,
    cancelClear,
    cancelReplace,
    openrouterClearTrigger,
    openrouterReplaceTrigger,
    accessRetryTrigger,
  }
}
export type ReviewerAccessController = ReturnType<typeof useReviewerAccess>

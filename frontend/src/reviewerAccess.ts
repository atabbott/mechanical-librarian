// Reviewer access's controller: both access reads, the revision gate between
// them, and the one command every Services and Tasks control shares, with the
// words for its failure. Split out of the reviewer access panel under the
// function-size rule (#1571).
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef } from 'react'

import { ApiError, CsrfRenewedError, sessionRefreshedCopy, uncertainWriteOutcome } from './api/http'
import type { SpendingAnswer } from './api/http'
import type {
  LabEngine,
  ModelFamily,
  ReviewHttp,
  ReviewerAccessView,
  ReviewerLabAccessView,
  ReviewerTask,
} from './api/http'
import { modelFamilyLabels } from './labels'
import {
  invalidateForegroundQueries,
  queryWorkClass,
  useRequiredQuery as useQuery,
} from './queryWork'

export type ReviewerService = LabEngine | 'openrouter'
export const reviewerServiceNames = {
  anthropic: 'Anthropic',
  openai: 'OpenAI',
  openrouter: 'OpenRouter',
} satisfies Record<ReviewerService, string>
// Each task's choice is one of these; `openrouter` opens the task's own
// OpenRouter controls.
export type TaskChoice = 'off' | 'openrouter' | ModelFamily

export type Action =
  | { kind: 'key'; service: ReviewerService; key: string }
  | { kind: 'remove'; service: ReviewerService }
  | {
      kind: 'family'
      task: ReviewerTask
      engine: LabEngine
      family: ModelFamily
      spending?: SpendingAnswer | undefined
    }
  | { kind: 'off'; task: ReviewerTask }

export const labsKey = ['reviewer-access', 'labs'] as const
// Covers → Taste profile reads whether a model is chosen, so a change to
// either taste task makes its cached view stale.
export const tasteProfileKey = ['covers', 'taste'] as const

export const failureCopy: Readonly<Record<string, string>> = {
  invalid_key: 'OpenRouter rejected this key. Paste another key, then check it again.',
  quota_exhausted: 'OpenRouter is out of credit. Add credit, then refresh the status.',
  spend_limit_reached:
    'This OpenRouter key reached its credit limit. Raise the limit on OpenRouter, then refresh the status.',
  request_refused: 'OpenRouter refused the request. Retry later, or choose another model.',
  rate_limited: 'OpenRouter is limiting requests. Wait, then refresh the status.',
  model_unavailable: 'That model is unavailable. Choose another vision model and test it.',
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

// A lab's refusal of a key check, naming the lab and, where it is about the
// model, the family that was checked.
const labFailureCopy = (code: string, service: string, family: string) =>
  ({
    invalid_key: `${service} rejected this key. Paste another key, then check it again.`,
    quota_exhausted: `${service} is out of credit. Add credit, then check the key again.`,
    spend_limit_reached: `${service} reached the spending limit set on your account. Raise the limit, or wait for it to reset, then check the key again.`,
    request_refused: `${service} refused the request. Retry later.`,
    rate_limited: `${service} is limiting requests. Wait, then try again.`,
    model_unavailable: `${service} does not offer ${family} to this key. Choose another model.`,
    unreachable: `${service} could not be reached. Check network access, then retry.`,
    timed_out: `${service} did not answer in time. Check network access, then retry.`,
    malformed_response: `${service}’s answer could not be read. Retry later.`,
    response_too_large: `${service} returned an answer too large to read. Retry later.`,
  })[code]

export const staleCopy =
  'Reviewer settings changed elsewhere. Check the choices shown, then try again.'
const lostCopy =
  'No answer came back. Check whether the reviewer change was saved before trying again.'

// Every task, in the order the server looks for one that uses a lab.
export const reviewerTasks: readonly ReviewerTask[] = [
  'cover_observation',
  'description_rewrite',
  'cover_taste_build',
  'cover_taste_judge',
]

// The family a lab's key is checked on: the family named, else the first task's
// that uses that lab, else the lab's setup family (as the server picks).
export const checkedFamily = (labs: ReviewerLabAccessView, action: Action): ModelFamily => {
  if (action.kind === 'family') return action.family
  const engine = action.kind === 'key' || action.kind === 'remove' ? action.service : null
  const used = reviewerTasks
    .map((task) => labs.mappings[task])
    .find((mapping) => mapping?.engine === engine)
  return used?.family ?? (engine === 'anthropic' ? 'claude_sonnet' : 'gpt_luna')
}

// The words for a failed command, in precedence order: a renewed session, a
// stale revision, an uncertain write, then the service's refusal (#1617).
export const reviewerMutationFailure = (
  error: Error | null,
  action: Action | undefined,
  labs: ReviewerLabAccessView | undefined,
) => {
  if (error instanceof CsrfRenewedError) return sessionRefreshedCopy
  if (error instanceof ApiError && error.code === 'reviewer_access_stale') return staleCopy
  const service =
    action?.kind === 'family'
      ? action.engine
      : action?.kind === 'key' || action?.kind === 'remove'
        ? action.service
        : 'openrouter'
  // A key check raises these before anything is saved.
  const checked =
    error instanceof ApiError &&
    (action?.kind === 'key' || action?.kind === 'family') &&
    (error.code === 'unreachable' || error.code === 'timed_out')
  if (!checked && uncertainWriteOutcome(error)) return lostCopy
  if (!(error instanceof ApiError))
    return 'The reviewer change was not applied. Reload and try again.'
  const lab =
    service !== 'openrouter' && labs !== undefined && action !== undefined
      ? labFailureCopy(
          error.code,
          reviewerServiceNames[service],
          modelFamilyLabels[checkedFamily(labs, action)],
        )
      : undefined
  return lab ?? failureCopy[error.code] ?? 'The reviewer change was refused. Reload and try again.'
}

// Whether the configured reviewer can be asked about covers. False until the
// reads it rests on arrive.
export const useCoverReviewerReady = (http: ReviewHttp) => {
  const access = useQuery({
    queryKey: ['reviewer-access'] as const,
    queryFn: (context) => http.getReviewerAccess(context.signal, queryWorkClass(context)),
    retry: false,
  })
  // A lab cover reviewer counts while its key is saved (ADR-0109).
  const labs = useQuery({
    queryKey: labsKey,
    queryFn: (context) => http.getReviewerLabAccess(context.signal, queryWorkClass(context)),
    retry: false,
  })
  const lab = labs.isSuccess ? labs.data.mappings.cover_observation : null
  if (lab !== null && labs.isSuccess && labs.data.keys_configured[lab.engine]) return true
  const mapping = access.isSuccess ? access.data.mapping : null
  const currentReviewer = mapping && access.isSuccess ? access.data.openrouter : null
  return (
    currentReviewer !== null &&
    ['configured', 'usable', 'unreachable', 'malformed_response'].includes(currentReviewer.state)
  )
}

/**
 * `onKeyReplaced` runs once a saved key is replaced or removed, even when the
 * row has left the page meanwhile, so Settings can offer the restore point's
 * delete (#2770).
 */
export const useReviewerAccess = (http: ReviewHttp, onKeyReplaced?: () => void) => {
  const queryClient = useQueryClient()
  const query = useQuery({
    queryKey: ['reviewer-access'] as const,
    queryFn: (queryContext) =>
      http.getReviewerAccess(queryContext.signal, queryWorkClass(queryContext)),
    retry: false,
  })
  const labs = useQuery({
    queryKey: labsKey,
    queryFn: (queryContext) =>
      http.getReviewerLabAccess(queryContext.signal, queryWorkClass(queryContext)),
    retry: false,
  })
  const accessRetryTrigger = useRef<HTMLButtonElement>(null)
  // Writes are offered only while both views read the same revision. The
  // older one is read again while they differ and nothing is reading, once
  // for each pair of revisions, so a server that keeps answering the same
  // pair cannot start a loop.
  const viewRevision = query.data?.revision
  const labsRevision = labs.data?.revision
  const reading = query.isFetching || labs.isFetching
  const reread = useRef('')
  useEffect(() => {
    if (viewRevision === undefined || labsRevision === undefined) return
    const pair = `${String(viewRevision)}:${String(labsRevision)}`
    if (viewRevision === labsRevision || reading || reread.current === pair) return
    reread.current = pair
    void (viewRevision < labsRevision ? query.refetch() : labs.refetch())
  }, [viewRevision, labsRevision, reading, query, labs])
  const inSync = viewRevision !== undefined && viewRevision === labsRevision
  const readBoth = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: ['reviewer-access'] }),
      queryClient.invalidateQueries({ queryKey: tasteProfileKey }),
    ])
  const mutation = useMutation({
    mutationFn: async (
      action: Action,
    ): Promise<{ view: ReviewerAccessView } | { labs: ReviewerLabAccessView }> => {
      const revision = viewRevision ?? 0
      if (action.kind === 'off')
        return { view: await http.selectReviewer(null, revision, undefined, action.task) }
      if (action.kind === 'family')
        return {
          labs: await http.configureLab(action.engine, {
            expected_revision: revision,
            api_key: '',
            family: action.family,
            task: action.task,
            ...(action.spending ? { spending: action.spending } : {}),
          }),
        }
      if (action.service === 'openrouter')
        return {
          view: await (action.kind === 'remove'
            ? http.clearOpenRouter(revision)
            : http.configureOpenRouter({ expected_revision: revision, api_key: action.key })),
        }
      return {
        labs: await (action.kind === 'remove'
          ? http.clearLab(action.service, revision)
          : http.configureLab(action.service, {
              expected_revision: revision,
              api_key: action.key,
            })),
      }
    },
    retry: false,
    // Whether the key this action replaces or removes was saved when it was sent.
    // An empty key checks the saved one and replaces nothing (#2279).
    onMutate: (action) =>
      (action.kind === 'key' && action.key !== '') || action.kind === 'remove'
        ? action.service === 'openrouter'
          ? query.data?.openrouter_key_configured === true
          : labs.data?.keys_configured[action.service] === true
        : false,
    // A stale refusal or a lost answer reads both views again.
    onError: async (error, _action, replacedSavedKey) => {
      // The offer deletes nothing, so a key that may have been replaced is enough.
      if (replacedSavedKey && uncertainWriteOutcome(error)) onKeyReplaced?.()
      if (
        uncertainWriteOutcome(error) ||
        (error instanceof ApiError && error.code === 'reviewer_access_stale')
      )
        await readBoth()
    },
    onSuccess: (result, _action, replacedSavedKey) => {
      if (replacedSavedKey) onKeyReplaced?.()
      if ('view' in result) {
        queryClient.setQueryData(['reviewer-access'], result.view)
        void queryClient.invalidateQueries({ queryKey: labsKey })
      } else {
        queryClient.setQueryData(labsKey, result.labs)
        void queryClient.invalidateQueries({ queryKey: ['reviewer-access'], exact: true })
      }
      void queryClient.invalidateQueries({ queryKey: tasteProfileKey })
      // Any reviewer save ends a pause for credit (#2279).
      void invalidateForegroundQueries(queryClient, { queryKey: ['review-preparation'] })
    },
  })
  return {
    query,
    labs,
    inSync,
    mutation,
    mutationFailure: reviewerMutationFailure(mutation.error, mutation.variables, labs.data),
    accessRetryTrigger,
  }
}
export type ReviewerAccessController = ReturnType<typeof useReviewerAccess>

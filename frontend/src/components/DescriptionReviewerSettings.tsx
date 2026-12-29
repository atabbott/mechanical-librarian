import { ReviewerCost } from './ReviewerCost'
import { ReviewerEstimate } from './ReviewerEstimate'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'

import { ModelPicker } from './ModelPicker'

import { refusalCopy, uncertainWriteOutcome } from '../api/http'
import { invalidateForegroundQueries } from '../queryWork'
import { reviewerStateLabels } from '../labels'
import { labsKey } from '../reviewerAccess'
import type {
  TestedDescriptionModel,
  ReviewHttp,
  ReviewerAccessView,
  SpendingAnswer,
} from '../api/http'
import { useSpendingAsk } from '../spendingAsk'
import { useReviewerSpending } from '../reviewerSpending'

// The description adviser's draft, its three commands and the latest failure,
// placed under the command that met it. Split out of the section under the function-size rule, as
// reviewer access was (#1571, #1617).
const useDescriptionAdviser = (http: ReviewHttp, view: ReviewerAccessView) => {
  const cache = useQueryClient()
  const [model, setModel] = useState(
    view.description_mapping?.engine === 'openrouter' ? view.description_mapping.model : '',
  )
  const [metadata, setMetadata] = useState<TestedDescriptionModel | null>(null)
  // A selection or refresh may have been saved although it answered a failure,
  // and one refused as stale needs the current revision before Try again can
  // succeed: reload reviewer access instead of leaving the earlier state.
  const reloadAfterFailedWrite = () =>
    invalidateForegroundQueries(cache, { queryKey: ['reviewer-access'] })
  // Only the latest action's failure is shown, so an earlier uncertain change
  // cannot mask a later, unrelated failure.
  const [latest, setLatest] = useState<'test' | 'selection' | 'refresh' | null>(null)
  const test = useMutation({
    mutationFn: () =>
      http.testDescriptionModel({ expected_revision: view.revision, api_key: '', model }),
    retry: false,
    onMutate: () => setLatest('test'),
    onSuccess: setMetadata,
  })
  // The saved OpenRouter key is reused, so no key is sent.
  const selection = useMutation({
    mutationFn: (spending?: SpendingAnswer) =>
      http.configureOpenRouter({
        expected_revision: view.revision,
        api_key: '',
        model,
        task: 'description_rewrite',
        ...(spending ? { spending } : {}),
      }),
    retry: false,
    onMutate: () => setLatest('selection'),
    onSuccess: (saved) => {
      setMetadata(null)
      cache.setQueryData(['reviewer-access'], saved)
      void cache.invalidateQueries({ queryKey: labsKey })
    },
    onError: reloadAfterFailedWrite,
  })
  const spendingAsk = useSpendingAsk()
  const noLimit = useReviewerSpending(http).data?.limit === null
  const refresh = useMutation({
    mutationFn: () => http.refreshOpenRouter(undefined, 'description_rewrite'),
    retry: false,
    onMutate: () => setLatest('refresh'),
    onSuccess: (saved) => cache.setQueryData(['reviewer-access'], saved),
    onError: reloadAfterFailedWrite,
  })
  const error = latest === null ? null : { test, selection, refresh }[latest].error
  // The command the failure belongs to, so it renders under that button (#1663).
  const failedAt = latest === 'selection' ? 'openrouter' : latest
  const failure =
    error === null
      ? null
      : (latest === 'selection' || latest === 'refresh') && uncertainWriteOutcome(error)
        ? 'No answer came back. Check whether the description adviser change was saved before trying again.'
        : refusalCopy(
            error,
            'Description adviser setup did not complete. Check the model and key, then try again.',
          )
  const failureUnder = (at: typeof failedAt) =>
    failure !== null && failedAt === at ? <p role="alert">{failure}</p> : null
  const busy = test.isPending || selection.isPending || refresh.isPending
  return {
    model,
    setModel,
    metadata,
    setMetadata,
    failureUnder,
    busy,
    test,
    selection,
    refresh,
    spendingAsk,
    noLimit,
  }
}

// The description adviser's OpenRouter controls, under its task row when
// OpenRouter model is chosen. `locked` holds every write while the panel's two
// views disagree.
export const DescriptionOpenRouterSettings = ({
  http,
  view,
  locked,
}: {
  http: ReviewHttp
  view: ReviewerAccessView
  locked: boolean
}) => {
  const adviser = useDescriptionAdviser(http, view)
  return (
    <DescriptionOpenRouterRow adviser={{ ...adviser, busy: adviser.busy || locked }} view={view} />
  )
}

// The OpenRouter row: model, test, status, disclosure and selection. Split
// out of the section under the function-size rule, as the hook was (#1663).
function DescriptionOpenRouterRow({
  adviser,
  view,
}: {
  adviser: ReturnType<typeof useDescriptionAdviser>
  view: ReviewerAccessView
}) {
  const { model, setModel, metadata, setMetadata } = adviser
  const { failureUnder, busy, test, selection, refresh, spendingAsk, noLimit } = adviser
  const selected = view.description_mapping
  const disclosure =
    metadata?.model === model
      ? metadata
      : view.description_metadata?.model === model
        ? view.description_metadata
        : null
  return (
    <div className="settings-reviewer-openrouter">
      <p>
        Requests go to OpenRouter (https://openrouter.ai/api/v1) and only to the model below, with
        no fallback to another provider. Mechanical Librarian does not check how providers keep or
        train on what they receive.
      </p>
      {selected?.engine === 'openrouter' ? (
        <p role="status">
          Status:{' '}
          {view.description === null ? 'unavailable' : reviewerStateLabels[view.description.state]}
        </p>
      ) : null}
      <div className="settings-reviewer-actions">
        <ModelPicker
          id="description-openrouter-model"
          label="Description model"
          value={model}
          disabled={busy}
          models={view.cost_evidence.models
            .filter((row) => row.task === 'description')
            .map((row) => ({ model: row.model, note: 'Measured for description advice.' }))}
          onChange={(next) => {
            setModel(next)
            setMetadata(null)
            test.reset()
          }}
        />
        <button
          disabled={!model}
          aria-disabled={busy || undefined}
          onClick={() => {
            if (!busy) test.mutate()
          }}
        >
          {test.isPending ? 'Testing description model…' : 'Test description model and prices'}
        </button>
        {failureUnder('test')}
        {disclosure ? (
          <dl className="settings-reviewer-facts" aria-live="polite">
            <div>
              <dt>Model</dt>
              <dd>{disclosure.model}</dd>
            </div>
            <div>
              <dt>Capabilities</dt>
              <dd>Text input, text output and structured output supported.</dd>
            </div>
            <div>
              <dt>Prices in USD</dt>
              <dd>
                {disclosure.prompt_price} per input token, {disclosure.completion_price} per output
                token, {disclosure.request_price ?? 'Unavailable'} per request.
              </dd>
            </div>
          </dl>
        ) : (
          <p>Test this model to see its prices before you use it.</p>
        )}
        {noLimit ? (
          <dl className="settings-reviewer-facts" aria-live="polite">
            <ReviewerCost view={view} model={model} task="description" />
          </dl>
        ) : null}
        <ReviewerEstimate
          task="description_rewrite"
          engine="openrouter"
          model={model}
          tested={metadata?.model === model ? metadata.estimate : null}
        />
        {spendingAsk.dialog}
        <button
          disabled={metadata?.model !== model}
          aria-disabled={busy || undefined}
          onClick={() => {
            if (!busy)
              spendingAsk.ask(
                'description_rewrite',
                'openrouter',
                model,
                model,
                (spending) => selection.mutate(spending),
                metadata?.model === model ? metadata.estimate : null,
              )
          }}
        >
          Use this OpenRouter model for descriptions
        </button>
        {failureUnder('openrouter')}
        {selection.isSuccess ? <p role="status">Description adviser choice saved.</p> : null}
        {selected?.engine === 'openrouter' ? (
          <button
            aria-disabled={busy || undefined}
            onClick={() => {
              if (!busy) refresh.mutate()
            }}
          >
            Refresh description model status and prices
          </button>
        ) : null}
        {failureUnder('refresh')}
      </div>
    </div>
  )
}

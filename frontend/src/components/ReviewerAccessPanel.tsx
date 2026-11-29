import { ReviewerCost } from './ReviewerCost'
import { DescriptionReviewerSettings } from './DescriptionReviewerSettings'
import { TasteReviewerSettings } from './TasteReviewerSettings'
import { StaleBuildRead } from './StaleBuildRead'
import { ModelPicker } from './ModelPicker'
import { coverReviewerLabel, reviewerStateLabels } from '../labels'
import { BuildMismatchError } from '../api/http'
import type { ReviewHttp, ReviewerAccessView } from '../api/http'
import { retryInPlace } from '../focusAfterRetry'
import { failureCopy, useReviewerAccess } from '../reviewerAccess'
import type { ReviewerAccessController } from '../reviewerAccess'
import { useRef } from 'react'

function OpenRouterReviewer({
  access,
  view,
}: {
  access: ReviewerAccessController
  view: ReviewerAccessView
}) {
  const {
    mutation,
    mutationFailure,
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
  } = access
  const effectiveModel = model || (view.mapping?.model ?? '')
  // The disclosure follows the field the owner is editing, then the saved
  // selection, so it never describes a model the page is no longer offering.
  const disclosedCoverModel = effectiveModel || (view.openrouter.model ?? '')
  return (
    <div className="settings-field-row">
      <div>
        <h4>OpenRouter</h4>
        <p>A vision model reviews each work’s covers.</p>
        <p>{view.data_use_caveat}</p>
      </div>
      <div className="settings-field-control">
        <ModelPicker
          id="reviewer-openrouter-model"
          label="Cover model"
          value={effectiveModel}
          onChange={setModel}
          models={[
            ...view.recommendations.map((recommendation) => ({
              model: recommendation,
              note: 'Recommended. Paid.',
            })),
            ...view.candidates.map((candidate) => ({
              model: candidate.model,
              note: `${candidate.tier === 'free' ? 'Free' : candidate.tier}. OpenRouter lists it as able to read images. Not yet tested by Mechanical Librarian.${candidate.requests_per_minute === null ? '' : ` ${view.free_tier_caveat}`}`,
            })),
          ]}
        />
        <label htmlFor="reviewer-openrouter-key">OpenRouter API key</label>
        <input
          id="reviewer-openrouter-key"
          type="password"
          autoComplete="new-password"
          value={key}
          maxLength={2048}
          onChange={(event) => setKey(event.currentTarget.value)}
        />
        <small>Sent once when you validate and never shown again.</small>
        <button
          ref={openrouterReplaceTrigger}
          type="button"
          disabled={!effectiveModel || !key}
          aria-disabled={mutation.isPending || undefined}
          onClick={() => {
            if (mutation.isPending) return
            if (view.openrouter_key_configured && confirmReplace !== 'openrouter') {
              setConfirmReplace('openrouter')
              return
            }
            mutation.mutate({
              kind: 'openrouter',
              revision: view.revision,
              key,
              model: effectiveModel,
            })
          }}
        >
          {view.openrouter_key_configured
            ? confirmReplace === 'openrouter'
              ? 'Confirm replace OpenRouter key'
              : 'Replace OpenRouter key'
            : 'Validate and use OpenRouter'}
        </button>
        {confirmReplace === 'openrouter' ? (
          <button type="button" onClick={() => cancelReplace()}>
            Keep existing OpenRouter key
          </button>
        ) : null}
        {view.openrouter_key_configured ? (
          <>
            <button
              type="button"
              aria-disabled={mutation.isPending || undefined}
              onClick={() => {
                if (!mutation.isPending) mutation.mutate({ kind: 'openrouter-refresh' })
              }}
            >
              Refresh current status
            </button>
            {confirmClear === 'openrouter' ? (
              <div
                className="settings-reviewer-actions"
                role="group"
                aria-label="Confirm clear OpenRouter key"
              >
                <button
                  type="button"
                  autoFocus
                  aria-disabled={mutation.isPending || undefined}
                  onClick={() => {
                    if (!mutation.isPending)
                      mutation.mutate({ kind: 'openrouter-clear', revision: view.revision })
                  }}
                >
                  Confirm clear OpenRouter key
                </button>
                <button type="button" onClick={() => cancelClear()}>
                  Keep OpenRouter key
                </button>
              </div>
            ) : (
              <button
                ref={openrouterClearTrigger}
                type="button"
                onClick={() => setConfirmClear('openrouter')}
              >
                Clear OpenRouter key
              </button>
            )}
          </>
        ) : null}
        <p
          aria-live="polite"
          role={
            ['usable', 'configured', 'unconfigured'].includes(view.openrouter.state)
              ? 'status'
              : 'alert'
          }
        >
          Status:{' '}
          {mutation.isPending && mutation.variables.kind === 'openrouter'
            ? reviewerStateLabels.validating
            : reviewerStateLabels[view.openrouter.state]}
        </p>
        {view.openrouter.reason && failureCopy[view.openrouter.reason] ? (
          <p role="alert">{failureCopy[view.openrouter.reason]}</p>
        ) : null}
        {mutation.isError && mutation.variables.kind.startsWith('openrouter') ? (
          <p role="alert">{mutationFailure}</p>
        ) : null}
        <dl className="settings-reviewer-facts">
          <div>
            <dt>Model</dt>
            <dd>
              {disclosedCoverModel === '' ? 'None yet. Choose a model above.' : disclosedCoverModel}
            </dd>
          </div>
          <div>
            <dt>Capabilities</dt>
            <dd>Image input, text output and structured output. Validating checks all three.</dd>
          </div>
          <div>
            <dt>Prices in USD</dt>
            <dd>
              {view.cover_metadata?.model === effectiveModel
                ? `${view.cover_metadata.prompt_price ?? 'Unavailable'} per input token, ${view.cover_metadata.completion_price ?? 'Unavailable'} per output token, ${view.cover_metadata.image_price ?? 'Unavailable'} per image, ${view.cover_metadata.request_price ?? 'Unavailable'} per request.`
                : 'Validate this model to see its prices.'}
            </dd>
          </div>
          <ReviewerCost view={view} model={effectiveModel} task="cover" />
          <div>
            <dt>Cover request</dt>
            <dd>One request per work, with every cover it compares.</dd>
          </div>
        </dl>
      </div>
    </div>
  )
}

export const ReviewerAccessPanel = ({ http }: { http: ReviewHttp }) => {
  const access = useReviewerAccess(http)
  const { query, mutation, mutationFailure, accessRetryTrigger } = access
  // Until access is read, its loading line, failure and Reload share one
  // region, which holds focus while a Try again reads. Its key keeps React
  // from reusing it as the panel's own div once access is read.
  const accessStatus = useRef<HTMLDivElement>(null)
  if (!query.isSuccess)
    return (
      <div key="access-status" ref={accessStatus} tabIndex={-1}>
        {query.isPending ? (
          <p aria-busy="true">Loading reviewer settings…</p>
        ) : query.error instanceof BuildMismatchError ? (
          <StaleBuildRead lead="Reviewer settings were not loaded." ref={accessRetryTrigger} />
        ) : (
          <div role="alert" className="settings-reviewer-unavailable">
            <p>Reviewer settings could not be loaded.</p>
            <button
              ref={accessRetryTrigger}
              type="button"
              onClick={() =>
                retryInPlace(
                  () => accessStatus.current,
                  () => query.refetch(),
                  (result) =>
                    result.isSuccess
                      ? document.getElementById('reviewer-access-heading')
                      : accessRetryTrigger.current,
                )
              }
            >
              Try again
            </button>
          </div>
        )}
      </div>
    )
  const view = query.data
  const coverEngine =
    view.mapping === null
      ? 'No reviewer'
      : `${coverReviewerLabel(view.mapping.model)} on OpenRouter`
  return (
    <div className="settings-reviewer">
      <section aria-labelledby="reviewer-access-heading">
        <div className="settings-field-row">
          <div>
            {/* Where a retried load hands focus. */}
            <h3 id="reviewer-access-heading" tabIndex={-1}>
              Cover reviewer
            </h3>
            <p>Reviews are advice. The reviewer cannot change your library.</p>
          </div>
          <div className="settings-field-control">
            <p>
              Selected: <strong>{coverEngine}</strong>
            </p>
            <button
              type="button"
              aria-disabled={mutation.isPending || view.mapping === null || undefined}
              onClick={() => {
                if (!mutation.isPending && view.mapping !== null)
                  mutation.mutate({ kind: 'without', revision: view.revision })
              }}
            >
              Continue without a reviewer
            </button>
            {mutation.isError && mutation.variables.kind === 'without' ? (
              <p role="alert">{mutationFailure}</p>
            ) : null}
          </div>
        </div>

        <OpenRouterReviewer access={access} view={view} />
      </section>
      <DescriptionReviewerSettings http={http} view={view} />
      <TasteReviewerSettings http={http} view={view} />
      <TasteReviewerSettings http={http} view={view} task="cover_taste_judge" />
    </div>
  )
}

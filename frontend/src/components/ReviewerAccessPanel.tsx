import { ReviewerCost } from './ReviewerCost'
import { ReviewerEstimate, TasteEstimate } from './ReviewerEstimate'
import { DescriptionOpenRouterSettings } from './DescriptionReviewerSettings'
import { TasteOpenRouterSettings } from './TasteReviewerSettings'
import { StaleBuildRead } from './StaleBuildRead'
import { ModelPicker } from './ModelPicker'
import { modelFamilyLabels, reviewerStateLabels, reviewerTaskNames } from '../labels'
import { ApiError, BuildMismatchError } from '../api/http'
import type { SpendingAnswer } from '../api/http'
import { useSpendingAsk } from '../spendingAsk'
import type {
  LabEngine,
  ReviewHttp,
  ReviewerAccessView,
  ReviewerLabAccessView,
  ReviewerTask,
} from '../api/http'
import { retryInPlace } from '../focusAfterRetry'
import {
  failureCopy,
  labsKey,
  reviewerMutationFailure,
  reviewerServiceNames,
  reviewerTasks,
  useReviewerAccess,
} from '../reviewerAccess'
import type { ReviewerAccessController, ReviewerService, TaskChoice } from '../reviewerAccess'
import { checkAgainLabel, settingsPauseCopy } from '../reviewerPauses'
import type { ReviewerPause } from '../reviewerPauses'
import { dailyLimitParagraph, settingsLimitLine, useHoldingLimits } from '../reviewerLimits'
import type { ReviewerLimit } from '../reviewerLimits'
import { usePreparation } from '../router'
import { MonthlyLimit } from './MonthlyLimit'
import { noPriceModel, pricesCheckedLine, useReviewerSpending } from '../reviewerSpending'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'

const services: readonly ReviewerService[] = ['anthropic', 'openai', 'openrouter']
const labs: readonly LabEngine[] = ['anthropic', 'openai']
const familyLists = {
  anthropic: 'Claude Haiku, Sonnet and Opus',
  openai: 'GPT Luna, Terra and Sol',
} satisfies Record<LabEngine, string>

// Each task's OpenRouter selection, as the OpenRouter view names it.
const openRouterMapping = (view: ReviewerAccessView, task: ReviewerTask) =>
  ({
    cover_observation: view.mapping,
    description_rewrite: view.description_mapping,
    cover_taste_build: view.taste_mapping,
    cover_taste_judge: view.judge_mapping,
  })[task]

const savedChoice = (
  view: ReviewerAccessView,
  labView: ReviewerLabAccessView,
  task: ReviewerTask,
): TaskChoice =>
  labView.mappings[task]?.family ?? (openRouterMapping(view, task) ? 'openrouter' : 'off')

const keySaved = (
  view: ReviewerAccessView,
  labView: ReviewerLabAccessView,
  service: ReviewerService,
) => (service === 'openrouter' ? view.openrouter_key_configured : labView.keys_configured[service])

// The tasks a service's key serves, which removing the key turns off (ADR-0109 s5).
const tasksOn = (
  view: ReviewerAccessView,
  labView: ReviewerLabAccessView,
  service: ReviewerService,
) =>
  reviewerTasks.filter((task) =>
    service === 'openrouter'
      ? openRouterMapping(view, task) !== null
      : labView.mappings[task]?.engine === service,
  )

const joinedNames = (names: readonly string[]) =>
  names.length < 2
    ? names.join('')
    : `${names.slice(0, -1).join(', ')} and ${names.slice(-1).join('')}`

const dollars = (price: string) => `$${Number(price).toFixed(2)}`

// Check again, which goes when the pause does. An answer elsewhere can end the
// pause while the owner is on it: `onLost` then says so, before the button
// leaves the page and takes focus with it (#2279).
function CheckAgain({
  locked,
  nameId,
  onCheck,
  onLost,
  children,
}: {
  locked: boolean
  nameId: string
  onCheck: () => void
  onLost: () => void
  children: ReactNode
}) {
  const button = useRef<HTMLButtonElement>(null)
  const lost = useRef(onLost)
  useLayoutEffect(() => {
    lost.current = onLost
  })
  useLayoutEffect(() => {
    const shown = button.current
    return () => {
      if (shown && document.activeElement === shown) lost.current()
    }
  }, [])
  return (
    <button
      ref={button}
      type="button"
      aria-disabled={locked || undefined}
      aria-describedby={nameId}
      onClick={onCheck}
    >
      {children}
    </button>
  )
}

function ServiceRow({
  access,
  service,
  view,
  labView,
  pause,
}: {
  access: ReviewerAccessController
  service: ReviewerService
  view: ReviewerAccessView
  labView: ReviewerLabAccessView
  /** Set while the service is paused for credit (#2279). */
  pause: ReviewerPause | undefined
}) {
  const { mutation, mutationFailure, inSync } = access
  const name = reviewerServiceNames[service]
  const saved = keySaved(view, labView, service)
  const [key, setKey] = useState('')
  const [replacing, setReplacing] = useState(false)
  const [confirmRemove, setConfirmRemove] = useState(false)
  const replaceTrigger = useRef<HTMLButtonElement>(null)
  const removeTrigger = useRef<HTMLButtonElement>(null)
  const keyField = useRef<HTMLInputElement>(null)
  // Where focus goes once the row has rendered its next state: the key field
  // after Replace key or a removal, Replace key after a save, a kept key or a
  // pause that ended by itself.
  const focusNext = useRef<'key' | 'replace' | null>(null)
  useEffect(() => {
    const target =
      focusNext.current === 'key'
        ? keyField.current
        : focusNext.current === 'replace'
          ? replaceTrigger.current
          : null
    if (!target) return
    focusNext.current = null
    target.focus()
  })
  const locked = mutation.isPending || !inSync
  const ours =
    mutation.variables !== undefined &&
    (mutation.variables.kind === 'key' || mutation.variables.kind === 'remove') &&
    mutation.variables.service === service
  const checking = ours && mutation.isPending && mutation.variables.kind === 'key'
  const removed = tasksOn(view, labView, service).map((task) => reviewerTaskNames[task])
  // A saved key's check refused for the reason the pause line shows says
  // nothing more: the line already says it, and how to check again. A
  // different reason has a different remedy, and the line is not about a
  // replacement key, so each is said (#2279).
  const pauseShown = saved && pause !== undefined
  const refusalCode = mutation.error instanceof ApiError ? mutation.error.code : null
  const savedKeyChecked = ours && mutation.variables.kind === 'key' && mutation.variables.key === ''
  const pauseSaysIt = pauseShown && savedKeyChecked && refusalCode === pause.reason
  const id = `reviewer-${service}-key`
  const nameId = `reviewer-${service}-name`
  // An empty key checks the saved one again (Check again); a check that
  // answers ends the pause, and its control with it.
  const save = (checked: string) => {
    if (locked) return
    mutation.mutate(
      { kind: 'key', service, key: checked },
      {
        onSuccess: () => {
          focusNext.current = 'replace'
          setKey('')
          setReplacing(false)
        },
      },
    )
  }
  return (
    <div className="settings-field-row settings-reviewer-service">
      <div>
        <h4 id={nameId}>{name}</h4>
        <p>{saved ? 'Key saved' : 'No key'}</p>
        {pauseShown ? <p>{settingsPauseCopy(pause, new Date())}</p> : null}
        {service === 'openrouter' ? null : <p>{familyLists[service]}</p>}
      </div>
      <div className="settings-field-control">
        {!saved || replacing ? (
          <>
            <label htmlFor={id}>{name} API key</label>
            <input
              ref={keyField}
              id={id}
              type="password"
              autoComplete="new-password"
              value={key}
              maxLength={2048}
              onChange={(event) => setKey(event.currentTarget.value)}
            />
            <button
              type="button"
              disabled={key === ''}
              aria-disabled={locked || undefined}
              aria-describedby={nameId}
              onClick={() => {
                if (key !== '') save(key)
              }}
            >
              {checking ? 'Checking key…' : 'Check and save'}
            </button>
            {replacing ? (
              <button
                type="button"
                onClick={() => {
                  focusNext.current = 'replace'
                  setReplacing(false)
                  setKey('')
                }}
              >
                Keep current key
              </button>
            ) : null}
          </>
        ) : confirmRemove ? (
          <div
            className="settings-reviewer-actions"
            role="group"
            aria-label={`Confirm remove ${name} key`}
          >
            {removed.length ? <p>Removing it turns off {joinedNames(removed)}.</p> : null}
            <button
              type="button"
              autoFocus
              aria-disabled={locked || undefined}
              onClick={() => {
                if (!locked)
                  mutation.mutate(
                    { kind: 'remove', service },
                    {
                      onSuccess: () => {
                        focusNext.current = 'key'
                        setConfirmRemove(false)
                      },
                    },
                  )
              }}
            >
              Confirm remove {name} key
            </button>
            <button
              type="button"
              onClick={() => {
                setConfirmRemove(false)
                window.setTimeout(() => removeTrigger.current?.focus(), 0)
              }}
            >
              Keep {name} key
            </button>
          </div>
        ) : (
          <div className="settings-reviewer-actions">
            <button
              ref={replaceTrigger}
              type="button"
              aria-disabled={locked || undefined}
              aria-describedby={nameId}
              onClick={() => {
                if (locked) return
                focusNext.current = 'key'
                setReplacing(true)
              }}
            >
              Replace key
            </button>
            <button
              ref={removeTrigger}
              type="button"
              aria-disabled={locked || undefined}
              aria-describedby={nameId}
              onClick={() => {
                if (!locked) setConfirmRemove(true)
              }}
            >
              Remove
            </button>
            {/* Last: Confirm remove takes Remove's place, and with it focus. */}
            {pause ? (
              <CheckAgain
                locked={locked}
                nameId={nameId}
                onCheck={() => save('')}
                onLost={() => {
                  focusNext.current = 'replace'
                }}
              >
                {checking ? 'Checking key…' : checkAgainLabel}
              </CheckAgain>
            ) : null}
          </div>
        )}
        {ours && mutation.isError && !pauseSaysIt ? <p role="alert">{mutationFailure}</p> : null}
      </div>
    </div>
  )
}

// Cover review's OpenRouter controls: the model, its status and prices. The
// saved OpenRouter key is reused, so there is no key field here.
function CoverOpenRouter({
  http,
  view,
  locked,
}: {
  http: ReviewHttp
  view: ReviewerAccessView
  locked: boolean
}) {
  const cache = useQueryClient()
  const [model, setModel] = useState('')
  const use = useMutation({
    mutationFn: ({ chosen, spending }: { chosen: string; spending?: SpendingAnswer | undefined }) =>
      http.configureOpenRouter({
        expected_revision: view.revision,
        api_key: '',
        model: chosen,
        ...(spending ? { spending } : {}),
      }),
    retry: false,
    onSuccess: (saved) => {
      setModel('')
      cache.setQueryData(['reviewer-access'], saved)
      void cache.invalidateQueries({ queryKey: labsKey })
    },
    // The change may have been saved, or refused as stale: read both again.
    onError: () => cache.invalidateQueries({ queryKey: ['reviewer-access'] }),
  })
  const spendingAsk = useSpendingAsk()
  const noLimit = useReviewerSpending(http).data?.limit === null
  const effectiveModel = model || (view.mapping?.model ?? '')
  // The disclosure follows the field the owner is editing, then the saved
  // selection, so it never describes a model the page is no longer offering.
  const disclosedCoverModel = effectiveModel || (view.openrouter.model ?? '')
  const busy = locked || use.isPending
  return (
    <div className="settings-reviewer-openrouter">
      <p>{view.data_use_caveat}</p>
      {spendingAsk.dialog}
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
      <button
        type="button"
        disabled={!effectiveModel}
        aria-disabled={busy || undefined}
        onClick={() => {
          if (!busy)
            spendingAsk.ask(
              'cover_observation',
              'openrouter',
              effectiveModel,
              effectiveModel,
              (spending) => use.mutate({ chosen: effectiveModel, spending }),
            )
        }}
      >
        Use for cover reviews
      </button>
      <p
        aria-live="polite"
        role={
          ['usable', 'configured', 'unconfigured'].includes(view.openrouter.state)
            ? 'status'
            : 'alert'
        }
      >
        Status:{' '}
        {use.isPending
          ? reviewerStateLabels.validating
          : reviewerStateLabels[view.openrouter.state]}
      </p>
      {view.openrouter.reason && failureCopy[view.openrouter.reason] ? (
        <p role="alert">{failureCopy[view.openrouter.reason]}</p>
      ) : null}
      {use.isError ? (
        <p role="alert">
          {/* Probed before anything is saved, as a key check is. */}
          {reviewerMutationFailure(
            use.error,
            { kind: 'key', service: 'openrouter', key: '' },
            undefined,
          )}
        </p>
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
          <dd>Image input, text output and structured output. Testing checks all three.</dd>
        </div>
        <div>
          <dt>Prices in USD</dt>
          <dd>
            {view.cover_metadata?.model === effectiveModel
              ? `${view.cover_metadata.prompt_price ?? 'Unavailable'} per input token, ${view.cover_metadata.completion_price ?? 'Unavailable'} per output token, ${view.cover_metadata.image_price ?? 'Unavailable'} per image, ${view.cover_metadata.request_price ?? 'Unavailable'} per request.`
              : 'Test this model to see its prices.'}
          </dd>
        </div>
        {noLimit ? <ReviewerCost view={view} model={effectiveModel} task="cover" /> : null}
      </dl>
      <ReviewerEstimate task="cover_observation" engine="openrouter" model={effectiveModel} />
    </div>
  )
}

function TaskRow({
  access,
  http,
  task,
  view,
  labView,
  limit,
  noPrice,
}: {
  access: ReviewerAccessController
  http: ReviewHttp
  task: ReviewerTask
  view: ReviewerAccessView
  labView: ReviewerLabAccessView
  /** The task's daily limit, while it holds (#2773). */
  limit: ReviewerLimit | undefined
  /** Its OpenRouter model lists no price while a monthly limit is set or being set (ADR-0120). */
  noPrice: boolean
}) {
  const { mutation, mutationFailure, inSync } = access
  const saved = savedChoice(view, labView, task)
  const savedFamily = labView.families.find((row) => row.family === saved)
  const spendingAsk = useSpendingAsk()
  // Choosing OpenRouter model opens the task's own OpenRouter controls
  // without a write; every other choice writes at once.
  const [picked, setPicked] = useState<TaskChoice | null>(null)
  const choice = picked ?? saved
  const locked = mutation.isPending || !inSync
  const ours =
    mutation.variables !== undefined &&
    (mutation.variables.kind === 'family' || mutation.variables.kind === 'off') &&
    mutation.variables.task === task
  const name = reviewerTaskNames[task]
  const id = `reviewer-${task}-model`
  const entry = labView.families.find((row) => row.family === choice)
  const recommended = labView.recommendations[task]
  const openRouterSaved = view.openrouter_key_configured
  return (
    <div className="settings-field-row settings-reviewer-task">
      <div>
        <h4>{name}</h4>
        {spendingAsk.dialog}
        <TaskWords task={task} view={view} limit={limit} />
        {task === 'cover_taste_build' && saved !== 'off' ? <TasteEstimate /> : null}
        {savedFamily && (task === 'cover_observation' || task === 'description_rewrite') ? (
          <ReviewerEstimate task={task} engine={savedFamily.engine} model={savedFamily.model} />
        ) : null}
      </div>
      <div className="settings-field-control">
        <label htmlFor={id}>Model</label>
        <select
          id={id}
          aria-label={`Model for ${name}`}
          value={choice}
          aria-disabled={locked || undefined}
          onChange={(event) => {
            const next = event.currentTarget.value as TaskChoice
            if (locked || next === choice) return
            // Back to the saved choice from an unsaved OpenRouter pick.
            if (next === saved) {
              setPicked(null)
              return
            }
            if (next === 'openrouter') {
              setPicked('openrouter')
              return
            }
            setPicked(next)
            const family = labView.families.find((row) => row.family === next)
            if (!family) {
              mutation.mutate({ kind: 'off', task }, { onSettled: () => setPicked(null) })
              return
            }
            spendingAsk.ask(
              task,
              family.engine,
              family.model,
              modelFamilyLabels[family.family],
              (spending) =>
                mutation.mutate(
                  { kind: 'family', task, engine: family.engine, family: family.family, spending },
                  { onSettled: () => setPicked(null) },
                ),
            )
          }}
        >
          <option value="off">Off</option>
          {labs.map((engine) => (
            <optgroup
              key={engine}
              label={
                labView.keys_configured[engine]
                  ? reviewerServiceNames[engine]
                  : `${reviewerServiceNames[engine]} (add a key first)`
              }
            >
              {labView.families
                .filter((row) => row.engine === engine)
                .map((row) => (
                  <option
                    key={row.family}
                    value={row.family}
                    disabled={!labView.keys_configured[engine]}
                  >
                    {modelFamilyLabels[row.family]}
                    {recommended === row.family ? ' · Recommended' : ''}
                  </option>
                ))}
            </optgroup>
          ))}
          <optgroup label={openRouterSaved ? 'OpenRouter' : 'OpenRouter (add a key first)'}>
            <option value="openrouter" disabled={!openRouterSaved}>
              OpenRouter model
            </option>
          </optgroup>
        </select>
        {entry ? (
          <>
            <p>
              {entry.model} · {dollars(entry.prices.input)} in, {dollars(entry.prices.output)} out
              per million tokens
            </p>
            {recommended === entry.family ? null : <p>Not measured yet.</p>}
          </>
        ) : null}
        {ours && mutation.isPending && mutation.variables.kind === 'family' ? (
          <p role="status">Checking key…</p>
        ) : null}
        {ours && mutation.isError ? <p role="alert">{mutationFailure}</p> : null}
        {noPrice && saved === 'openrouter' ? <p>{noPriceModel}</p> : null}
        {choice === 'openrouter' ? (
          task === 'cover_observation' ? (
            <CoverOpenRouter http={http} view={view} locked={locked} />
          ) : task === 'description_rewrite' ? (
            <DescriptionOpenRouterSettings http={http} view={view} locked={locked} />
          ) : (
            <TasteOpenRouterSettings http={http} view={view} task={task} locked={locked} />
          )
        ) : null}
      </div>
    </div>
  )
}

// Each task's line, then what is sent and its limits (U7).
function TaskWords({
  task,
  view,
  limit,
}: {
  task: ReviewerTask
  view: ReviewerAccessView
  limit: ReviewerLimit | undefined
}) {
  // A limit that holds says when it was reached and when questions resume (#2773).
  const reached = limit === undefined ? null : <p>{dailyLimitParagraph(limit, new Date())}</p>
  if (task === 'cover_observation')
    return (
      <>
        <p>Looks at each work’s covers and tells you what it sees.</p>
        <p>One request per work, with every cover it compares.</p>
        <p>A new model or service compares your covers again.</p>
        <p>{settingsLimitLine(task, view.cover_daily_requests)}</p>
        {reached}
      </>
    )
  if (task === 'description_rewrite')
    return (
      <>
        <p>Suggests cleaner descriptions from your sources.</p>
        <p>
          Only the descriptions from your sources and your cleanup choices are sent. Titles, IDs,
          file paths, keys and your choices on works are not.
        </p>
        <p>
          <a href="/policy?section=curation#description-advice">Set description advice in Policy</a>
        </p>
        <p>
          Advice is written to your library only with your write permission.{' '}
          <a href="/activity#activity-consent">Review write permissions in Activity</a>.
        </p>
        <p>{settingsLimitLine(task, view.description_daily_requests)}</p>
        {reached}
      </>
    )
  if (task === 'cover_taste_build')
    return (
      <>
        <p>Writes your taste profile from the covers you chose.</p>
        <p>
          The model receives those covers with their sizes and the work’s format, never its title or
          files.
        </p>
        <p>
          Mechanical Librarian asks for at most {view.taste_daily_requests.toLocaleString('en-GB')}{' '}
          taste profiles a day.
        </p>
      </>
    )
  return (
    <>
      <p>Compares covers with your taste profile.</p>
      <p>
        The model receives those covers with their sizes, the work’s format and your taste profile’s
        rules. It never receives the work’s title or files.
      </p>
      <p>
        Mechanical Librarian asks for at most {view.judge_daily_requests.toLocaleString('en-GB')}{' '}
        suggestions a day.
      </p>
    </>
  )
}

export const ReviewerAccessPanel = ({
  http,
  onKeyReplaced,
}: {
  http: ReviewHttp
  /** Called once a saved key is replaced or removed (#2770). */
  onKeyReplaced?: () => void
}) => {
  const access = useReviewerAccess(http, onKeyReplaced)
  const preparation = usePreparation().data
  const pauses = preparation?.reviewer_pauses ?? []
  const limits = useHoldingLimits(preparation?.reviewer_limits ?? [])
  const { query, labs: labsQuery, accessRetryTrigger } = access
  const spending = useReviewerSpending(http)
  // A valid amount being typed counts as a limit for the no-price line.
  const [drafting, setDrafting] = useState(false)
  // Until both views are read, their loading line, failure and Reload share
  // one region, which holds focus while a Try again reads. Its key keeps
  // React from reusing it as the panel's own div once access is read.
  const accessStatus = useRef<HTMLDivElement>(null)
  if (!query.isSuccess || !labsQuery.isSuccess) {
    const error = query.error ?? labsQuery.error
    return (
      <div key="access-status" ref={accessStatus} tabIndex={-1}>
        {(query.isPending || labsQuery.isPending) && error === null ? (
          <p aria-busy="true">Loading reviewer settings…</p>
        ) : error instanceof BuildMismatchError ? (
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
                  () => Promise.all([query.refetch(), labsQuery.refetch()]),
                  ([view, labView]) =>
                    view.isSuccess && labView.isSuccess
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
  }
  const view = query.data
  const labView = labsQuery.data
  return (
    <div className="settings-reviewer">
      <section aria-labelledby="reviewer-access-heading">
        {/* Where a retried load hands focus. */}
        <h3 id="reviewer-access-heading" className="settings-reviewer-heading" tabIndex={-1}>
          Services
        </h3>
        {services.map((service) => (
          <ServiceRow
            key={service}
            access={access}
            service={service}
            view={view}
            labView={labView}
            pause={pauses.find((pause) => pause.service === service)}
          />
        ))}
      </section>
      <section aria-labelledby="reviewer-tasks-heading">
        <h3 id="reviewer-tasks-heading" className="settings-reviewer-heading">
          Tasks
        </h3>
        {reviewerTasks.map((task) => (
          <TaskRow
            key={task}
            access={access}
            http={http}
            task={task}
            view={view}
            labView={labView}
            limit={limits.find((limit) => limit.task === task)}
            noPrice={
              spending.data !== undefined &&
              (spending.data.limit !== null || drafting) &&
              spending.data.unpriced_tasks.includes(task)
            }
          />
        ))}
        {labView.families[0] ? (
          <p className="settings-reviewer-note">
            {pricesCheckedLine(labView.families[0].prices_checked)}
          </p>
        ) : null}
      </section>
      {spending.data ? (
        <MonthlyLimit http={http} view={spending.data} onDraft={setDrafting} />
      ) : null}
    </div>
  )
}

import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'

import { ModelPicker } from './ModelPicker'

import { refusalCopy, uncertainWriteOutcome } from '../api/http'
import type { CoverModelMetadata, ReviewHttp, ReviewerAccessView, TasteTask } from '../api/http'
import { invalidateForegroundQueries } from '../queryWork'
import { labsKey, tasteProfileKey } from '../reviewerAccess'

// Settings → Reviewer › Taste profile and Suggestions (#1372): the OpenRouter
// model that writes the owner's taste profile, and the one that compares each
// work's covers with it. The reviewer access panel renders these under each
// task's row; the two differ only in their words and the view members they read.

const copy = {
  cover_taste_build: {
    id: 'taste',
    model: 'Taste profile model',
    recommended: 'Recommended. Measured for taste profiles.',
    test: 'Test taste profile model and prices',
    testing: 'Testing taste profile model…',
    use: 'Use for taste profile',
    saved: 'Taste profile model saved.',
    setup: 'Taste profile setup did not complete. Check the model and key, then try again.',
    lostSaved:
      'No answer came back. Check whether the taste profile model was saved before trying again.',
  },
  cover_taste_judge: {
    id: 'suggestion',
    model: 'Suggestion model',
    recommended: 'Recommended. Measured for suggestions.',
    test: 'Test suggestion model and prices',
    testing: 'Testing suggestion model…',
    use: 'Use for suggestions',
    saved: 'Suggestion model saved.',
    setup: 'Suggestion setup did not complete. Check the model and key, then try again.',
    lostSaved:
      'No answer came back. Check whether the suggestion model was saved before trying again.',
  },
} satisfies Record<TasteTask, Record<string, unknown>>

// What each task reads from the view.
const members = (view: ReviewerAccessView, task: TasteTask) =>
  task === 'cover_taste_build'
    ? {
        mapping: view.taste_mapping,
        metadata: view.taste_metadata,
        recommendations: view.taste_recommendations,
      }
    : {
        mapping: view.judge_mapping,
        metadata: view.judge_metadata,
        recommendations: view.judge_recommendations,
      }

const prices = (metadata: CoverModelMetadata) =>
  `${metadata.prompt_price ?? 'Unavailable'} per input token, ${metadata.completion_price ?? 'Unavailable'} per output token, ${metadata.image_price ?? 'Unavailable'} per image, ${metadata.request_price ?? 'Unavailable'} per request.`

const useTasteModel = (http: ReviewHttp, view: ReviewerAccessView, task: TasteTask) => {
  const cache = useQueryClient()
  const words = copy[task]
  const mapping = members(view, task).mapping
  const [model, setModel] = useState(mapping?.model ?? '')
  const [metadata, setMetadata] = useState<CoverModelMetadata | null>(null)
  const [latest, setLatest] = useState<'test' | 'selection' | null>(null)
  // A write that got no answer may have landed, and one refused as stale
  // needs the current revision before Try again can succeed: read both again.
  const rereadAfterFailedWrite = () =>
    Promise.all([
      invalidateForegroundQueries(cache, { queryKey: ['reviewer-access'] }),
      invalidateForegroundQueries(cache, { queryKey: tasteProfileKey }),
    ])
  const test = useMutation({
    mutationFn: () =>
      http.testTasteModel(
        { expected_revision: view.revision, api_key: '', model },
        undefined,
        task,
      ),
    retry: false,
    onMutate: () => setLatest('test'),
    onSuccess: setMetadata,
  })
  const selection = useMutation({
    mutationFn: () =>
      // The saved OpenRouter key is reused, so no key is sent.
      http.configureOpenRouter({
        expected_revision: view.revision,
        api_key: '',
        model,
        task,
      }),
    retry: false,
    onMutate: () => setLatest('selection'),
    onSuccess: (saved) => {
      setMetadata(null)
      cache.setQueryData(['reviewer-access'], saved)
      void cache.invalidateQueries({ queryKey: labsKey })
      void cache.invalidateQueries({ queryKey: tasteProfileKey })
    },
    onError: rereadAfterFailedWrite,
  })
  const error = latest === null ? null : { test, selection }[latest].error
  const failure =
    error === null
      ? null
      : latest === 'selection' && uncertainWriteOutcome(error)
        ? words.lostSaved
        : refusalCopy(error, words.setup)
  const failureUnder = (at: NonNullable<typeof latest>) =>
    failure !== null && latest === at ? <p role="alert">{failure}</p> : null
  const busy = test.isPending || selection.isPending
  return {
    task,
    model,
    setModel,
    metadata,
    setMetadata,
    test,
    selection,
    latest,
    failureUnder,
    busy,
  }
}

// A taste task's OpenRouter controls, under its task row when OpenRouter model
// is chosen. `locked` holds every write while the panel's two views disagree.
export const TasteOpenRouterSettings = ({
  http,
  view,
  task,
  locked,
}: {
  http: ReviewHttp
  view: ReviewerAccessView
  task: TasteTask
  locked: boolean
}) => {
  const taste = useTasteModel(http, view, task)
  return <TasteOpenRouterRow taste={{ ...taste, busy: taste.busy || locked }} view={view} />
}

// The OpenRouter row: model, test, disclosure and selection, as the
// description adviser's is.
function TasteOpenRouterRow({
  taste,
  view,
}: {
  taste: ReturnType<typeof useTasteModel>
  view: ReviewerAccessView
}) {
  const { task, model, metadata, test, selection, latest, failureUnder, busy } = taste
  const words = copy[task]
  const { metadata: savedMetadata, recommendations } = members(view, task)
  const id = `${words.id}-openrouter`
  const saved = latest === 'selection' && selection.isSuccess
  // The pressed button goes disabled once the test it needs is spent, so focus
  // moves to the line that says the model was saved instead of to the page.
  const savedLine = useRef<HTMLParagraphElement>(null)
  useEffect(() => {
    if (saved) savedLine.current?.focus()
  }, [saved])
  const disclosure =
    metadata?.model === model ? metadata : savedMetadata?.model === model ? savedMetadata : null
  return (
    <div className="settings-reviewer-openrouter">
      <div className="settings-reviewer-actions">
        <ModelPicker
          id={`${id}-model`}
          label={words.model}
          value={model}
          disabled={busy}
          models={recommendations.map((recommended) => ({
            model: recommended,
            note: words.recommended,
          }))}
          onChange={(next) => {
            taste.setModel(next)
            taste.setMetadata(null)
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
          {test.isPending ? words.testing : words.test}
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
              <dd>Image input, text output and structured output supported.</dd>
            </div>
            <div>
              <dt>Prices in USD</dt>
              <dd>{prices(disclosure)}</dd>
            </div>
          </dl>
        ) : (
          <p>Test this model to see its prices before you use it.</p>
        )}
        <button
          disabled={metadata?.model !== model}
          aria-disabled={busy || undefined}
          onClick={() => {
            if (!busy) selection.mutate()
          }}
        >
          {words.use}
        </button>
        {failureUnder('selection')}
        {/* Said only for the latest action. */}
        {saved ? (
          <p ref={savedLine} role="status" tabIndex={-1}>
            {words.saved}
          </p>
        ) : null}
      </div>
    </div>
  )
}

import { Isolates } from '../components/Isolates'
import { queryWorkClass, useRequiredQuery as useQuery } from '../queryWork'
import { FormattedDescription } from '../descriptionFormatting'
import { EvidencePassage } from '../components/EvidencePassage'
import { RecordingIdentityBasis } from '../components/RecordingIdentityBasis'
import { useInfiniteQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useRef, useState } from 'react'
import { focusAfterRetry, retryInPlace } from '../focusAfterRetry'

import { MediaHealth } from '../components/MediaHealth'
import type {
  CaseDetailView,
  DescriptionState,
  EvidenceView,
  HistoryValueView,
  HistoryView,
  TargetDestination,
} from '../api/http'
import { ApiError, BuildMismatchError, CLEARED_TEXT, displayValue, isClear } from '../api/http'
import { humanReasons, keptFromSentence } from '../fieldReasons'
import { StaleBuildRead } from '../components/StaleBuildRead'
import { railOffers } from '../reviewChoiceCounts'
import { ObservationValue } from './FieldDecisionChoices'
import { RecordedTime } from '../components/RecordedTime'
import {
  clearedSentence,
  namesEnteredSentence,
  coverHistoryLabels,
  coverNoteLabel,
  coverReviewerLabel,
  destinationLabel,
  evidenceRoleLabel,
  languageName,
  fieldObservationText,
  sourceLookupLabel,
  mediaKindLabels,
  previewDispositionLabels,
  sourceStatusLabel,
  transitionLabels,
} from '../labels'
import { detailRoute, normalizeDetailSearch, useReviewContext } from '../router'
import { linkName, sourceName } from '../findThisBook'

// A recorded value, a language read by its name (#1286). `empty` is what an
// empty field reads as where the item's null is known to mean empty (#1523).
const historyValue = (
  destination: TargetDestination,
  value: HistoryValueView | null,
  empty = 'No value is recorded.',
) =>
  value === null
    ? empty
    : isClear(value)
      ? CLEARED_TEXT
      : destination === 'language' && typeof value.value === 'string'
        ? languageName(value.value)
        : displayValue(value.value)
const reviewerStatusWords = {
  completed: 'looked at',
  failed: 'failed on',
  unavailable: 'was unavailable for',
} as const
// Each history event says what happened at that moment, in the past tense:
// a finished write lists its earlier steps below it, newest first.
const descriptionWriteSentences = {
  requested: 'The write was requested.',
  running: 'The write started.',
  succeeded: 'The write finished.',
  failed: 'The write failed.',
  interrupted: 'The write was interrupted.',
  planned: 'The write was planned.',
  claimed: 'The write was prepared.',
  applying: 'The write started.',
  reconciling: 'Checking the write started.',
  retryable: 'The write was set to try again.',
  verified: 'Written to your library and checked.',
  stale: 'The write was closed before it finished.',
  superseded: 'The write was replaced by a later choice.',
  abandoned: 'The write was stopped.',
  no_change_required: 'No change needed. Your library already had this text.',
} satisfies Record<DescriptionState, string>
// Advice events only ever carry the advice run's states.
const descriptionAdviceSentences: Partial<Record<DescriptionState, string>> = {
  requested: 'Advice was requested.',
  running: 'The adviser started writing.',
  succeeded: 'The adviser finished.',
  failed: 'The adviser could not finish.',
  interrupted: 'Advice was interrupted.',
}
const coverOwnerSentences = {
  accept: 'You chose a proposed cover.',
  keep_current: 'You kept the current cover.',
  reject: 'You declined the cover change.',
} as const
// Whose choice the picture is; the entry's own sentence says what happened.
const coverPictureAlt = {
  accept: 'The cover you chose',
  keep_current: 'The cover you kept',
  automatic: 'The cover Automatic chose',
} as const
const coverPolicySentences = {
  recommended: 'The policy recommended a cover.',
  abstained: 'The policy recommended no cover.',
} as const

const ownerLinkAs = { work: 'this book', edition: 'this edition', recording: 'this recording' }
// A link from an identifiers file reads by its ISBN or ASIN (#1478).
const ownerLinkSentence = (
  item: Extract<HistoryView['items'][number], { category: 'owner_link' }>,
) => {
  const name = linkName(item)
  if (item.kind === 'link_withdrawn')
    return item.withImport
      ? `You withdrew the link to ${name} with its identifiers file import.`
      : `You withdrew the link to ${name}.`
  const verb = item.kind === 'linked' ? 'You linked this work to' : 'You changed the link to'
  const source =
    item.source === 'file' ? 'from an identifiers file' : `on ${sourceName(item.provider)}`
  return `${verb} ${name} ${source}, as ${ownerLinkAs[item.scope]}.`
}

// A recorded value beside its label. A description value with a formatted
// copy shows the copy, in a div, since a paragraph cannot hold its paragraphs
// and lists; any other value is text, whatever it holds (#2003).
function HistoryValue({
  label,
  text,
  formatted,
}: {
  label: string
  text: string
  formatted: string | null
}) {
  return formatted ? (
    <div className="diagnostic-value">
      <span>{label}</span>{' '}
      <FormattedDescription value={formatted}>
        <p dir="auto">{text}</p>
      </FormattedDescription>
    </div>
  ) : (
    <p className="diagnostic-value">
      <span>{label}</span> <bdi>{text}</bdi>
    </p>
  )
}

function HistoryItem({ item }: { item: HistoryView['items'][number] }) {
  if (item.category === 'description')
    return (
      <article className="diagnostic-entry">
        <h3>Description advice</h3>
        <p>
          {item.engine} · {item.model}.{' '}
          {item.outcome === 'description_application'
            ? descriptionWriteSentences[item.state]
            : item.selected
              ? item.state === 'superseded'
                ? 'Replaced by a later choice.'
                : item.chosenBy === 'automatic'
                  ? 'Automatic chose this description.'
                  : 'You chose this description.'
              : (descriptionAdviceSentences[item.state] ?? 'Advice was recorded.')}
        </p>
        {item.candidate ? (
          // The advice as it is written, never the adviser's own markup: its
          // copy, else its visible text, else, unreadable, its text as written.
          item.formatted ? (
            <FormattedDescription value={item.formatted} className="description-advice-text">
              <p className="description-advice-text" dir="auto">
                {item.visibleText ?? item.candidate.output.description}
              </p>
            </FormattedDescription>
          ) : (
            <p className="description-advice-text" dir="auto">
              {item.visibleText ?? item.candidate.output.description}
            </p>
          )
        ) : item.state === 'requested' || item.state === 'running' ? null : (
          // Only once advice has stopped is "no text" news.
          <p>No description was written.</p>
        )}
      </article>
    )
  if (item.category === 'owner' || item.category === 'automatic') {
    // A withdrawal selects nothing, so it has no value to change to; its
    // sentence says what happened.
    // A pin or an unpin carries no value either (ADR-0085, Amendment 2).
    const valueless =
      item.category === 'owner' &&
      (item.outcome === 'withdraw' || item.outcome === 'pin' || item.outcome === 'unpin')
    // A cover's values are its picture's internal ids, which no owner can
    // read, so a cover choice shows no From, To or Kept line, and its sentence
    // names the cover, as its reviewer entry does (#2177).
    const cover = item.destination === 'cover'
    const thing = cover ? 'cover' : 'value'
    // A keep after the case's own write wrote back what the case read before
    // it, so its From and To differ; a plain keep's match (#1523).
    const action =
      item.category === 'owner'
        ? item.outcome === 'accept'
          ? `You chose a proposed ${thing}.`
          : item.outcome === 'keep_current'
            ? !isRetention(item)
              ? `You went back to the ${thing} before your change.`
              : `You kept the current ${thing}.`
            : item.outcome === 'owner_entered'
              ? isClear(item.selectedValue)
                ? clearedSentence(item.destination)
                : enteredSentence(item.destination, item.selectedValue)
              : item.outcome === 'withdraw'
                ? 'You withdrew your choice.'
                : item.outcome === 'pin' || item.outcome === 'unpin'
                  ? humanReasons[item.outcome]
                  : cover
                    ? coverOwnerSentences.reject
                    : 'You declined the proposed change.'
        : item.outcome === 'candidate'
          ? // Automatic reads genres through the genre list, so the value it
            // wrote may be no single proposal (#1347).
            item.destination === 'genres'
            ? 'Automatic set the genres through your genre list.'
            : `Automatic chose a proposed ${thing}.`
          : item.outcome === 'keep_current'
            ? `Automatic kept the current ${thing}.`
            : 'Automatic left this field unchanged.'
    const previousFormatted = item.previousFormatted ?? null
    const selectedFormatted = item.selectedFormatted ?? null
    return (
      <article className="diagnostic-entry">
        <h3>{destinationLabel(item.destination)}</h3>
        <p>{action}</p>
        {item.category === 'owner' && item.applicationReason ? (
          <p className="diagnostic-note">{item.applicationReason}</p>
        ) : null}
        {item.category === 'owner' && item.keptFrom != null ? (
          // A carried answer keeps the choice it was carried from (#2039).
          <p className="diagnostic-note">
            {keptFromSentence(item.keptFrom, item.destination, item.keptUnoffered)}
          </p>
        ) : null}
        {cover ? null : isRetention(item) ? (
          <HistoryValue
            label="Kept"
            text={displayRetainedHistoryValue(item)}
            // The library keeps the value it had, with its own copy: a
            // choice that differs only in formatting is never written.
            formatted={previousFormatted}
          />
        ) : valueless ? null : (
          <>
            <HistoryValue
              label="From"
              text={historyValue(item.destination, item.previousValue, emptyWords(item, NOT_SET))}
              formatted={previousFormatted}
            />
            <HistoryValue
              label="To"
              text={historyValue(
                item.destination,
                item.selectedValue,
                // A keep that went back to an empty field restores Not set,
                // as its card said; only a clear reads Cleared (#1523).
                emptyWords(item, item.outcome === 'keep_current' ? NOT_SET : CLEARED_TEXT),
              )}
              formatted={selectedFormatted}
            />
          </>
        )}
      </article>
    )
  }
  if (item.category === 'preview')
    return (
      <article className="diagnostic-entry">
        <h3>Policy preview</h3>
        <p>Nothing was changed.</p>
        {item.dispositions.length ? (
          <ul className="diagnostic-facts" aria-label="Preview outcomes">
            {item.dispositions.map((disposition) => (
              <li key={disposition.outcome}>
                <strong>{previewDispositionLabels[disposition.outcome]}</strong>
                <span>{String(disposition.count)}</span>
              </li>
            ))}
          </ul>
        ) : null}
      </article>
    )
  // Book matching changed what the field offers, so the earlier choice no
  // longer counts; the owner withdrew nothing (#1355).
  if (item.category === 'matching_changed')
    return (
      <article className="diagnostic-entry">
        <h3>{destinationLabel(item.destination)}</h3>
        <p>Asked again because Book matching changed what this field offers.</p>
      </article>
    )
  // A book link the owner made, changed or withdrew (#1477).
  if (item.category === 'owner_link')
    return (
      <article className="diagnostic-entry">
        <h3>Book link</h3>
        <p>
          <Isolates text={ownerLinkSentence(item)} />
        </p>
      </article>
    )
  // The heading says what happened; a sentence under it would only repeat it
  // (#1765).
  if (item.category === 'transition')
    return (
      <article className="diagnostic-entry">
        <h3>{transitionLabels[item.outcome]}</h3>
      </article>
    )
  return <CoverHistoryItem item={item} />
}

// A cover choice shows the picture of the cover it chose or kept beside its
// entry; a picture that fails to load is left out, with no frame (#2276).
function CoverHistoryItem({
  item,
}: {
  item: Extract<HistoryView['items'][number], { category: 'cover' }>
}) {
  const [failedPicture, setFailedPicture] = useState<string | null>(null)
  const picture =
    item.pictureUrl !== undefined && item.pictureUrl !== failedPicture ? item.pictureUrl : null
  const entry = (
    <>
      <h3>{coverHistoryLabels[item.outcome]}</h3>
      <p>
        The cover reviewer
        {item.reviewerModel ? ` (${coverReviewerLabel(item.reviewerModel)})` : ''}{' '}
        {reviewerStatusWords[item.reviewerStatus]} {String(item.candidateCount)}{' '}
        {item.candidateCount === 1 ? 'cover' : 'covers'}.
      </p>
      {item.ownerOutcome ? (
        <p>
          {coverOwnerSentences[item.ownerOutcome]}
          {item.ownerMatchedBook
            ? ' This cover is from the matched book and is not confirmed for this recording.'
            : item.ownerMatchUnconfirmed
              ? ' No source confirmed the match.'
              : ''}
        </p>
      ) : null}
      {item.automaticOutcome ? <p>Automatic chose this cover.</p> : null}
      {item.supersedesAutomatic ? (
        <p>It replaced the earlier automatic choice with a clearly better confirmed cover.</p>
      ) : null}
      {item.policyStatus ? <p>{coverPolicySentences[item.policyStatus]}</p> : null}
      {item.policyReasons.length ? (
        <ul className="diagnostic-limitations" aria-label="Policy reasons">
          {item.policyReasons.map((reason) => (
            <li key={reason}>
              {reason === 'current_cover_kept'
                ? item.reviewerStatus === 'completed'
                  ? 'The checks found no reason to replace the current cover.'
                  : 'The automatic checks kept the current cover. The reviewer did not assess its visual quality.'
                : item.matchedBookOffered && reason === 'no_confirmed_candidates'
                  ? 'No cover is confirmed for this recording'
                  : coverNoteLabel(reason)}
            </li>
          ))}
        </ul>
      ) : null}
    </>
  )
  return picture ? (
    <article className="diagnostic-entry history-cover-entry">
      <span className="library-cover-image history-cover-picture">
        <img
          src={picture}
          // Only a choice or a keep names a picture (http.ts refuses others).
          alt={
            coverPictureAlt[
              item.automaticOutcome
                ? 'automatic'
                : item.ownerOutcome === 'keep_current'
                  ? 'keep_current'
                  : 'accept'
            ]
          }
          loading="lazy"
          decoding="async"
          onError={() => setFailedPicture(picture)}
        />
      </span>
      <div>{entry}</div>
    </article>
  ) : (
    <article className="diagnostic-entry">{entry}</article>
  )
}

// Names say how many were entered, as where they were recorded (#1523).
function enteredSentence(destination: TargetDestination, value: HistoryValueView | null) {
  const count = Array.isArray(value?.value) ? value.value.length : null
  return count !== null && (destination === 'authors' || destination === 'narrators')
    ? namesEnteredSentence(count)
    : 'You entered a value.'
}

function isRetention(
  item: Extract<HistoryView['items'][number], { category: 'owner' | 'automatic' }>,
) {
  if (item.outcome === 'reject' || item.outcome === 'ignore') return true
  if (item.outcome === 'keep_current')
    return (
      historyValuesMatch(item.previousValue, item.selectedValue) ||
      (item.previousValue === null && item.selectedValue === null)
    )
  return historyValuesMatch(item.previousValue, item.selectedValue)
}

function displayRetainedHistoryValue(
  item: Extract<HistoryView['items'][number], { category: 'owner' | 'automatic' }>,
) {
  return historyValue(
    item.destination,
    item.selectedValue ?? item.previousValue,
    emptyWords(item, NOT_SET),
  )
}

// An empty field before a change reads as Activity says it, and a change that
// ends in an empty field reads as a clear does, unless a keep restored it
// (#1523).
const NOT_SET = 'Not set'
// An owner item's null is always an empty field. An automatic item with
// neither value was not matched to its outcome, so its null is unknown.
function emptyWords(
  item: Extract<HistoryView['items'][number], { category: 'owner' | 'automatic' }>,
  words: string,
) {
  return item.category === 'owner' || item.previousValue !== null || item.selectedValue !== null
    ? words
    : undefined
}

function historyValuesMatch(previous: HistoryValueView | null, selected: HistoryValueView | null) {
  if (previous === null || selected === null) return false
  return (
    previous.kind === selected.kind &&
    JSON.stringify(previous.value) === JSON.stringify(selected.value)
  )
}

// Leave the sheet and any values already read in place. Only a failed next
// page should use its cursor again. A failed refresh rereads the visible data.
function DiagnosticRead({
  label,
  error,
  loading,
  read,
  more,
  shown,
  complete,
}: {
  label: 'Evidence' | 'History'
  error: Error | null
  loading: boolean
  read: () => Promise<unknown>
  more?: boolean
  shown: boolean
  complete?: string
}) {
  const area = useRef<HTMLDivElement>(null)
  const target = () =>
    area.current?.querySelector<HTMLElement>('button, .diagnostic-complete') ??
    area.current?.closest<HTMLElement>('.diagnostic-sheet')
  const request = () => {
    if (loading) return
    // Keep Load more focused while the request is pending. A retry can
    // replace its own button with a loading message, so hold its place.
    if (error) retryInPlace(() => area.current, read, target)
    else void read().then(() => focusAfterRetry(target))
  }
  return (
    <div ref={area} tabIndex={-1} className="diagnostic-read">
      {error instanceof BuildMismatchError ? (
        <StaleBuildRead
          lead={
            more
              ? 'More evidence was not loaded.'
              : `${label} was not ${shown ? 'refreshed' : 'loaded'}.`
          }
        />
      ) : error ? (
        <div className="diagnostic-read-failure">
          <span role="alert">
            {more
              ? 'Could not load more evidence.'
              : `${label} could not be ${shown ? 'refreshed' : 'loaded'}.`}
          </span>
          <button type="button" aria-disabled={loading || undefined} onClick={request}>
            Try again
          </button>
        </div>
      ) : more ? (
        <button
          type="button"
          className="diagnostic-load-more"
          aria-disabled={loading || undefined}
          onClick={request}
        >
          {loading ? 'Loading more…' : 'Load more evidence'}
        </button>
      ) : complete ? (
        <p className="diagnostic-complete" tabIndex={-1}>
          {complete}
        </p>
      ) : null}
    </div>
  )
}

export default function DetailPage({ data }: { data: CaseDetailView }) {
  const { http } = useReviewContext()
  const search = normalizeDetailSearch(detailRoute.useSearch())
  const { reviewCaseId } = detailRoute.useParams()
  // Diagnostics belong to the case on screen, which a retained read keeps
  // after the URL has moved to the next case.
  const evidence = useInfiniteQuery({
    queryKey: ['review-case', data.id, 'evidence'],
    initialPageParam: undefined as string | undefined,
    queryFn: (queryContext) =>
      http.getEvidence(
        data.id,
        queryContext.pageParam,
        queryContext.signal,
        queryWorkClass(queryContext),
      ),
    getNextPageParam: (page: EvidenceView) => page.nextCursor,
    staleTime: 30_000,
    retry: false,
    enabled: data.current && search.subview === 'evidence',
  })
  const history = useQuery({
    queryKey: ['review-case', data.id, 'history'],
    queryFn: (queryContext) =>
      http.getHistory(data.id, queryContext.signal, queryWorkClass(queryContext)),
    staleTime: 30_000,
    retry: false,
    enabled: data.current && search.subview === 'history',
  })
  const observations = evidence.data?.pages.flatMap((page) => page.items) ?? []
  const sourceLedger = evidence.data?.pages[0]?.sourceLedger ?? []
  // A link no preparation has read yet has no reason of its own: the case's
  // were about the link before it.
  const evidenceFields = data.fields
    .map((field) => ({
      field,
      withheldReason: data.linkPending ? null : field.automaticWithheldReason,
      fieldObservations: observations.filter((item) =>
        item.destinations.includes(field.destination),
      ),
    }))
    .filter(
      ({ withheldReason, fieldObservations }) =>
        fieldObservations.length > 0 || withheldReason !== null,
    )
  const missingLineageCount = evidence.data?.pages[0]?.missingLineageCount ?? 0
  // A page's place is refused once the evidence under it changed, so only
  // reading the pages again can go on from there.
  const refusedPage =
    evidence.isFetchNextPageError &&
    evidence.error instanceof ApiError &&
    evidence.error.status === 400
  const nextPage = evidence.hasNextPage && !evidence.isRefetchError
  if (!data.current)
    return (
      <section className="diagnostic-state diagnostic-limitation" data-route-focus tabIndex={-1}>
        <h1>This review is out of date</h1>
        <p>Go back to the work to open the current one.</p>
      </section>
    )
  return (
    <>
      <header className="diagnostic-heading" data-route-focus tabIndex={-1}>
        <h1>
          <bdi>{data.title}</bdi>
        </h1>
        <p className="diagnostic-authors">
          {data.authors.length ? (
            <bdi>{data.authors.join(', ')}</bdi>
          ) : (
            'Author details unavailable'
          )}
        </p>
        <p className="diagnostic-origin">
          {data.target.libraryDisplayName ?? data.target.library} ·{' '}
          {mediaKindLabels[data.target.mediaKind]}
        </p>
      </header>
      <nav className="subviews" aria-label="Evidence and history">
        <Link
          aria-current={search.subview === 'evidence' ? 'page' : undefined}
          params={{ reviewCaseId }}
          search={{ ...search, subview: 'evidence' }}
          to="/review/$reviewCaseId"
        >
          Evidence
        </Link>
        <Link
          aria-current={search.subview === 'history' ? 'page' : undefined}
          params={{ reviewCaseId }}
          search={{ ...search, subview: 'history' }}
          to="/review/$reviewCaseId"
        >
          History
        </Link>
      </nav>
      {search.subview === 'evidence' ? (
        <section
          key={`evidence-${data.id}`}
          className="diagnostic-sheet evidence-sheet"
          aria-label="Evidence"
          tabIndex={-1}
        >
          {/* The tab above names this view, so its heading is for assistive technology only. */}
          <h2 className="sr-only">Evidence</h2>
          {evidence.isPending ? <p role="status">Loading evidence…</p> : null}
          {evidence.data ? (
            <>
              {missingLineageCount ? (
                <p className="diagnostic-limitation" role="status">
                  {String(missingLineageCount)}{' '}
                  {missingLineageCount === 1 ? 'source answer is' : 'source answers are'} no longer
                  available. The rest is shown below.
                </p>
              ) : null}
              <RecordingIdentityBasis
                value={data.recordingIdentityBasis}
                admission={data.recordingAdmissionBasis}
                runtime={data.recordingMatchBasis ?? null}
                scope={data.audiobookReviewScope}
                offered={data.fields.filter(railOffers).map((field) => field.destination)}
              />
              {data.mediaHealth.length || data.sidecarsSetAside.length ? (
                <MediaHealth observations={data.mediaHealth} setAside={data.sidecarsSetAside} />
              ) : null}
              {/* A field with nothing from the sources is left out; when every
                  field is empty, one line says so. */}
              {evidenceFields.length ? (
                <div className="diagnostic-list evidence-fields">
                  {evidenceFields.map(({ field, withheldReason, fieldObservations }) => (
                    <section className="diagnostic-entry evidence-field" key={field.destination}>
                      <h3>{destinationLabel(field.destination)}</h3>
                      {withheldReason ? (
                        <p className="automatic-withheld-reason">{withheldReason}</p>
                      ) : null}
                      {fieldObservations.length ? (
                        <ul className="evidence-values">
                          {fieldObservations.map((item, index) => (
                            <li key={`${item.source}-${String(index)}-${item.observation}`}>
                              <ObservationValue
                                text={fieldObservationText(item, field.destination)}
                                description={field.destination === 'description'}
                              />
                              <EvidencePassage passage={item.passage} />
                              <small>
                                {item.source} · {evidenceRoleLabel(item.role)}
                              </small>
                            </li>
                          ))}
                        </ul>
                      ) : null}
                    </section>
                  ))}
                </div>
              ) : (
                <p className="diagnostic-complete">
                  {evidence.hasNextPage
                    ? 'Nothing from the sources yet. More may load below.'
                    : 'Nothing from the sources for this work.'}
                </p>
              )}
            </>
          ) : null}
          <DiagnosticRead
            label="Evidence"
            error={evidence.error}
            loading={evidence.isFetching}
            shown={evidence.data !== undefined}
            more={nextPage}
            read={() => (nextPage && !refusedPage ? evidence.fetchNextPage() : evidence.refetch())}
            complete={evidence.data && evidenceFields.length ? 'All evidence is shown.' : ''}
          />
          {sourceLedger.length ? (
            <details className="source-ledger">
              <summary>Sources</summary>
              <ul>
                {sourceLedger.map((source, index) => (
                  <li key={`${source.provider}-${source.laneKind}-${String(index)}`}>
                    <strong>{source.provider}</strong>
                    <span>{sourceLookupLabel(source)}</span>
                    <b>{sourceStatusLabel(source)}</b>
                    <p>{source.reason}</p>
                    <small>
                      {String(source.providerRequests)}{' '}
                      {source.providerRequests === 1 ? 'request' : 'requests'}
                    </small>
                  </li>
                ))}
              </ul>
            </details>
          ) : null}
        </section>
      ) : (
        <section
          key={`history-${data.id}`}
          className="diagnostic-sheet"
          aria-label="History"
          tabIndex={-1}
        >
          {/* The tab above names this view, so its heading is for assistive technology only. */}
          <h2 className="sr-only">History</h2>
          {history.isPending ? <p role="status">Loading history…</p> : null}
          {history.data?.items.length ? (
            <div className="diagnostic-list">
              {history.data.items.map((item, index) => (
                <div key={index}>
                  {item.occurredAt === null ? null : (
                    <time dateTime={new Date(item.occurredAt * 1000).toISOString()}>
                      <RecordedTime seconds={item.occurredAt} />
                    </time>
                  )}
                  <HistoryItem item={item} />
                </div>
              ))}
            </div>
          ) : history.data ? (
            <p>Nothing is recorded for this work yet.</p>
          ) : null}
          <DiagnosticRead
            label="History"
            error={history.error}
            loading={history.isFetching}
            shown={history.data !== undefined}
            read={() => history.refetch()}
          />
        </section>
      )}
    </>
  )
}

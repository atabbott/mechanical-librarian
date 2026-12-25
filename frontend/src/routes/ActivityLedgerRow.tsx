import { useMutation, useQueryClient } from '@tanstack/react-query'
import { FormattedDescription } from '../descriptionFormatting'
import { Fragment, useEffect, useRef, useState, type ReactNode } from 'react'
import {
  BuildMismatchError,
  SessionExpiredError,
  refusalCopy,
  uncertainWriteOutcome,
} from '../api/http'
import type { ActivityEventView, ActivityTransitionView } from '../api/http'
import { categoryLabel, noteDetail, noteLabel, stateLabel } from '../activityLabels'
import {
  IdentifierImportStillLinked,
  IdentifierImportWithdrawal,
} from '../components/IdentifierImportWithdrawal'
import { RecordedTime } from '../components/RecordedTime'
import { StaleBuildRead } from '../components/StaleBuildRead'
import { formatWhen } from '../dates'
import { focusAfterRetry, retryInPlace } from '../focusAfterRetry'
import { languageName } from '../labels'
import {
  invalidateForegroundQueries,
  queryWorkClass,
  useRequiredQuery as useQuery,
} from '../queryWork'
import { useReviewContext } from '../router'
// The Activity ledger's rows: one durable record's row, its recorded
// transitions, the page jump, and the words they read in.
// A row sits under its day's heading, so it states only its time.
export function RowTime({ seconds }: { seconds: number | null }) {
  return seconds === null ? '—' : <RecordedTime seconds={seconds} dayShown />
}
export function PageJump({
  page,
  pageCount,
  shownFor,
  onCommit,
  onEdit,
}: {
  page: number
  pageCount: number
  // The page and search the value was last reset for.
  shownFor: string
  onCommit: (page: number, focusKey: string) => void
  onEdit: () => void
}) {
  const [value, setValue] = useState(String(page))
  // A changed page or search resets the value in place. Remounting the input
  // instead dropped its focus to the document when the change landed after the
  // owner had moved into it (#1554).
  const [resetFor, setResetFor] = useState(shownFor)
  if (resetFor !== shownFor) {
    setResetFor(shownFor)
    setValue(String(page))
  }
  const cancelCommit = useRef(false)
  const commit = () => {
    if (cancelCommit.current) {
      cancelCommit.current = false
      setValue(String(page))
      return
    }
    const requested = Number.parseInt(value, 10)
    if (!Number.isFinite(requested)) {
      setValue(String(page))
      return
    }
    const clamped = Math.max(1, Math.min(pageCount, requested))
    setValue(String(clamped))
    if (clamped !== page) onCommit(clamped, 'page-jump')
  }
  return (
    <label className="cm-activity-page-jump">
      <span>Page</span>
      <input
        data-activity-focus="page-jump"
        aria-label="Activity page number"
        inputMode="numeric"
        type="number"
        min="1"
        max={pageCount}
        value={value}
        onChange={(event) => {
          cancelCommit.current = false
          onEdit()
          setValue(event.target.value)
        }}
        onBlur={commit}
        onKeyDown={(event) => {
          if (event.key === 'Enter') event.currentTarget.blur()
          if (event.key === 'Escape') {
            event.preventDefault()
            cancelCommit.current = true
            setValue(String(page))
          }
        }}
      />
      <span>of {pageCount}</span>
    </label>
  )
}
function ActivityTransitions({
  eventId,
  latest,
  advice,
  details,
}: {
  eventId: string
  /** The row's own event, which moves when its record gains one. */
  latest: string
  advice: 'description' | 'cover' | undefined
  /** The row's Details button, where focus goes when a retry finds no transitions. */
  details: () => HTMLElement | null
}) {
  const { http } = useReviewContext()
  const [extraPages, setExtraPages] = useState<ActivityTransitionView[][]>([])
  const [hasMore, setHasMore] = useState(false)
  const query = useQuery({
    queryKey: ['activity-transitions', eventId],
    queryFn: (queryContext) =>
      http.getActivityTransitions(
        eventId,
        undefined,
        queryContext.signal,
        queryWorkClass(queryContext),
      ),
    retry: false,
  })
  // The row names its record's latest event. When the worker or a Try again
  // adds one, the open history is read again from its first page, and what
  // Load more added goes with the history it followed (#2245).
  const client = useQueryClient()
  const [pagesFor, setPagesFor] = useState(latest)
  if (pagesFor !== latest) {
    setPagesFor(latest)
    setExtraPages([])
    setHasMore(false)
  }
  const readFor = useRef(latest)
  // A page read for a history the row has since moved past is dropped.
  const more = useMutation({
    mutationFn: ({ after }: { after: number; from: string }) =>
      http.getActivityTransitions(eventId, after),
    onSuccess: (page, { from }) => {
      if (from !== readFor.current) return
      setExtraPages((current) => [...current, [...page.events]])
      setHasMore(page.has_more)
    },
  })
  const resetMore = more.reset
  useEffect(() => {
    if (readFor.current === latest) return
    readFor.current = latest
    resetMore()
    void invalidateForegroundQueries(client, { queryKey: ['activity-transitions', eventId] })
  }, [client, eventId, latest, resetMore])
  // Each retry's Try again, or Reload once the tab is on an earlier build.
  const transitionsRetry = useRef<HTMLButtonElement>(null)
  const moreRetry = useRef<HTMLButtonElement>(null)
  const list = useRef<HTMLOListElement>(null)
  const loadMoreButton = useRef<HTMLButtonElement>(null)
  const transitionsStatus = useRef<HTMLDivElement>(null)
  // Until the transitions are read, their loading line, failure and Reload
  // share one region, which holds focus while a Try again reads.
  if (query.isLoading || query.isError)
    return (
      <div ref={transitionsStatus} tabIndex={-1}>
        {query.isLoading ? (
          <p>Loading steps…</p>
        ) : query.error instanceof BuildMismatchError ? (
          <StaleBuildRead lead="The steps were not loaded." ref={transitionsRetry} />
        ) : (
          <p role="alert">
            The steps could not be loaded.{' '}
            <button
              ref={transitionsRetry}
              type="button"
              onClick={() =>
                retryInPlace(
                  () => transitionsStatus.current,
                  () => query.refetch(),
                  (result) =>
                    result.isSuccess ? (list.current ?? details()) : transitionsRetry.current,
                )
              }
            >
              Try again
            </button>
          </p>
        )}
      </div>
    )
  const events = [...(query.data?.events ?? []), ...extraPages.flat()]
  const moreAvailable = extraPages.length ? hasMore : Boolean(query.data?.has_more)
  // Load more stays mounted and busy while it reads, so focus stays on it. A
  // last page removes it, and focus moves to the first transition it added. A
  // retry that fails again hands focus to the control that replaced Try again;
  // a plain Load more failure leaves focus on Load more.
  const loadMore = (retry: boolean) => {
    if (more.isPending) return
    const from = events.length
    if (retry) loadMoreButton.current?.focus({ preventScroll: true })
    more.mutate(
      { after: events[events.length - 1]?.sequence ?? 1, from: latest },
      {
        onSettled: (page, error, { from: read }) => {
          if (read !== readFor.current) return
          if (error) {
            if (retry)
              focusAfterRetry(
                () => moreRetry.current,
                () => loadMoreButton.current,
              )
          } else if (!page?.has_more)
            focusAfterRetry(
              () => list.current?.querySelectorAll<HTMLElement>(':scope > li')[from],
              () => list.current,
            )
        },
      },
    )
  }
  if (!events.length) return null
  return (
    <ol className="cm-activity-transitions" aria-label="Steps" tabIndex={-1} ref={list}>
      {events.map((transition) => (
        // One flow; the no-break space keeps each separator off a line start.
        <li key={transition.event_id} tabIndex={-1}>
          <time>
            <RecordedTime seconds={transition.occurred_at} />
          </time>
          &nbsp;· {stateLabel(transition.state, advice, transition.failure)}
        </li>
      ))}
      {moreAvailable ? (
        <li>
          <button
            ref={loadMoreButton}
            type="button"
            onClick={() => loadMore(false)}
            aria-disabled={more.isPending || undefined}
          >
            {more.isPending ? 'Loading steps…' : 'Load more steps'}
          </button>
          {more.error instanceof BuildMismatchError ? (
            <StaleBuildRead lead="More steps were not loaded." ref={moreRetry} />
          ) : more.isError ? (
            <p role="alert">
              More steps could not be loaded.{' '}
              <button ref={moreRetry} type="button" onClick={() => loadMore(true)}>
                Try again
              </button>
            </p>
          ) : null}
        </li>
      ) : null}
    </ol>
  )
}
// Try again, in the Details of a write that stopped trying (#2245): one more
// send now. A refusal means nothing changed and the write can't be tried
// again; no answer may have started it, so Activity is read again either way.
type RetryState =
  | { kind: 'idle' }
  | { kind: 'sending' }
  | { kind: 'refused'; text: string }
  | { kind: 'unconfirmed' }
  | { kind: 'stale' }
const cannotRetry = 'Mechanical Librarian cannot try this change again. Choose the field again.'
function StoppedWriteRetry({ planId }: { planId: string }) {
  const { http } = useReviewContext()
  const client = useQueryClient()
  const [state, setState] = useState<RetryState>({ kind: 'idle' })
  // Counts presses, so that a repeated failure is a new alert and is read out again.
  const [presses, setPresses] = useState(0)
  const sending = useRef(false)
  const reload = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    if (state.kind === 'stale') reload.current?.focus()
  }, [state.kind])
  const press = async () => {
    if (sending.current) return
    sending.current = true
    setPresses((value) => value + 1)
    setState({ kind: 'sending' })
    let next: RetryState = { kind: 'idle' }
    try {
      await http.retryFieldEffect(planId)
    } catch (error) {
      next =
        error instanceof SessionExpiredError
          ? { kind: 'idle' }
          : error instanceof BuildMismatchError
            ? { kind: 'stale' }
            : uncertainWriteOutcome(error)
              ? { kind: 'unconfirmed' }
              : { kind: 'refused', text: refusalCopy(error, cannotRetry) }
    } finally {
      sending.current = false
    }
    setState(next)
    if (next.kind !== 'stale') await invalidateForegroundQueries(client, { queryKey: ['activity'] })
  }
  return (
    // The Details' own action block and status line, as Withdraw this import
    // uses them, so both actions read alike.
    <div className="identifier-withdrawal">
      {state.kind === 'stale' ? (
        <StaleBuildRead lead="This change was not tried again." ref={reload} />
      ) : (
        <>
          {/* aria-disabled, not disabled, keeps focus on the button while it sends. */}
          <button
            type="button"
            aria-disabled={state.kind === 'sending' || undefined}
            onClick={() => void press()}
          >
            {state.kind === 'sending' ? 'Trying again…' : 'Try again'}
          </button>
          {state.kind === 'refused' || state.kind === 'unconfirmed' ? (
            <p key={presses} className="identifier-withdrawal-status" role="alert">
              {state.kind === 'refused' ? state.text : 'No answer came back. Try again.'}
            </p>
          ) : null}
        </>
      )}
    </div>
  )
}
// A language row's change and values come from the server as exact tags;
// they read by name, as Library and Policy name them, `English (en)`, inside
// the server's own words (#1490).
const languages = (value: string) => value.split(', ').map(languageName).join(', ')
const languageChange = (text: string) =>
  text
    .replace(
      /^Set Language from (.+) to (.+)$/u,
      (_, before: string, after: string) =>
        `Set Language from ${languages(before)} to ${languages(after)}`,
    )
    .replace(
      /^(Set language to |Kept Language as |Kept )(.+)$/u,
      (_, words: string, value: string) => words + languages(value),
    )
    .replace(
      /^(.+) → (.+)$/u,
      (_, before: string, after: string) => `${languages(before)} → ${languages(after)}`,
    )
// The visible change with the values the server's words hold isolated, so a
// direction mark in a value never moves the arrow or the words around it
// (ADR-0018): `before → after`, `Set the title to after` and `Kept value`.
// Any other change is the server's own words and reads as written.
function ChangeText({ text }: { text: string }) {
  const arrow = /^(.+) → (.+)$/u.exec(text)
  if (arrow)
    return (
      <>
        <bdi>{arrow[1]}</bdi> → <bdi>{arrow[2]}</bdi>
      </>
    )
  const set = /^(Set .+? to |Kept )(.+)$/u.exec(text)
  if (set)
    return (
      <>
        {set[1]}
        <bdi>{set[2]}</bdi>
      </>
    )
  return text
}
// One durable record's row. It stands on its own in the ledger, or as one
// member of a preparation's checks row, with the same Details either way.
export function ActivityEventRow({
  event,
  expanded,
  onToggle,
  day,
  library,
  result,
  children,
}: {
  event: ActivityEventView
  expanded: boolean
  onToggle: () => void
  /** A member recorded on another day than its checks row says so. */
  day?: string
  /** The library as Settings names it. */
  library: string
  /** A result in place of the row's own state, for a decision its check confirmed. */
  result?: string
  /** Records shown inside this row's Details, after its own. */
  children?: ReactNode
}) {
  const changeId = event.change_id || event.event_id
  const language = event.destination === 'language'
  const change = language ? languageChange(event.change) : event.change
  const changeDetail = language ? languageChange(event.change_detail) : event.change_detail
  const advice =
    event.destination === 'description' && event.origin === 'adviser'
      ? 'description'
      : event.event_type !== 'policy' &&
          event.destination === 'cover' &&
          ['adviser', 'automatic_pipeline', 'owner_retry'].includes(event.origin)
        ? 'cover'
        : undefined
  return (
    <article className={expanded ? 'is-expanded' : ''}>
      <time>
        {day === undefined ? null : <span className="cm-activity-day">{day} </span>}
        <RowTime seconds={event.occurred_at} />
      </time>
      <span className={`cm-activity-category is-${event.category}`}>
        {categoryLabel[event.category]}
      </span>
      <div className="cm-activity-work">
        <strong title={event.work_label}>
          <bdi>{event.work_label}</bdi>
        </strong>
        <span>
          {event.field_label} · {library}
        </span>
      </div>
      {/*
      The arrow in `change` is a glyph most screen readers drop,
      so the announced row carries the same change as a whole
      sentence. Both come from the one projection, so they
      cannot come to disagree. The sentence is text, not a label
      on a plain div, which assistive technology may ignore (#1288).
    */}
      <div className="cm-activity-change">
        {change === changeDetail ? (
          <span>
            <ChangeText text={change} />
          </span>
        ) : (
          <>
            {/* First, so the hidden sentence sits where the cell starts and
                never past a clipped change. */}
            <span className="sr-only">{changeDetail}</span>
            <span aria-hidden="true">
              <ChangeText text={change} />
            </span>
          </>
        )}
      </div>
      <b>
        {result ?? stateLabel(event.state, advice, event.failure)}
        {/* What current state adds to the recorded result (#1711). */}
        {event.note ? (
          <>
            {/* Read apart from the result, not run into it. */}
            <span className="sr-only">, </span>
            <small className="cm-activity-note">{noteLabel[event.note]}</small>
          </>
        ) : null}
      </b>
      {/* Every disclosure names its row, so a screen reader hears which one (#1368). */}
      <button
        data-activity-focus={`details-${changeId}`}
        aria-expanded={expanded}
        aria-controls={`activity-evidence-${event.event_id}`}
        // The row's time names it apart from another change to the same field.
        aria-label={`${expanded ? 'Hide details' : 'Details'} for ${event.field_label}, ${event.work_label}${result ? `, ${result.toLowerCase()}` : ''}${event.note ? `, ${noteLabel[event.note].toLowerCase()}` : ''}${event.occurred_at === null ? '' : `, ${formatWhen(event.occurred_at, new Date(), { dayShown: true })}`}`}
        onClick={onToggle}
      >
        {expanded ? 'Hide details' : 'Details'}
      </button>
      {expanded ? (
        <div
          className={`cm-activity-evidence${
            event.policy_changes.length ? ' has-policy-changes' : ''
          }`}
          id={`activity-evidence-${event.event_id}`}
        >
          {event.note ? <p className="cm-activity-note-detail">{noteDetail(event.note)}</p> : null}
          {event.note === 'retry_stopped' && event.transition_id ? (
            <StoppedWriteRetry planId={event.transition_id} />
          ) : null}
          {event.policy_changes.length ? (
            <section
              className="cm-activity-policy-changes"
              aria-label={`${String(event.policy_changes.length)} policy changes`}
            >
              <header>
                <strong>
                  {event.policy_changes.length}{' '}
                  {event.policy_changes.length === 1 ? 'change' : 'changes'}
                </strong>
                <span>Field</span>
                <span>From</span>
                <span>To</span>
              </header>
              <ul>
                {event.policy_changes.map((change) => (
                  <li key={`${change.field}-${change.setting}`}>
                    <span>
                      <strong>{change.field}</strong>
                      <small>{change.setting}</small>
                    </span>
                    <b>{change.previous}</b>
                    <b>{change.next}</b>
                  </li>
                ))}
              </ul>
            </section>
          ) : null}
          <dl>
            {event.evidence.map((item) => (
              <Fragment key={item.label}>
                <div>
                  <dt>{item.label}</dt>
                  <dd>
                    {language && item.label.endsWith(' value') ? (
                      <bdi>{languages(item.value)}</bdi>
                    ) : event.destination === 'description' && item.formatted ? (
                      // A description value's own copy, cut well nested by
                      // the server; a value without one is text (#2003).
                      <FormattedDescription value={item.formatted}>
                        {item.value}
                      </FormattedDescription>
                    ) : (
                      <bdi>{item.value}</bdi>
                    )}
                  </dd>
                </div>
                {/* An import's links still current, beside what it linked (#1478). */}
                {event.identifier_import_id && item.label === 'Not linked' ? (
                  <IdentifierImportStillLinked importId={event.identifier_import_id} />
                ) : null}
              </Fragment>
            ))}
          </dl>
          {/* Only an identifiers file import's own row names it (#1478). */}
          {event.identifier_import_id ? (
            <IdentifierImportWithdrawal
              event={event}
              importId={event.identifier_import_id}
              library={library}
            />
          ) : null}
          {event.transition_id ? (
            <ActivityTransitions
              key={changeId}
              eventId={event.transition_id}
              latest={event.event_id}
              advice={advice}
              details={() =>
                document.querySelector<HTMLElement>(`[data-activity-focus="details-${changeId}"]`)
              }
            />
          ) : null}
          {children}
        </div>
      ) : null}
    </article>
  )
}
